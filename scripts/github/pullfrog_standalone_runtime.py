"""One transition per call, assembled by the trusted host, never by PR input.

The host owns authenticated delivery, fencing, independent evidence and hard
resource limits. None of these ports is discovered from environment or JSON.
In particular neither local Store implementation authorizes a hosted effect.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
import math
import threading
import time

import pullfrog_standalone_admission as admission
import pullfrog_standalone_contract as contract
import pullfrog_standalone_decision as decision
import pullfrog_standalone_openai as direct
import pullfrog_standalone_worker as worker
from pullfrog_standalone_controller import require
from pullfrog_standalone_effect_guard import EffectGuard


@dataclass(frozen=True)
class DirectDecision:
    """Host-only factory. The secret supplier is never given to another port."""
    credential: object
    host_identity: str
    deadline_monotonic: float
    cancel: object

    def build(self, digest, before_send):
        return direct.OpenAIDecisions(
            api_key=self.credential(), expected_payload_digest=digest,
            deadline_monotonic=self.deadline_monotonic, cancel=self.cancel,
            host_identity=self.host_identity, pre_post=before_send,
        )


class Runtime:
    """A single authenticated request bound to one independently fenced slot.

    controller and checkpoints must share the same host transaction boundary.
    reservations.consume is atomic, durable, non-refundable and refuses replay
    by effect_id, even after a lost response, restart or generation change.
    """

    def __init__(self, *, request, controller, checkpoints, reservations, policy_loader,
                 actions, decision_source, coding, publisher, observer, execution,
                 cancel, now=lambda: int(time.time()), clock=time.monotonic):
        self.request = contract.validate_request(request)
        self.controller, self.checkpoints = controller, checkpoints
        self.reservations, self.policy_loader = reservations, policy_loader
        self.actions, self.decision_source = actions, decision_source
        self.coding, self.publisher, self.observer = coding, publisher, observer
        self.execution = copy.deepcopy(execution)
        self.cancel, self.now, self.clock = cancel, now, clock
        self._start, self._wall = clock(), now()
        self._last = self._wall
        identities = [self.execution[key] for key in ('executor_id', 'validator_id', 'publisher_id')]
        require(len(set(identities)) == 3 and self.execution['worker_write_credentials'] is False
                and coding is not publisher and observer is not publisher, 'actor_separation_required')

    def _record(self, phase=None, expected=None):
        record = self.checkpoints.read()
        require(type(record) is dict, 'recovery_checkpoint_required')
        doc = record['document']
        require(record['digest'] == contract.digest(doc)
                and (expected is None or record['digest'] == expected)
                and doc['sequence'] == record['sequence']
                and doc['previous_digest'] == record['previous_digest']
                and contract.digest(doc['request']) == contract.digest(self.request)
                and contract.digest(doc['state']['request']) == contract.digest(self.request),
                'checkpoint_mismatch')
        require(phase is None or doc['phase'] == phase, 'unexpected_phase')
        contract.validate_binding(doc['binding'], self.request, head_sha=doc['state']['current_head'])
        slot = {key: self.request[key] for key in ('repository_slug', 'pr_number')}
        require(record['ack_id'] == contract.digest(dict(slot=slot, sequence=record['sequence'],
                digest=record['digest'], generation=record['generation'])), 'checkpoint_ack_mismatch')
        return record

    def _time(self):
        wall, elapsed = self.now(), self.clock() - self._start
        require(type(wall) is int and math.isfinite(elapsed) and elapsed >= 0
                and wall >= self._wall, 'clock_regression')
        self._last = max(wall, self._last, self._wall + int(elapsed))
        return self._last

    def _deadline(self, doc):
        deadline = min(self.request['expires_at'],
                       doc['state']['started_at'] + self.request['budget']['max_seconds'])
        if doc['phase'] in ('worker_ready', 'publication_pending'):
            deadline = min(deadline, doc['artifacts']['worker_plan']['deadline'])
        return deadline

    def _guard(self, record):
        doc = record['document']
        state = doc['state']
        now = self._time()
        require(now >= state['started_at'] + state['seconds'] - 1, 'clock_regression')
        guard = EffectGuard(self.request, state, doc['binding'],
                            policy_loader=self._policy_for(record), now=now, clock=self.clock)
        guard.deadline = self._deadline(doc)
        guard.check()
        return guard

    def _active(self, record):
        doc = record['document']
        require(doc['state']['in_flight'] is True, 'inactive_attempt')
        guard = self._guard(record)
        self.actions.bounded(guard).current(copy.deepcopy(self.request), doc['binding']['head_sha'], mutation=True)
        current = self._record(expected=record['digest'])
        require(current['ack_id'] == record['ack_id'], 'checkpoint_ack_mismatch')
        guard.check()
        now = self._time()
        require(now < guard.deadline, 'original_deadline_exhausted')
        return now

    def _qualified(self, record):
        ack = {k: record[k] for k in ('digest', 'ack_id', 'generation', 'sequence', 'previous_digest')}
        require(self.checkpoints.authorize_hosted_effect(copy.deepcopy(ack)) is True,
                'hosted_checkpoint_unqualified')
        return ack

    def _plan(self, record, name):
        doc = record['document']
        plan = doc['artifacts'][name]
        worker.checked(plan)
        attempt = doc['state']['attempts']
        contract.validate_binding(plan['binding'], self.request, head_sha=doc['binding']['head_sha'])
        require(type(plan['attempt']) is int and plan['attempt'] == attempt
                and plan['claim_id'] == contract.digest(dict(binding=doc['binding'], attempt=attempt))
                and plan['evidence_digest'] == doc['artifacts']['evidence']['evidence_digest']
                and plan['merge_allowed'] is False, 'stale_execution_plan')
        return plan

    def _claim(self, record, kind, subject, *, disclosure=None):
        """No effect on a missing or ambiguous durable acknowledgement."""
        doc = record['document']
        self._active(record)
        ack = self._qualified(record)
        identity = dict(kind=kind, binding=doc['binding'], attempt=doc['state']['attempts'],
                        subject_digest=contract.digest(subject))
        effect_id = contract.digest(identity)
        deadline = self._deadline(doc)
        envelope = dict(identity=identity, effect_id=effect_id, checkpoint=ack, deadline=deadline,
                        budget=self.request['budget'], usage={k: doc['state'][k] for k in
                        ('attempts', 'seconds', 'cost_microusd')}, disclosure=disclosure)
        claim = self.reservations.consume(copy.deepcopy(envelope))
        require(type(claim) is dict and claim == {'effect_id': effect_id,
                'envelope_digest': contract.digest(envelope), 'status': 'consumed'}, 'reservation_unconfirmed')

        def guard():
            now = self._active(record)
            self._qualified(record)
            require(self.reservations.active(copy.deepcopy(claim)) is True, 'reservation_inactive')
            require(self._time() < deadline and not self.cancel.is_set(), 'work_no_longer_authorized')
            return max(now, self._last)
        guard()
        return effect_id, guard, claim

    def admit(self, event):
        require(self.checkpoints.read() is None, 'slot_already_initialized')
        require(event.get('kind') in ('workflow_dispatch', 'issue_comment'), 'explicit_request_required')
        return self.controller.advance(self.request, event, self.policy_loader(),
                                       expected_digest=None, now=self._time())

    def _decision(self, payload):
        record = self._record('decision_started')
        doc, source = record['document'], self.decision_source
        artifacts = doc['artifacts']
        evidence = artifacts['evidence']
        expected = dict(schema=decision.V2_INPUT_SCHEMA, request=self.request, binding=doc['binding'],
                        rubric_version=decision.V2_RUBRIC_VERSION, rubric=decision.V2_RUBRIC,
                        evidence=evidence, evidence_digest=evidence['evidence_digest'],
                        eligible_actions=artifacts['eligible_actions'])
        digest = contract.digest(expected)
        require(contract.digest(payload) == digest, 'decision_payload_drift')
        self._active(record)
        # Even constructing the provider requires an independently qualified
        # checkpoint. The adapter invokes before_send immediately before POST.
        self._qualified(record)
        admitted = False
        effect = None

        def before_send(manifest):
            nonlocal admitted, effect
            require(not admitted and manifest['payload_digest'] == digest
                    and manifest['host_identity'] == source.host_identity
                    and manifest['endpoint'] == direct.ENDPOINT and manifest['model'] == direct.MODEL
                    and manifest['provider'] == 'openai' and manifest['post_started'] is False
                    and manifest['cost_status'] == 'not_sent'
                    and contract.digest(manifest['binding']) == contract.digest(doc['binding'])
                    and contract.digest(manifest['request_budget']) == contract.digest(self.request['budget'])
                    and manifest['original_worker_deadline'] == evidence['worker']['deadline']
                    and manifest['original_request_expires_at'] == self.request['expires_at']
                    and manifest['original_deadline_monotonic'] == source.deadline_monotonic
                    and math.isfinite(source.deadline_monotonic)
                    and self.clock() < manifest['deadline_monotonic'] <= source.deadline_monotonic,
                    'decision_disclosure_mismatch')
            effect, _, _ = self._claim(record, 'decision', expected, disclosure=manifest)
            admitted = True
            return True

        provider = source.build(digest, before_send)
        result = None
        try:
            result = provider(copy.deepcopy(expected))
        finally:
            if admitted:
                # Retain bounded facts even on cancellation or timeout. Never
                # persist raw responses, headers, arbitrary usage keys or text.
                receipt = provider.receipt
                usage = receipt.get('usage') or {}
                facts = {key: usage.get(key) if type(usage) is dict and contract._int(usage.get(key), 0)
                         else None for key in ('input_tokens', 'output_tokens')}
                sha = receipt.get('response_sha256')
                if not (type(sha) is str and len(sha) == 64 and all(c in '0123456789abcdef' for c in sha)):
                    sha = None
                outcome = dict(effect_id=effect, payload_digest=digest, response_sha256=sha,
                               post_started=receipt.get('post_started') is True,
                               cost_microusd=None, retry_allowed=False, usage=facts)
                require(self.reservations.record_outcome(copy.deepcopy(outcome)) == contract.digest(outcome),
                        'decision_outcome_unconfirmed')
        require(admitted and provider.receipt.get('post_started') is True, 'decision_reservation_missing')
        self._active(record)
        return result

    def route(self, *, expected_digest):
        record = self._record('admitted', expected_digest)
        self._active(record)
        request = copy.deepcopy(self.request)
        binding = record['document']['binding']
        context, destination = self.observer.context(request, copy.deepcopy(binding))
        return self.controller.route(self.policy_loader(), context, self.execution, destination,
            expected_digest=expected_digest, now=self._active(record), provider=self._decision,
            clock=self.clock, actions_port=self.actions, policy_loader=self._policy_for(record))

    def work(self, *, expected_digest):
        record = self._record('worker_ready', expected_digest)
        plan = self._plan(record, 'worker_plan')
        require(plan['execution'] == self.execution, 'execution_profile_drift')
        _, guard, _ = self._claim(record, 'coding', plan)
        candidate = self.coding.run(copy.deepcopy(self.request), copy.deepcopy(plan), guard=guard)
        return self.controller.bind_publication(candidate, expected_digest=expected_digest, now=guard())

    def publish(self, *, expected_digest):
        """Publish at most once. A timeout can only lead to independent readback."""
        record = self._record('publication_pending', expected_digest)
        artifacts = record['document']['artifacts']
        self._plan(record, 'worker_plan')
        plan = self._plan(record, 'publication_plan')
        require(plan['publisher_id'] == self.execution['publisher_id']
                and plan['worker_plan_digest'] == artifacts['worker_plan']['plan_digest']
                and plan['parent_sha'] == record['document']['binding']['head_sha']
                and plan['merge_allowed'] is False, 'publisher_identity_mismatch')
        effect_id, guard, _ = self._claim(record, 'publication', plan)
        permit = threading.Lock()

        def once():
            require(permit.acquire(blocking=False), 'publication_already_attempted')
            return guard()

        try:
            self.publisher.publish(copy.deepcopy(plan), effect_id=effect_id, before_send=once)
        except Exception:
            return {'status': 'reconcile_required', 'effect_id': effect_id, 'retry_allowed': False}
        return self.read_publication(expected_digest=expected_digest)

    def read_publication(self, *, expected_digest):
        record = self._record('publication_pending', expected_digest)
        plan = record['document']['artifacts']['publication_plan']
        # This must be an independent read-only authority, including after expiry.
        observed = self.observer.publication(copy.deepcopy(plan))
        return self.controller.reconcile(observed, self.policy_loader(), expected_digest=expected_digest,
                                         now=self._time())

    def dispatch(self, *, expected_digest):
        record = self._record('action_pending', expected_digest)
        intent = record['document']['artifacts']['action_intent']
        _, _, claim = self._claim(record, intent['action'], intent)

        reload_policy = self._policy_for(record)

        def dispatch_policy():
            current = self._record()
            if current['document']['phase'] == 'action_pending':
                require(current['ack_id'] == record['ack_id'], 'pending_action_drift')
            else:
                require(current['document']['phase'] == 'action_started'
                        and current['previous_digest'] == record['digest']
                        and current['generation'] == record['generation']
                        and contract.digest(current['document']['artifacts']['action_intent']) == contract.digest(intent),
                        'started_action_drift')
            self._qualified(current)
            require(self.reservations.active(copy.deepcopy(claim)) is True, 'reservation_inactive')
            return reload_policy()

        return self.controller.dispatch_action(self.policy_loader(), self.actions, expected_digest=expected_digest,
            now=self._active(record), clock=self.clock, policy_loader=dispatch_policy)

    def _policy_for(self, record):
        # Keep the original absolute limit even if the wall clock jumps forward
        # while the monotonic clock is paused. EffectGuard also checks elapsed time.
        deadline = self._deadline(record['document'])

        def load():
            require(not self.cancel.is_set(), 'request_cancelled')
            policy = self.policy_loader()
            require(not self.cancel.is_set(), 'request_cancelled')
            require(self._time() < deadline, 'effect_deadline_exhausted')
            return policy
        return load

    def read_action(self, *, expected_digest):
        record = self._record('action_started', expected_digest)
        return self.controller.reconcile_action(self.actions, expected_digest=expected_digest,
            now=self._time(), policy_loader=self._policy_for(record), clock=self.clock)

    def complete_ci(self, *, expected_digest):
        record = self._record('waiting_dependency', expected_digest)
        load = self._policy_for(record)
        return self.controller.complete_ci(load(), self.actions,
            expected_digest=expected_digest, now=self._time(), clock=self.clock, policy_loader=load)

    def complete_review(self, *, expected_digest):
        """A wakeup carries no verdict. All evidence comes from trusted readers."""
        record = self._record(expected=expected_digest)
        doc = record['document']
        require(doc['phase'] in ('waiting_dependency', 'admitted') and not doc['state']['in_flight'],
                'review_not_expected')
        binding = doc['binding']
        head = binding['head_sha']
        guard = self._guard(record)
        bounded = self.actions.bounded(guard)
        evidence = bounded.review(copy.deepcopy(self.request), head)
        contract.validate_binding(evidence['binding'], self.request, head_sha=head)
        require(evidence['status'] in ('clean', 'findings') and not evidence.get('blockers'),
                'incomplete_review')
        checks = self.observer.checks(copy.deepcopy(binding))
        require(contract.digest(checks['binding']) == contract.digest(binding), 'check_binding_mismatch')
        bounded.current(copy.deepcopy(self.request), head)
        guard.check()
        # The same clean review may arrive before its required checks finish.
        # Only a change to those checks can make that review newly actionable.
        require(type(checks.get('results')) is dict, 'invalid_check_results')
        results = {}
        if evidence['status'] == 'clean':
            results = {name: checks['results'].get(name)
                       for name in admission.required_checks(self.request)}
        snapshot = dict(binding=binding, review=evidence['evidence_digest'], checks=results)
        event = dict(kind='pullfrog_review_completed', head_sha=head,
                     delivery_id='review:' + contract.digest(snapshot),
                     observation=evidence, checks=results)
        policy = self._policy_for(record)()
        require(admission._authorized(self.request['initiator'], policy, self.request), 'authority_revoked')
        return self.controller.advance(self.request, event, policy,
                                       expected_digest=expected_digest, now=self._time())
