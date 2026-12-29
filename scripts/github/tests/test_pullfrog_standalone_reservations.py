"""Real local files and processes. Provider, publisher and host authority are fixtures."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_pullfrog_standalone_runtime as fixtures
import pullfrog_standalone_contract as contract
from pullfrog_standalone_reservations import SQLiteReservations, StoreError


class ReservationTests(unittest.TestCase):
    def setUp(self):
        self.f = f = fixtures.RuntimeTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.now = lambda: f.http.now
        # New, positively provisioned empty database. Simulate the separate
        # host inventory by retaining each checkpoint before closing a port.
        self.initial = self.port().inventory()['checkpoint']
        self.attach(self.initial)
        original = f.open

        def reopen():
            checkpoint = self.ledger.inventory()['checkpoint']
            original()
            self.attach(checkpoint)
        f.open = reopen

    def port(self, checkpoint=None):
        return SQLiteReservations(self.f.backend, self.f.r, generation=1,
                                  expected_checkpoint=checkpoint, now=self.now)

    def attach(self, checkpoint):
        self.ledger = self.port(checkpoint)
        self.f.host.reservations = self.f.host.cancel = self.ledger

    def coding_envelope(self):
        self.f.ready()
        captured = []
        def intercept(envelope):
            captured.append(envelope)
            raise StoreError('before_consume')
        with patch.object(self.ledger, 'consume', side_effect=intercept):
            with self.assertRaisesRegex(StoreError, 'before_consume'):
                self.f.host.work(expected_digest=self.f.backend.read()['digest'])
        return captured[0]

    def test_runtime_reopens_for_each_operation_and_only_reconciles_lost_publication(self):
        f = self.f
        pending = f.pending()
        writes = []
        def publish(plan, *, effect_id, before_send):
            before_send()
            writes.append(plan)
            raise TimeoutError()
        f.host.publisher = SimpleNamespace(publish=publish)
        self.assertEqual(f.host.publish(expected_digest=pending)['status'], 'reconcile_required')
        inventory = self.ledger.inventory()
        self.assertFalse(inventory['hosted_effect_allowed'] or inventory['retry_allowed'])
        self.assertCountEqual([c['kind'] for c in inventory['claims'].values()],
                              ['decision', 'coding', 'publication'])
        outcome, = inventory['outcomes'].values()
        self.assertEqual(outcome['usage'], {'input_tokens': 25, 'output_tokens': 7})
        self.assertIsNone(outcome['cost_microusd'])
        self.assertNotIn(f.r['task'], str(inventory))
        with self.assertRaisesRegex(StoreError, 'outcome_already_recorded'):
            self.ledger.record_outcome(outcome)
        with self.assertRaisesRegex(StoreError, 'invalid_decision_outcome'):
            self.ledger.record_outcome(dict(outcome, raw_response='forbidden'))
        f.open()
        with self.assertRaisesRegex(StoreError, 'already_consumed'):
            f.host.publish(expected_digest=pending)
        self.assertEqual(len(writes), 1)
        f.writes = writes
        self.assertEqual(f.host.read_publication(expected_digest=pending)['output']['receipt']['status'],
                         'published')
        self.assertEqual(self.ledger.inventory()['claims'], inventory['claims'])

    def test_ci_reservation_survives_only_the_matching_started_transition(self):
        f = self.f
        f.client.conclusion = 'startup_failure'
        f.client.read_intent = lambda: f.backend.read()['document']['artifacts']['action_intent']
        f.host.actions = fixtures.actions.actions.Actions(f.client, dict(ci_run_id=7, ci_workflow_id=8,
            max_ci_retries=1, ci_retry_actor_id=88), retry_host=f.client)
        response = fixtures.network.answer()
        response['answers'][0].update(choice='retry_ci', probabilities=[
            dict(value='no_action', probability=.1), dict(value='ask_human', probability=.1),
            dict(value='retry_ci', probability=.7), dict(value='implement_fix', probability=.1)])
        f.http.raw = json.dumps(response).encode()
        pending = f.route()
        f.client.lost = True
        started = f.host.dispatch(expected_digest=pending['journal_digest'])
        self.assertEqual(started['output']['status'], 'reconcile_required')
        self.assertEqual(len(f.client.posts), 1)
        f.port = f.host.actions
        f.open()
        observed = f.host.read_action(expected_digest=started['journal_digest'])
        self.assertEqual(observed['output']['status'], 'observed')
        self.assertEqual(len(f.client.posts), 1)

    def test_no_host_qualification_or_implicit_recovery(self):
        envelope = self.coding_envelope()
        with self.assertRaisesRegex(StoreError, 'hosted_store_unqualified'):
            self.f.backend.authorize_hosted_effect(envelope['checkpoint'])
        with self.assertRaisesRegex(StoreError, 'checkpoint_required'):
            self.port().consume(envelope)
        with self.assertRaisesRegex(StoreError, 'checkpoint_mismatch'):
            self.port(self.initial)
        with self.assertRaisesRegex(StoreError, 'stale_fence'):
            SQLiteReservations(self.f.backend, self.f.r, generation=2)
        with self.assertRaisesRegex(StoreError, 'request_mismatch'):
            SQLiteReservations(self.f.backend, dict(self.f.r, task='other'), generation=1)
        for field, value in (('deadline', 999), ('checkpoint', {}), ('effect_id', 'a'*64),
                             ('budget', {}), ('usage', {}), ('identity', {})):
            with self.subTest(field=field), self.assertRaisesRegex(StoreError, 'envelope_mismatch'):
                self.ledger.consume(dict(envelope, **{field: value}))
        self.f.http.now = envelope['deadline']
        with self.assertRaisesRegex(StoreError, 'exhausted'):
            self.ledger.consume(envelope)
        self.assertFalse(self.f.worker.events)

    def test_cancellation_racing_a_claim_persists_and_never_refunds(self):
        envelope = self.coding_envelope()
        control = self.port(self.ledger.inventory()['checkpoint'])
        claim = self.ledger.consume(envelope)
        self.assertTrue(self.ledger.active(claim))
        self.assertFalse(self.port().active(claim))
        control.cancel()
        self.assertFalse(self.ledger.active(claim))
        self.f.open()
        self.assertTrue(self.ledger.is_set())
        with self.assertRaisesRegex(StoreError, 'inactive_request'):
            self.ledger.consume(envelope)
        self.assertIn(claim['effect_id'], self.ledger.inventory()['claims'])

    def test_cancel_after_provider_response_preserves_bounded_outcome(self):
        control = self.port(self.initial)
        original = self.ledger.record_outcome
        def cancel_then_record(outcome):
            control.cancel()
            return original(outcome)
        with patch.object(self.ledger, 'record_outcome', side_effect=cancel_then_record):
            with self.assertRaisesRegex(contract.ContractError, 'request_cancelled'):
                self.f.route()
        view = self.port().inventory()
        self.assertTrue(view['cancelled'])
        self.assertEqual(len(view['claims']), 1)
        self.assertEqual(len(view['outcomes']), 1)
        self.assertFalse(self.f.worker.events)

    def test_lost_claim_ack_has_no_usable_receipt_and_cannot_be_reissued(self):
        envelope = self.coding_envelope()
        self.f.backend.lose_next_ack = True
        with self.assertRaisesRegex(StoreError, 'ambiguous_ack'):
            self.ledger.consume(envelope)
        guessed = dict(effect_id=envelope['effect_id'], status='consumed',
                       envelope_digest=contract.digest(envelope))
        self.assertFalse(self.ledger.active(guessed))
        self.f.open()
        with self.assertRaisesRegex(StoreError, 'already_consumed'):
            self.ledger.consume(envelope)
        self.assertFalse(self.f.worker.events)

    def test_missing_and_damaged_ledger_do_not_initialize_new_claim_history(self):
        envelope = self.coding_envelope()
        self.ledger.consume(envelope)
        with closing(sqlite3.connect(self.f.path)) as db:
            for sql in ("UPDATE reservations SET ledger=x'7b7d'", "DELETE FROM reservations",
                        "DROP TABLE reservations"):
                with self.subTest(sql=sql), db:
                    db.execute(sql)
                self.assertTrue(self.ledger.is_set())
                with self.assertRaises(StoreError):
                    self.port()

    def test_competing_processes_only_one_can_consume_then_exit_abruptly(self):
        envelope = self.coding_envelope()
        checkpoint = self.ledger.inventory()['checkpoint']
        child = """import json, os, sys
sys.path.insert(0, sys.argv[1])
from pullfrog_standalone_reservations import SQLiteBackend, SQLiteReservations, StoreError
backend = SQLiteBackend(sys.argv[2], 'fr-meyer/agent-toolkit', 1)
envelope = json.loads(sys.stdin.read())
try:
    port = SQLiteReservations(backend, backend.read()['document']['request'],
        generation=1, expected_checkpoint=sys.argv[3], now=lambda:112)
    port.consume(envelope)
    os._exit(17)
except StoreError as error:
    if str(error) not in ('reservation_history_changed', 'recovery_checkpoint_mismatch'):
        raise
    os._exit(18)
"""
        cmd = [sys.executable, '-IB', '-c', child, str(Path(__file__).resolve().parents[1]),
               str(self.f.path), checkpoint]
        workers = [subprocess.Popen(cmd, stdin=subprocess.PIPE, text=True) for _ in range(2)]
        try:
            for worker in workers:
                worker.stdin.write(json.dumps(envelope))
                worker.stdin.close()
            self.assertCountEqual([p.wait(timeout=10) for p in workers], [17, 18])
        finally:
            for worker in workers:
                if worker.poll() is None:
                    worker.kill()
                worker.wait()
        self.f.open()
        self.assertIn(envelope['effect_id'], self.ledger.inventory()['claims'])
        with self.assertRaisesRegex(StoreError, 'already_consumed'):
            self.ledger.consume(envelope)
        self.assertFalse(self.f.worker.events)


if __name__ == '__main__':
    unittest.main()
