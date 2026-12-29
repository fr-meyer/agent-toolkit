"""Offline contract tests. These ports never run a CLI or certify a host."""
import copy
import threading
import unittest

import test_pullfrog_standalone_c as fixtures
import pullfrog_standalone_included_worker as included
import pullfrog_standalone_worker as worker
from pullfrog_standalone_contract import digest


class IncludedWorkerTests(unittest.TestCase):
    def setUp(self):
        f = fixtures.WorkerTests()
        f.setUp()
        self.request, self.plan, self.candidate = f.r, f.p, f.c
        self.candidate['cost_microusd'] = 0
        self.limits = dict(seconds=30, cpu_millis=500, memory_bytes=10000,
                           input_tokens=500, output_tokens=300, output_bytes=8000,
                           remote_jobs=1, cost_microusd=0)
        self.profile = dict(account_ref='fixture-account', node_id='fixture-node',
                            cli_sha256='a'*64, image_sha256='b'*64, build_sha256='c'*64,
                            requested_model='fixture', resolved_model='fixture-checkpoint',
                            privacy_policy_id='isolated', recipe_id='stdlib-v1',
                            pids=8, disk_bytes=16384, limits=self.limits)
        self.now = 112
        self.cancel = threading.Event()
        self.events = []
        self.spent = set()
        self.change_grant = self.change_record = lambda obj: None
        self.on_execute = lambda: None

    def guard(self):
        return self.now

    def verify(self, ctx):
        self.events.append('verify')
        grant = dict(context_digest=digest(ctx), reservation_id='only-grant',
                     capabilities=sorted(included.CAPABILITIES),
                     limits=dict(self.limits, pids=8, disk_bytes=16384),
                     expires_at=self.now + self.limits['seconds'])
        self.change_grant(grant)
        return grant

    def claim(self, grant):
        self.events.append('claim')
        if grant['reservation_id'] in self.spent:
            raise ValueError('consumed')
        self.spent.add(grant['reservation_id'])
        return dict(state='consumed', reservation_id=grant['reservation_id'],
                    context_digest=grant['context_digest'])

    def execute(self, handle, task, *, check):
        self.events.append('execute')
        self.assertEqual(set(task), {'task', 'source_head_sha', 'recipe_id', 'allowed_paths'})
        self.assertEqual(task['source_head_sha'], self.plan['binding']['head_sha'])
        self.on_execute()
        check()
        return {'candidate': 'ignored executor self-certification'}

    def reap(self, handle):
        self.events.append('reap')
        self.reaped = handle

    def readback(self, handle):
        self.events.append('readback')
        self.assertEqual(handle, self.reaped)
        record = dict(handle=handle, status='completed', cancelled=False,
                      quiescent=True, cleaned=True,
                      usage=dict(self.limits, pids=2, disk_bytes=2000),
                      candidate=copy.deepcopy(self.candidate),
                      candidate_digest=digest(self.candidate))
        self.change_record(record)
        return record

    def adapter(self, **overrides):
        host = included.HostPorts(**(dict(verify=self.verify, claim=self.claim,
                                          execute=self.execute, reap=self.reap,
                                          readback=self.readback) | overrides))
        return included.IncludedWorker(profile=self.profile, host=host, cancel=self.cancel)

    def rejected(self, adapter=None):
        with self.assertRaisesRegex(worker.WorkerError, '^included_worker_reconciliation_required$'):
            (adapter or self.adapter()).run(self.request, self.plan, guard=self.guard)

    def test_qualified_port_contract_revalidates_and_never_replays(self):
        adapter = self.adapter()
        candidate = adapter.run(self.request, self.plan, guard=self.guard)
        self.assertEqual(candidate, self.candidate)
        self.assertIsNot(candidate, self.candidate)
        self.assertEqual(self.events, ['verify', 'claim', 'execute', 'reap', 'readback'])
        self.rejected(adapter)
        self.rejected(self.adapter())
        self.assertEqual(self.events.count('execute'), 1)

    def test_no_implicit_host_or_pre_cancelled_call(self):
        self.rejected(included.IncludedWorker(profile=self.profile, host=None, cancel=self.cancel))
        self.cancel.set()
        self.rejected()
        self.assertFalse(self.events)

    def test_paid_fallback_multiple_jobs_or_unknown_limits_denied(self):
        for key, value in [('cost_microusd', 1), ('cost_microusd', False),
                           ('remote_jobs', 2), ('seconds', 0), ('input_tokens', None)]:
            with self.subTest(key=key):
                old = self.limits[key]
                self.limits[key] = value
                self.rejected()
                self.limits[key] = old
        self.assertFalse(self.events)

    def test_missing_host_evidence_or_mismatched_grant(self):
        for name in included.CAPABILITIES:
            self.change_grant = lambda g: g['capabilities'].remove(name)
            self.rejected()
        for mutate in [lambda g: g.update(context_digest='0'*64),
                       lambda g: g.update(expires_at=float(g['expires_at'])),
                       lambda g: g['limits'].update(cost_microusd=False),
                       lambda g: g['limits'].update(pids=9)]:
            self.change_grant = mutate
            self.rejected()
        self.assertNotIn('claim', self.events)

    def test_lost_or_wrong_claim_never_executes(self):
        def lost(grant):
            self.claim(grant)
            raise OSError('private details')
        self.rejected(self.adapter(claim=lost))
        self.rejected()
        self.rejected(self.adapter(claim=lambda grant: {'state': 'consumed'}))
        self.assertNotIn('execute', self.events)

    def test_revocation_after_claim_still_reaps(self):
        def revoke(grant):
            self.cancel.set()
            return self.claim(grant)
        self.rejected(self.adapter(claim=revoke))
        self.assertEqual(self.events, ['verify', 'claim', 'reap'])
        self.assertEqual(self.spent, {'only-grant'})

    def test_interruption_cleanup_and_no_replay(self):
        def lost():
            raise OSError('private details')
        for effect in [lost, self.cancel.set, lambda: setattr(self, 'now', 142),
                       lambda: setattr(self, 'now', 111)]:
            with self.subTest(effect=effect):
                self.events.clear()
                self.spent.clear()
                self.now = 112
                self.cancel.clear()
                self.on_execute = effect
                self.rejected()
                self.assertEqual(self.events[-2:], ['execute', 'reap'])
                self.assertEqual(self.spent, {'only-grant'})

    def test_cleanup_and_independent_usage_are_mandatory(self):
        for mutate in [lambda r: r.update(status='unknown'), lambda r: r.update(cleaned=False),
                       lambda r: r.update(quiescent=False), lambda r: r.update(cancelled=True),
                       lambda r: r['handle'].update(context_digest='0'*64),
                       lambda r: r.update(candidate_digest='0'*64),
                       lambda r: r['usage'].update(cost_microusd=1),
                       lambda r: r['usage'].update(cost_microusd=False),
                       lambda r: r['usage'].update(output_bytes=1),
                       lambda r: r['usage'].pop('memory_bytes'),
                       lambda r: r['usage'].update(input_tokens=501),
                       lambda r: r['usage'].update(remote_jobs=0)]:
            self.spent.clear()
            self.change_record = mutate
            self.rejected()
        self.assertEqual(self.events.count('readback'), 12)

    def test_authenticated_candidate_still_requires_trusted_tests_and_scope(self):
        self.candidate['tests']['results']['unit'] = 'skipped'
        self.rejected()
        self.spent.clear()
        self.candidate['tests']['results']['unit'] = 'passed'
        paths = ['elsewhere/file']
        self.candidate['seal'].update(changed_paths=paths, changed_paths_digest=digest(paths))
        self.rejected()

    def test_failed_reap_never_returns_candidate(self):
        def fail(handle):
            raise TimeoutError()
        self.rejected(self.adapter(reap=fail))
        self.assertNotIn('readback', self.events)
