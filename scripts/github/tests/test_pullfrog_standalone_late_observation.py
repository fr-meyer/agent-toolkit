"""Offline read-only evidence tests against real held source-controller state."""
import copy
import json
import unittest
import test_pullfrog_standalone_actions as fixtures
import pullfrog_standalone_contract as k
import pullfrog_standalone_controller as ctl
from pullfrog_standalone_effect_guard import observe_late_action


class LateObservationTests(unittest.TestCase):
    setUp = fixtures.ActionTests.setUp
    load = fixtures.ActionTests.load
    admit = fixtures.ActionTests.admit
    route = fixtures.ActionTests.route
    port = fixtures.ActionTests.port
    request_review = fixtures.ActionTests.request_review
    dispatch_review = fixtures.ActionTests.dispatch_review
    retry_intent = fixtures.ActionTests.retry_intent

    def hold(self, *, review=False):
        if review:
            self.actions, routed = self.request_review()
            result = self.dispatch_review(self.actions, routed)
            self.client.review_id += 1
            run_id, review_id = 222, 11
        else:
            self.actions, routed = self.retry_intent()
            self.client.lost = True
            result = ctl.dispatch_action(self.journal, self.policy, self.actions,
                expected_digest=routed['journal_digest'], now=112, clock=lambda:0)
            run_id, review_id = 7, None
        self.assertEqual(result['output']['status'], 'reconcile_required')
        self.prior = self.load()
        self.digest = result['journal_digest']
        self.effect = self.prior['artifacts']['action_intent']['effect_id']
        prefix = '/repos/fr-meyer/agent-toolkit'
        targets = [f'{prefix}/actions/runs/{run_id}']
        if review:
            targets.append(f'{prefix}/pulls/1/reviews/11')
        self.grant = dict(schema='pullfrog-late-observation-grant.v1', scope='observation_only',
            effect_id=self.effect, journal_digest=self.digest, reason='deadline_elapsed', authority_id=54,
            valid_from=1100, expires_at=1110, run_id=run_id, review_id=review_id, targets=targets)
        self.reads = []
        self.tick = 0
        owner = self

        class Reader:
            def get(self, target, *, timeout, before_send):
                owner.assertGreater(timeout, 0)
                owner.assertLessEqual(timeout, 10)
                before_send()
                owner.reads.append(target)
                return owner.client.get(target)
        self.reader = Reader()

    def observe(self, **overrides):
        options = dict(expected_digest=self.digest, effect_id=self.effect, reader=self.reader,
            grant_loader=lambda digest, effect: self.grant, now=1100, clock=lambda:self.tick)
        return observe_late_action(self.prior, **dict(options, **overrides))

    def assert_no_authority(self, result):
        self.assertEqual(result['status'], 'observation_only')
        self.assertTrue(result['hold_preserved'])
        self.assertEqual(result['dispatch_causality'], 'unavailable')
        for key in ('write_allowed', 'merge_allowed', 'replay_allowed'):
            self.assertIs(result[key], False)
        self.assertEqual(result['original_deadline'], 210)
        self.assertEqual(result['digest'], k.digest({key:v for key,v in result.items() if key != 'digest'}))
        self.assertEqual(self.reads, self.grant['targets'])
        self.assertEqual(self.prior, self.load())
        self.assertEqual(k.digest(self.prior), self.digest)
        self.assertEqual(len(self.client.posts), 1)
        self.assertNotIn(self.request['task'], json.dumps(result))
        with self.assertRaises(k.ContractError):
            ctl.validate_action_receipt(self.prior['artifacts']['action_intent'], result)

    def test_late_retry_observation_does_not_release_claim(self):
        self.hold()
        self.assert_no_authority(self.observe())
        self.assertEqual(self.load()['phase'], 'action_started')
        with self.assertRaises(k.ContractError):
            ctl.dispatch_action(self.journal, self.policy, self.actions, expected_digest=self.digest, now=1100)

    def test_late_review_observation_preserves_claim_and_hides_review_body(self):
        self.hold(review=True)
        result = self.observe()
        self.assert_no_authority(result)
        self.assertNotIn('PULLFROG_DIVIDER', json.dumps(result))
        self.assertEqual(result['review_id'], 11)
        self.assertEqual(result['run_id'], 222)

    def test_revocation_preserves_ordinary_guard(self):
        self.hold()
        self.policy['initiators'] = []
        self.grant.update(valid_from=115, expires_at=125, reason='write_authority_revoked')
        self.assert_no_authority(self.observe(now=115))
        held = ctl.reconcile_action(self.journal, self.actions, expected_digest=self.digest, now=115, policy=self.policy)
        self.assertEqual(held['output']['reason'], 'authority_revoked')
        self.assertEqual(len(self.client.posts), 1)

    def test_unqualified_or_substituted_grants_never_issue_a_read(self):
        self.hold()
        original = self.grant
        for key, value in dict(unknown=True, run_id=True, effect_id='e'*64, journal_digest='f'*64,
                targets=['/repos/other/repo/actions/runs/7'], authority_id=False, scope='write',
                reason='other', expires_at=1200, valid_from=1101).items():
            with self.subTest(key=key), self.assertRaises(k.ContractError):
                self.grant = dict(original, **{key:value})
                self.observe()
        self.grant = original
        for changes in (dict(expected_digest='b'*64), dict(effect_id='a'*64), dict(grant_loader=None),
                        dict(reader=self.client),
                        dict(grant_loader=lambda *_:True), dict(now=1110)):
            with self.assertRaises(k.ContractError):
                self.observe(**changes)
        self.grant.update(valid_from=120, expires_at=130)
        with self.assertRaises(k.ContractError):
            self.observe(now=120)
        self.assertEqual(self.reads, [])

    def test_grant_revocation_and_deadline_stop_followup(self):
        self.hold(review=True)
        get = self.reader.get
        for case in ('expired', 'revoked', 'wrong_source'):
            with self.subTest(case=case):
                self.reads.clear()
                self.tick = 0
                self.grant['authority_id'] = 54
                def changed(*args, **kwargs):
                    result = get(*args, **kwargs)
                    if case == 'expired': self.tick = 10
                    if case == 'revoked': self.grant['authority_id'] = 55
                    if case == 'wrong_source': result['head_sha'] = self.request['head_sha']
                    return result
                self.reader.get = changed
                with self.assertRaises(k.ContractError):
                    self.observe()
                self.assertEqual(self.reads, self.grant['targets'][:1])
        self.assertEqual(self.prior, self.load())

    def test_missing_transport_check_and_wrong_attempt_refused(self):
        self.hold()
        self.client.attempt = 3
        with self.assertRaisesRegex(k.ContractError, 'observation_run_mismatch'):
            self.observe()
        self.client.attempt = 2
        self.reader.get = lambda target, **bounds:self.client.get(target)
        with self.assertRaisesRegex(k.ContractError, 'observation_transport_unverified'):
            self.observe()


if __name__ == '__main__':
    unittest.main()
