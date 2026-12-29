"""Offline publication with two disposable files and a real local Git receive-pack."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import pullfrog_remediation_reservations as store
import test_pullfrog_remediation_publisher as fixture

ATTEMPT, GRANT = "1" * 64, "a" * 64


class Anchor:
    """Test double for the independent durable compare-and-advance service."""

    def __init__(self, path):
        self.path = path

    def current(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT digest FROM checkpoint").fetchone()[0]

    def advance(self, prior, following):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute("UPDATE checkpoint SET digest=? WHERE digest=?",
                              (following, prior)).rowcount == 1


class Reservations(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = root / "local.sqlite"
        self.anchor = Anchor(root / "other.sqlite")
        with closing(sqlite3.connect(self.anchor.path)) as db, db:
            db.execute("CREATE TABLE checkpoint (digest TEXT)")
            db.execute("INSERT INTO checkpoint VALUES (?)", (store.initialize(self.path),))

    def invocation(self, advance=None):
        return store.Reservation(self.path, current=self.anchor.current,
                                 advance=advance or self.anchor.advance)

    def test_only_original_invocation_can_observe_its_in_flight_reservation(self):
        with self.invocation() as owner:
            owner.check(ATTEMPT, GRANT)
            self.assertEqual(owner.reserve(ATTEMPT, GRANT), dict(
                attempt_id=ATTEMPT, approval_digest=GRANT, state="consumed"))
            owner.check(ATTEMPT, GRANT)
            with self.invocation() as other, self.assertRaises(store.ReservationError):
                other.check(ATTEMPT, GRANT)
            with self.assertRaises(store.ReservationError):
                owner.check(ATTEMPT, "b" * 64)
        with self.assertRaises(store.ReservationError):
            owner.check(ATTEMPT, GRANT)
        with self.invocation() as new:
            new.reserve("2" * 64, GRANT)
        self.assertEqual(store.inspect(self.path, ATTEMPT)["approval_digest"], GRANT)

    def test_concurrent_consumption_has_one_winner(self):
        def consume(digit):
            try:
                with self.invocation() as record:
                    record.reserve(ATTEMPT, digit * 64)
                return True
            except store.ReservationError:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(consume, ("a", "b"))), 1)

    def test_checkpoint_outage_after_commit_does_not_refund(self):
        def offline(*_):
            raise TimeoutError("untrusted host detail")
        with self.invocation(offline) as record, self.assertRaisesRegex(
                store.ReservationError, "^reservation_unconfirmed$"):
            record.reserve(ATTEMPT, GRANT)
        self.assertEqual(store.inspect(self.path, ATTEMPT)["approval_digest"], GRANT)
        with self.invocation() as other, self.assertRaises(store.ReservationError):
            other.reserve("2" * 64, GRANT)

    def test_external_ack_requires_matching_readback_outside_transaction(self):
        observed = []
        def ack_without_commit(*_):
            with closing(sqlite3.connect(self.path, timeout=0)) as db:
                db.execute("BEGIN IMMEDIATE")
                observed.extend(db.execute("SELECT attempt, approval FROM consumed"))
            return True
        with self.invocation(ack_without_commit) as record, self.assertRaises(store.ReservationError):
            record.reserve(ATTEMPT, GRANT)
        self.assertEqual(observed, [(ATTEMPT, GRANT)])

    def test_grant_cannot_change_between_initial_receipt_and_reservation(self):
        with self.invocation() as record:
            record.check(ATTEMPT, GRANT)
            with self.assertRaises(store.ReservationError):
                record.reserve(ATTEMPT, "b" * 64)
        self.assertIsNone(store.inspect(self.path, ATTEMPT)["approval_digest"])

    def test_rollback_replacement_and_absent_storage_stay_closed(self):
        empty = self.path.read_bytes()
        with self.invocation() as record:
            record.reserve(ATTEMPT, GRANT)
        self.path.write_bytes(empty)
        with self.invocation() as restarted, self.assertRaises(store.ReservationError):
            restarted.reserve(ATTEMPT, GRANT)
        self.path.unlink()
        with self.invocation() as restarted, self.assertRaises(store.ReservationError):
            restarted.reserve(ATTEMPT, GRANT)
        self.assertFalse(self.path.exists())
        store.initialize(self.path)
        with self.invocation() as restarted, self.assertRaises(store.ReservationError):
            restarted.reserve(ATTEMPT, GRANT)

    def test_invalid_identity_and_nonprivate_storage_do_not_advance(self):
        expected = self.anchor.current()
        with self.invocation() as record, self.assertRaises(store.ReservationError):
            record.reserve(ATTEMPT, "bad")
        link = self.path.with_suffix(".link")
        os.link(self.path, link)
        with self.invocation() as record, self.assertRaises(store.ReservationError):
            record.reserve(ATTEMPT, GRANT)
        link.unlink()
        self.path.chmod(0o644)
        with self.invocation() as record, self.assertRaises(store.ReservationError):
            record.reserve(ATTEMPT, GRANT)
        self.assertEqual(self.anchor.current(), expected)

    def publisher(self):
        case = fixture.Publisher()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def publish(self, case, *, advance=None):
        attempt = case.claim["attempt_id"]
        digest = fixture.repair._digest(asdict(case.approval))
        with self.invocation(advance) as record:
            def collect():
                record.check(attempt, digest)
                return case.receipt

            def reserve(key, approved):
                result = record.reserve(key, approved)
                case.claimed.add(key)  # The synthetic mint endpoint asserts reservation order.
                return result

            return fixture.broker.publish(
                workspace=case.repo, reader=case, claim=case.claim, candidate=case.candidate,
                plan=case.plan, approval=case.approval, sign=lambda: "synthetic-app",
                current_grant=lambda: case.grant, fresh_receipt=collect, reserve=reserve)

    def test_lost_checkpoint_ack_prevents_mint_and_replay(self):
        case = self.publisher()

        def lost_ack(before, after):
            self.anchor.advance(before, after)
            raise TimeoutError

        with self.assertRaises(fixture.broker.Hold):
            self.publish(case, advance=lost_ack)
        with self.assertRaises(fixture.broker.Hold):
            self.publish(case)
        self.assertNotIn(("POST", fixture.MINT), case.calls)
        self.assertEqual((case.sent, case.head()), (0, case.old))

    def test_lost_git_ack_is_spent_after_process_restart_and_renewal(self):
        case = self.publisher()
        attempt = case.claim["attempt_id"]
        digest = fixture.repair._digest(asdict(case.approval))

        def lost_ack():
            raise TimeoutError

        case.after_post = lost_ack
        with self.assertRaises(fixture.broker.Hold):
            self.publish(case)
        self.assertEqual(case.head(), case.new)
        self.assertEqual(store.inspect(self.path, attempt), dict(
            attempt_id=attempt, approval_digest=digest, retry_allowed=False,
            publication_authorized=False))

        # A fresh interpreter opens both stores, with no previous Python state.
        restarted = """
import sys
sys.path.insert(0, sys.argv[1])
from test_pullfrog_remediation_reservations import Anchor, Path, store
anchor = Anchor(Path(sys.argv[3]))
with store.Reservation(Path(sys.argv[2]), current=anchor.current, advance=anchor.advance) as record:
    try:
        record.reserve(sys.argv[4], sys.argv[5])
    except store.ReservationError:
        print("held")
"""
        case.approval = case.grant = replace(case.approval, expires_at=case.approval.expires_at + 10)
        renewed = fixture.repair._digest(asdict(case.approval))
        result = subprocess.check_output(
            [sys.executable, "-IB", "-c", restarted, str(Path(__file__).resolve().parent),
             str(self.path), str(self.anchor.path), attempt, renewed], timeout=20, text=True)
        self.assertEqual(result.strip(), "held")
        case.claimed.clear()
        # Even a lagging PR read showing the old head cannot trigger another mint.
        with patch.object(case, "head", return_value=case.old), self.assertRaises(fixture.broker.Hold):
            self.publish(case)
        self.assertEqual((case.sent, case.head()), (1, case.new))
        self.assertEqual([p for m, p in case.calls if m != "GET"], [fixture.MINT, fixture.REVOKE])


if __name__ == "__main__":
    unittest.main()
