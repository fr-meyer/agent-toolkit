"""Reopen a real SQLite file between operations. All external ports are isolated."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import test_pullfrog_standalone_actions as actions
import test_pullfrog_standalone_controller as fixtures
import test_pullfrog_standalone_github as github
import test_pullfrog_standalone_included_worker as coding
import test_pullfrog_standalone_openai as network
import pullfrog_standalone_contract as contract
import pullfrog_standalone_runtime as runtime
import pullfrog_standalone_sqlite as sqlite


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.ControllerTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.r = self.f.request
        self.path = Path(self.f.temp.name) / 'journal.db'
        self.http = network.AdapterTests()
        self.http.setUp()
        self.addCleanup(self.http.doCleanups)
        self.http.now = 111
        response = network.answer()
        response['answers'][0].update(choice='implement_fix', probabilities=[
            dict(value='no_action', probability=.1), dict(value='ask_human', probability=.1),
            dict(value='implement_fix', probability=.8)])
        self.http.raw = json.dumps(response).encode()
        self.worker = coding.IncludedWorkerTests()
        self.worker.setUp()
        self.writes, self.effects, self.outcomes = [], {}, []
        self.client = actions.Client(self.r)
        self.client.status, self.client.conclusion = 'completed', 'success'
        self.port = actions.actions.Actions(self.client, dict(ci_run_id=7, ci_workflow_id=8))
        self.observer = SimpleNamespace(context=lambda *a: (self.f.context, self.f.destination),
                                        publication=self.observe)
        self.create = True
        self.lost = self.repeat = self.lose_receipt = False
        self.open()

    def open(self, *, qualified_fixture=True):
        self.backend = sqlite.SQLiteBackend(self.path, self.r['repository_slug'], self.r['pr_number'],
                                            create=self.create)
        self.create = False
        # Synthetic host acknowledgement only in these tests. Local stores
        # refuse to authorize any live effect even after an exact readback.
        checkpoints = SimpleNamespace(read=self.backend.read, authorize_hosted_effect=lambda ack:
            ack['ack_id'] == self.backend.read()['ack_id']) if qualified_fixture else self.backend
        self.host = runtime.Runtime(
            request=self.r, controller=sqlite.ControllerAdapter(self.backend), checkpoints=checkpoints,
            reservations=self, policy_loader=lambda: self.f.policy, actions=self.port,
            decision_source=runtime.DirectDecision(lambda: 'offline-only', 'fixture', 80, self.http.cancel),
            coding=self.worker.adapter(), publisher=self, observer=self.observer,
            execution=self.f.execution, cancel=self.http.cancel, now=lambda: self.http.now,
            clock=lambda: self.http.monotonic)

    def consume(self, envelope):
        key = envelope['effect_id']
        if key in self.effects:
            raise contract.ContractError('already_consumed')
        self.effects[key] = envelope
        return dict(effect_id=key, envelope_digest=contract.digest(envelope), status='consumed')

    def active(self, claim):
        return claim['effect_id'] in self.effects

    def record_outcome(self, outcome):
        self.outcomes.append(outcome)
        return None if self.lose_receipt else contract.digest(outcome)

    def publish(self, plan, *, effect_id, before_send):
        self.assertIn(effect_id, self.effects)
        before_send()
        self.writes.append(copy.deepcopy(plan))
        if self.repeat:
            before_send()
            self.writes.append(plan)
        if self.lost:
            raise TimeoutError()

    def observe(self, plan):
        self.assertEqual(self.writes, [plan])
        return dict(binding=plan['binding'], plan_digest=plan['plan_digest'], read_status='ok',
                    repository_slug=self.r['repository_slug'], head_ref=self.r['head_ref'],
                    head_sha=plan['result_head_sha'], parent_sha=plan['parent_sha'],
                    patch_digest=plan['patch_digest'])

    def route(self):
        admission = self.host.admit(self.f.event)
        return self.host.route(expected_digest=admission['journal_digest'])

    def ready(self):
        result = self.route()
        plan = result['output']['worker_plan']
        self.assertIsNotNone(plan, result['output']['decision'])
        self.worker.plan = plan
        self.worker.candidate.update(binding=plan['binding'], plan_digest=plan['plan_digest'],
                                     evidence_digest=plan['evidence_digest'])
        self.http.now = self.worker.now
        self.open()
        return result['journal_digest']

    def pending(self):
        digest = self.ready()
        result = self.host.work(expected_digest=digest)
        self.assertEqual(self.worker.events, ['verify', 'claim', 'execute', 'reap', 'readback'])
        self.open()
        return result['journal_digest']

    def test_single_effects_durable_outcomes_and_independent_readback(self):
        digest = self.pending()
        result = self.host.publish(expected_digest=digest)
        self.assertEqual(result['output']['receipt']['status'], 'published')
        self.assertIs(result['output']['receipt']['merge_allowed'], False)
        self.assertEqual([e['identity']['kind'] for e in self.effects.values()],
                         ['decision', 'coding', 'publication'])
        self.assertEqual(self.backend.read()['document']['state']['current_head'], '3' * 40)
        self.assertEqual(len(self.http.events), 1)
        outcome, = self.outcomes
        self.assertEqual(outcome['usage'], {'input_tokens': 25, 'output_tokens': 7})
        self.assertIsNone(outcome['cost_microusd'])
        self.assertNotIn('raw_response', outcome)
        self.assertNotIn('offline-only', str(self.backend.records))
        self.assertNotIn(self.r['task'], str(self.writes))
        with self.assertRaises(contract.ContractError):
            self.host.publish(expected_digest=digest)

    def test_ambiguous_publish_after_restart_is_observed_never_replayed(self):
        self.lost = True
        digest = self.pending()
        self.assertEqual(self.host.publish(expected_digest=digest)['status'], 'reconcile_required')
        self.open()
        with self.assertRaisesRegex(contract.ContractError, 'already_consumed'):
            self.host.publish(expected_digest=digest)
        self.http.now = 1200
        observed = self.host.read_publication(expected_digest=digest)
        self.assertEqual(observed['output']['receipt']['status'], 'published')
        self.assertTrue(self.backend.read()['document']['state']['terminal'])
        self.assertEqual(len(self.writes), 1)

    def test_one_publisher_permit(self):
        self.repeat = True
        digest = self.pending()
        self.assertFalse(self.host.publish(expected_digest=digest)['retry_allowed'])
        self.assertEqual(len(self.writes), 1)

    def test_unbound_diagnostic_request_cannot_start_provider(self):
        self.r.pop('pr_authority_digest')
        self.open()
        with self.assertRaisesRegex(contract.ContractError, 'pr_authority_drift'):
            self.route()
        self.assertFalse(self.http.events or self.effects)

    def test_untrusted_author_cannot_start_provider(self):
        self.client.author['id'] += 1
        with self.assertRaisesRegex(contract.ContractError, 'pr_authority_denied'):
            self.route()
        self.assertFalse(self.http.events or self.effects)

    def test_another_trusted_author_cannot_inherit_a_worker_plan(self):
        digest = self.ready()
        self.client.author = dict(id=285669409, login='mergeguez[bot]', type='Bot')
        with self.assertRaisesRegex(contract.ContractError, 'pr_authority_drift'):
            self.host.work(expected_digest=digest)
        self.assertFalse(self.worker.events)
        self.assertEqual(len(self.effects), 1)

    def test_policy_change_blocks_publication_even_if_author_is_still_listed(self):
        from unittest.mock import patch
        digest = self.pending()
        policy = copy.deepcopy(actions.legacy.POLICY)
        policy['trusted_authors'].append(dict(account_id=999999999, login='other-user', type='User'))
        with patch.object(actions.actions.author_policy, 'load_policy', return_value=policy):
            with self.assertRaisesRegex(contract.ContractError, 'pr_authority_drift'):
                self.host.publish(expected_digest=digest)
        self.assertFalse(self.writes)
        self.assertEqual(len(self.effects), 2)

    def test_unqualified_store_cannot_send(self):
        self.open(qualified_fixture=False)
        self.assertIsNone(self.route()['output']['worker_plan'])
        self.assertFalse(self.http.events or self.effects)

    def test_missing_outcome_ack_holds_worker(self):
        self.lose_receipt = True
        self.assertIsNone(self.route()['output']['worker_plan'])
        self.assertEqual(len(self.effects), 1)
        self.assertFalse(self.worker.events)

    def test_cancellation_and_ref_drift_before_worker(self):
        digest = self.ready()
        self.client.head = '4' * 40
        with self.assertRaises(contract.ContractError):
            self.host.work(expected_digest=digest)
        self.client.head = self.r['head_sha']
        self.http.cancel.set()
        with self.assertRaises(contract.ContractError):
            self.host.work(expected_digest=digest)
        self.assertFalse(self.worker.events)
        self.assertEqual(len(self.effects), 1)

    def test_lost_coding_ack_and_cleanup_cannot_reopen_claim(self):
        digest = self.ready()
        self.backend.lose_next_ack = True
        with self.assertRaisesRegex(ValueError, 'ambiguous_ack'):
            self.host.work(expected_digest=digest)
        self.open()
        with self.assertRaises(contract.ContractError):
            self.host.work(expected_digest=digest)
        self.assertEqual(self.worker.events.count('execute'), 1)
        self.assertEqual(self.backend.read()['document']['phase'], 'publication_pending')
        self.assertFalse(self.writes)

    def test_expiry_after_observing_destination(self):
        digest = self.pending()
        self.http.now = 211
        with self.assertRaises(contract.ContractError):
            self.host.publish(expected_digest=digest)
        self.assertFalse(self.writes)

    def test_authenticated_ingress_excludes_event_substitution(self):
        fixture = github.GitHubAdmissionTests()
        fixture.setUp()
        ingress = Mock()
        ingress.authenticate.return_value = dict(kind='issue_comment', run_id=1, event=fixture.event)
        bound = Mock(request=fixture.build(for_execution=True)['request'], now=lambda: 110)
        def admit():
            return github.gh.admit_authenticated_delivery(b'opaque', ingress=ingress, runtime=bound,
                                                          client=fixture.client, policy=fixture.policy)
        admit()
        bound.admit.assert_called_once_with(fixture.build()['event'])
        fixture.pr['body'] = 'different task'
        with self.assertRaisesRegex(contract.ContractError, 'ingress_request_drift'):
            admit()
        self.assertEqual(bound.admit.call_count, 1)


if __name__ == '__main__':
    unittest.main()
