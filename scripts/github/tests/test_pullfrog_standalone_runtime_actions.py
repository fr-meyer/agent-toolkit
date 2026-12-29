"""Runtime action and completion regressions using local ports and real reducers."""
import copy
import threading
import unittest
from unittest.mock import patch

import test_pullfrog_standalone_actions as actions
import test_pullfrog_standalone_store as storage
import pullfrog_standalone_contract as contract
import pullfrog_standalone_runtime as runtime


class RuntimeActionTests(unittest.TestCase):
    def setUp(self):
        self.t = storage.ControllerAdapterTests()
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)
        self.policy = self.t.f.policy
        self.cancel = threading.Event()
        self.now = 112
        self.tick = 0
        self.claim = None
        self.claim_active = True
        self.acknowledged = []
        self.disqualify_started = False
        self.checks_read = 0

    # Explicit host fixtures. They do not enable effects on the actual backend.
    def read(self):
        return self.t.backend.read()

    def authorize_hosted_effect(self, ack):
        current = self.read()
        self.assertEqual(ack['ack_id'], current['ack_id'])
        self.acknowledged.append(current['document']['phase'])
        return not (self.disqualify_started and current['document']['phase'] == 'action_started')

    def consume(self, envelope):
        self.assertIsNone(self.claim, 'reservation replayed')
        self.claim = dict(effect_id=envelope['effect_id'], envelope_digest=contract.digest(envelope),
                          status='consumed')
        return copy.deepcopy(self.claim)

    def active(self, claim):
        return self.claim_active and claim == self.claim

    def checks(self, binding):
        self.checks_read += 1
        return dict(binding=binding, results={'ci':'success', 'destination-guard':'success'})

    def create_runtime(self, port):
        return runtime.Runtime(request=self.t.f.request, controller=self.t.adapter, checkpoints=self,
            reservations=self, policy_loader=lambda: copy.deepcopy(self.policy), actions=port,
            decision_source=object(), coding=object(), publisher=object(), observer=self,
            execution=self.t.f.execution, cancel=self.cancel, now=lambda:self.now, clock=lambda:self.tick)

    def after_job_listing(self, callback):
        original = self.t.client.get
        def get(path, **bounds):
            value = original(path, **bounds)
            if '/jobs?' in path:
                callback()
            return value
        self.t.client.get = get

    def test_reservation_revoked_during_prerequisite_read_never_posts(self):
        port, digest = self.t.retry()
        service = self.create_runtime(port)
        self.after_job_listing(lambda: setattr(self, 'claim_active', False))
        held = service.dispatch(expected_digest=digest)
        self.assertIsNotNone(self.claim)
        self.assertFalse(self.claim_active)
        self.assertEqual(held['output']['reason'], 'reservation_inactive')
        self.assertEqual(self.t.client.posts, [])
        self.assertEqual(self.read()['document']['phase'], 'action_started')
        self.assertTrue(self.read()['document']['state']['in_flight'])
        with self.assertRaises(contract.ContractError):
            service.dispatch(expected_digest=held['journal_digest'])

    def test_unrelated_rerun_after_presend_revocation_cannot_release_claim(self):
        port, digest = self.t.retry()
        service = self.create_runtime(port)
        self.after_job_listing(lambda: setattr(self, 'claim_active', False))
        held = service.dispatch(expected_digest=digest)
        self.assertEqual(held['output']['reason'], 'reservation_inactive')
        self.assertEqual(self.t.client.posts, [])
        self.t.client.attempt = 2
        self.t.restart()
        observed = self.create_runtime(port).read_action(expected_digest=held['journal_digest'])
        self.assertEqual(observed['output']['status'], 'reconcile_required')
        self.assertTrue(self.read()['document']['state']['in_flight'])
        self.assertEqual(self.read()['document']['phase'], 'action_started')
        self.assertEqual(self.t.client.posts, [])

    def test_wall_time_exhaustion_during_dispatch_never_posts(self):
        port, digest = self.t.retry()
        service = self.create_runtime(port)
        self.after_job_listing(lambda: setattr(self, 'now', 210))
        held = service.dispatch(expected_digest=digest)
        self.assertEqual(held['output']['reason'], 'effect_deadline_exhausted')
        self.assertEqual(self.t.client.posts, [])
        self.assertTrue(self.read()['document']['state']['in_flight'])

    def test_post_requires_independent_qualification_of_new_started_ack(self):
        port, digest = self.t.retry()
        self.disqualify_started = True
        held = self.create_runtime(port).dispatch(expected_digest=digest)
        self.assertIn('action_pending', self.acknowledged)
        self.assertIn('action_started', self.acknowledged)
        self.assertEqual(held['output']['status'], 'reconcile_required')
        self.assertEqual(self.t.client.posts, [])

    def test_ambiguous_ci_post_observed_without_replay_then_completed_once(self):
        port, digest = self.t.retry()
        self.t.client.lost = True
        held = self.create_runtime(port).dispatch(expected_digest=digest)
        self.assertEqual(held['output']['status'], 'reconcile_required')
        self.assertEqual(len(self.t.client.posts), 1)
        self.t.restart()
        self.now = 114
        service = self.create_runtime(port)
        observed = service.read_action(expected_digest=held['journal_digest'])
        self.assertEqual(observed['output']['status'], 'observed')
        self.t.client.status, self.t.client.conclusion = 'completed', 'success'
        self.now = 115
        done = service.complete_ci(expected_digest=observed['journal_digest'])
        self.assertEqual(done['output']['action'], 'decide')
        self.assertEqual(self.read()['document']['state']['attempts'], 2)
        with self.assertRaises(contract.ContractError):
            service.complete_ci(expected_digest=done['journal_digest'])
        self.assertEqual(len(self.t.client.posts), 1)

    def waiting_ci(self):
        port = self.t.actions()
        waiting = self.t.route(self.t.admit(), 'unexpected', port)
        self.assertEqual(waiting['output']['decision']['next_action'], 'wait')
        self.t.client.status, self.t.client.conclusion = 'completed', 'success'
        return self.create_runtime(port), waiting['journal_digest']

    def test_ci_completion_reloads_authority_during_reads(self):
        service, digest = self.waiting_ci()
        self.after_job_listing(lambda: setattr(self, 'policy', dict(self.policy, initiators=[])))
        with self.assertRaisesRegex(contract.ContractError, 'authority_revoked'):
            service.complete_ci(expected_digest=digest)
        self.assertEqual(self.read()['digest'], digest)
        self.assertEqual(self.t.client.posts, [])

    def test_ci_completion_cannot_restart_after_original_deadline(self):
        service, digest = self.waiting_ci()
        self.after_job_listing(lambda: setattr(self, 'tick', 100))
        with self.assertRaisesRegex(contract.ContractError, 'deadline'):
            service.complete_ci(expected_digest=digest)
        self.assertEqual(self.read()['digest'], digest)

    def test_ci_completion_rechecks_wall_deadline_after_read(self):
        service, digest = self.waiting_ci()
        self.after_job_listing(lambda: setattr(self, 'now', 210))
        with self.assertRaisesRegex(contract.ContractError, 'deadline'):
            service.complete_ci(expected_digest=digest)
        self.assertEqual(self.read()['digest'], digest)

    def published(self):
        self.t.contract = contract
        intent, observation = self.t.publish_attempt(self.t.admit(), '2'*40, '3'*40, 111, v2=True)
        result = self.t.adapter.reconcile(observation, self.policy,
            expected_digest=intent['journal_digest'], now=114)
        self.now = 115
        client = actions.ReviewClient(self.t.f.request)
        client.head = '3'*40
        self.enterContext(patch.object(actions.legacy, 'HEAD_SHA', client.head))
        return self.create_runtime(client.port()), result['journal_digest']

    def test_revoked_actor_cannot_certify_successor_head(self):
        service, digest = self.published()
        self.policy = dict(self.policy, initiators=[])
        with self.assertRaisesRegex(contract.ContractError, 'authority_revoked'):
            service.complete_review(expected_digest=digest)
        self.assertEqual(self.checks_read, 0)
        self.assertEqual(self.read()['digest'], digest)

    def test_authority_revoked_while_collecting_checks_prevents_completion(self):
        service, digest = self.published()
        original = self.checks
        def revoke(binding):
            self.policy = dict(self.policy, initiators=[])
            return original(binding)
        self.checks = revoke
        with self.assertRaisesRegex(contract.ContractError, 'authority_revoked'):
            service.complete_review(expected_digest=digest)
        self.assertEqual(self.checks_read, 1)
        self.assertEqual(self.read()['digest'], digest)

    def test_clean_authenticated_successor_review_only_marks_human_readiness(self):
        service, digest = self.published()
        result = service.complete_review(expected_digest=digest)
        self.assertEqual(result['output']['reason'], 'ready_for_human')
        self.assertEqual(self.read()['document']['phase'], 'terminal')
        self.assertFalse(result['hosted_effect_allowed'])
        self.assertIsNone(self.claim)
        self.assertEqual(service.actions.client.posts, [])

    def test_clean_review_waits_for_checks_and_reconsiders_new_results(self):
        service, digest = self.published()
        results = {'ci': 'in_progress', 'destination-guard': 'success'}
        self.checks = lambda binding: dict(binding=binding, results=dict(results))
        blocked = service.complete_review(expected_digest=digest)
        self.assertEqual(blocked['output']['reason'], 'required_evidence_missing')
        results['unrelated'] = 'success'
        duplicate = service.complete_review(expected_digest=blocked['journal_digest'])
        self.assertEqual(duplicate['output']['reason'], 'duplicate_event')
        results['ci'] = 'success'
        done = service.complete_review(expected_digest=duplicate['journal_digest'])
        self.assertEqual(done['output']['reason'], 'ready_for_human')
        self.assertEqual(self.read()['document']['phase'], 'terminal')
        self.assertEqual(service.actions.client.posts, [])
        self.assertIsNone(self.claim)

    def test_review_dispatch_requires_attribution_before_completion(self):
        admitted = self.t.successor(v2=True)
        client = actions.ReviewClient(self.t.f.request)
        client.head = '3'*40
        self.t.f.context['binding'] = contract.binding(self.t.f.request, head_sha=client.head)
        self.t.f.destination['head_sha'] = client.head
        self.enterContext(patch.object(actions.legacy, 'HEAD_SHA', client.head))
        controls = client.verified_controls
        client.verified_controls = lambda *args, **kwargs: dict(controls(*args, **kwargs), verified_at=117)
        port = client.port()
        pending = self.t.route(admitted, 'request_review', port, now=116)
        self.now = 117
        service = self.create_runtime(port)
        sent = service.dispatch(expected_digest=pending['journal_digest'])
        self.assertEqual(sent['output']['status'], 'reconcile_required')
        self.now = 118
        client.review_id += 1
        held = service.read_action(expected_digest=sent['journal_digest'])
        self.assertEqual(held['output']['reason'], 'dispatch_causality_unavailable')
        with self.assertRaisesRegex(contract.ContractError, 'review_not_expected'):
            service.complete_review(expected_digest=held['journal_digest'])
        intent = self.read()['document']['artifacts']['action_intent']
        client.attest(intent, port.review(self.t.f.request, client.head))
        self.now = 119
        seen = service.read_action(expected_digest=held['journal_digest'])
        self.assertEqual(seen['output']['status'], 'observed')
        self.now = 120
        done = service.complete_review(expected_digest=seen['journal_digest'])
        self.assertEqual(done['output']['reason'], 'ready_for_human')
        self.assertEqual(len(client.posts), 1)
        self.assertEqual(self.checks_read, 1)


if __name__ == '__main__':
    unittest.main()
