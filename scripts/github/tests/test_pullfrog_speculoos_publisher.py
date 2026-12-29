"""Synthetic signed-evidence pipeline. The GitHub client and gh verifier are offline."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import io
from pathlib import Path
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pullfrog_speculoos_publisher as publisher

A = publisher.evidence
PREFIX = publisher.PREFIX
HEAD, BASE, MAIN = "a" * 40, "b" * 40, "c" * 40
BRANCH = "test/speculoos-shadow-fixture"
NOW = 1_800_000_000
CHECKS = f"{PREFIX}/commits/{HEAD}/check-runs?per_page=100&filter=all&check_name={A.CHECK_NAME}"


def iso(offset):
    return datetime.fromtimestamp(NOW + offset, timezone.utc).isoformat()


class PublisherTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.ledger = Path(root.name).resolve() / "attempts.sqlite"
        publisher.initialize_ledger(self.ledger)
        self.pin = publisher.Approval(99, 444, 555, 42, 108, HEAD, BASE, MAIN, 111, 1, 222, NOW + 600)
        self.context = dict(operator_id=99, app_id=444, installation_id=555,
                            permissions={"checks": "write", "metadata": "read"},
                            active=True, repository_ids=[42], expires_at=NOW + 300)
        self.now = NOW
        self.enterContext(patch.object(publisher.time, "time", side_effect=lambda: self.now))
        self.signature = self.enterContext(patch.object(A, "verify_signed_source"))
        checks = [dict(name=name, status="passed", detail="trusted_head=" + MAIN)
                  for name in sorted(A.REQUIRED_CHECKS)]
        report = A._canonical(dict(schema="agent-toolkit-speculoos-pr-contract/v1",
            status="ok", task_source="per-pr", task="speculoos-shadow-fixture", repository=A.REPO, checks=checks,
            blockers=[], head_ref=BRANCH, head_sha=HEAD, base_ref="dev", base_sha=BASE))
        binding = A.produce(report, repository_id=42, pr_number=108, head_ref=BRANCH,
                            head_sha=HEAD, base_ref="dev", base_sha=BASE, source_sha=MAIN,
                            run_id=111, run_attempt=1)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("contract.json", report)
            archive.writestr("attestation.json", A._canonical(binding))
        self.raw = buf.getvalue()
        repo = dict(id=42, full_name=A.REPO, default_branch="main")
        pr = dict(number=108, state="open", head=dict(repo=repo, ref=BRANCH, sha=HEAD),
                  base=dict(repo=repo, ref="dev", sha=BASE))
        run = dict(id=111, run_attempt=1, event="pull_request_target", path=A.WORKFLOW_PATH,
                   repository=repo, head_branch=BRANCH, head_sha=HEAD, status="completed",
                   conclusion="success", created_at=iso(-130), run_started_at=iso(-120), updated_at=iso(-60))
        artifact = dict(id=222, name=f"speculoos-pr-108-{HEAD}-111-1", expired=False,
                        digest="sha256:" + hashlib.sha256(self.raw).hexdigest(), expires_at=iso(7200),
                        workflow_run=dict(id=111, repository_id=42, head_repository_id=42,
                                          head_sha=HEAD, head_branch=BRANCH))
        self.data = {
            PREFIX: repo, PREFIX + "/pulls/108": pr, PREFIX + "/actions/runs/111": run,
            PREFIX + "/actions/artifacts/222": artifact, CHECKS: dict(total_count=0, check_runs=[]),
        }
        for branch, sha in (("main", MAIN), ("dev", BASE)):
            self.data[PREFIX + "/git/ref/heads/" + branch] = dict(
                ref="refs/heads/" + branch, object=dict(type="commit", sha=sha))
        self.check = dict(id=333, app={"id": 444}, head_sha=HEAD, name=A.CHECK_NAME,
                          external_id="speculoos:v1:" + binding["binding_digest"],
                          status="completed", conclusion="success")
        self.posts = []
        self.reads = Counter()
        self.on_read = lambda path: None
        self.after_send = lambda: None

    def get(self, path):
        self.reads[path] += 1
        self.on_read(path)
        return self.data[path]

    def installation_context(self):
        return self.context

    def create_check_run(self, path, payload, *, context, before_send):
        before_send(lambda: publisher._authority(self, self.pin, lambda: self.now))
        self.posts.append((path, payload, context))
        self.data[CHECKS] = dict(total_count=1, check_runs=[self.check])
        self.after_send()
        return self.check

    def publish(self, **changes):
        return publisher.publish_check(self, lambda _: self.raw, self,
                                       approval=replace(self.pin, **changes), ledger=self.ledger)

    def test_single_check_only_and_verified_replay(self):
        receipt = self.publish()
        self.assertEqual((receipt["status"], receipt["delivery"], receipt["check_run_id"]),
                         ("verified", "created", 333))
        self.assertFalse(receipt["merge_allowed"])
        self.assertGreaterEqual(self.signature.call_count, 3)
        self.assertEqual(self.publish()["delivery"], "existing")
        self.assertEqual(self.posts, [(PREFIX + "/check-runs",
            {k: v for k, v in self.check.items() if k not in ("id", "app")}, self.context)])

    def test_wrong_pin_or_installation_never_writes(self):
        for field in ("operator_id", "app_id", "repository_id", "installation_id", "run_attempt"):
            with self.subTest(field=field), self.assertRaises(A.EvidenceError):
                self.publish(**{field: 10})
        for values in (dict(active=False), dict(repository_ids=[42, 43]), dict(expires_at=NOW),
                       dict(permissions={"contents": "write", "checks": "write"}), dict(app_id=True)):
            with patch.dict(self.context, values), self.assertRaises(A.EvidenceError):
                self.publish()
        self.assertFalse(self.posts)

    def test_changed_default_or_stable_revision_never_writes(self):
        for path, field, bad in (("", "default_branch", "dev"), ("/git/ref/heads/main", "object", {}),
                                 ("/git/ref/heads/dev", "object", {}), ("/pulls/108", "state", "closed"),
                                 ("/actions/runs/111", "updated_at", iso(-3700)),
                                 ("/actions/artifacts/222", "digest", "wrong")):
            with patch.dict(self.data[PREFIX + path], {field: bad}), self.assertRaises(A.EvidenceError):
                self.publish()
        self.assertFalse(self.posts)

    def test_second_signature_failure_and_restart_cannot_replay(self):
        self.signature.side_effect = [None, A.EvidenceError("invalid_signature")]
        with self.assertRaisesRegex(A.EvidenceError, "invalid_signature"):
            self.publish()
        self.signature.side_effect = None
        with self.assertRaises(A.EvidenceError):
            self.publish()
        self.assertFalse(self.posts)

    def test_changed_main_during_signature_prevents_create(self):
        def signature(*args, **kwargs):
            self.data[PREFIX + "/git/ref/heads/main"]["object"]["sha"] = BASE
        self.signature.side_effect = signature
        with self.assertRaisesRegex(A.EvidenceError, "live_ref_changed"):
            self.publish()
        self.assertFalse(self.posts)

    def test_slow_check_read_expires_authority_before_create(self):
        def expire(path):
            if path == CHECKS and self.reads[path] == 2:
                self.now += 400
        self.on_read = expire
        with self.assertRaisesRegex(A.EvidenceError, "publisher_authority_unavailable"):
            self.publish()
        self.assertFalse(self.posts)

    def test_revocation_during_last_pr_read_prevents_create(self):
        def revoke(path):
            if path == PREFIX + "/pulls/108" and self.reads[path] == 2:
                self.context["active"] = False
        self.on_read = revoke
        with self.assertRaisesRegex(A.EvidenceError, "publisher_authority_unavailable"):
            self.publish()
        self.assertFalse(self.posts)

    def test_pr_changed_during_duplicate_lookup_prevents_create(self):
        def drift(path):
            if path == CHECKS and self.reads[path] == 2:
                self.data[PREFIX + "/pulls/108"]["head"]["sha"] = BASE
        self.on_read = drift
        with self.assertRaisesRegex(A.EvidenceError, "approved_revision_changed"):
            self.publish()
        self.assertFalse(self.posts)

    def test_unrelated_repository_counters_do_not_spend_the_head(self):
        def update(path):
            if path == PREFIX + "/pulls/108":
                for side in ("head", "base"):
                    self.data[path][side]["repo"].update(
                        open_issues_count=self.reads[path], pushed_at=iso(self.reads[path]))
        self.on_read = update
        self.assertEqual(self.publish()["delivery"], "created")
        self.assertEqual(len(self.posts), 1)

    def test_repository_identity_change_on_readback_still_blocks(self):
        def rename():
            self.data[PREFIX + "/pulls/108"]["base"]["repo"]["full_name"] = "wrong/repo"
        self.after_send = rename
        with self.assertRaisesRegex(A.EvidenceError, "repository_identity_changed"):
            self.publish()
        self.assertEqual(len(self.posts), 1)

    def test_matching_check_appearing_after_reservation_is_only_reconciled(self):
        def observed(path):
            if path == CHECKS and self.reads[path] == 2:
                self.data[CHECKS] = dict(total_count=1, check_runs=[self.check])
        self.on_read = observed
        self.assertEqual(self.publish()["delivery"], "reconciled")
        self.assertFalse(self.posts)

    def test_check_readback_must_match_the_response_id(self):
        def substitute():
            self.data[CHECKS]["check_runs"] = [dict(self.check, id=334)]
        self.after_send = substitute
        with self.assertRaisesRegex(A.EvidenceError, "publication_readback_changed"):
            self.publish()
        self.assertEqual(len(self.posts), 1)

    def test_hidden_duplicate_wrong_app_or_wrong_binding_never_writes(self):
        for count, rows in ((2, [self.check]), (2, [self.check, self.check]),
                            (1, [dict(self.check, app={"id": 999})]),
                            (1, [dict(self.check, external_id="wrong")])):
            self.data[CHECKS] = dict(total_count=count, check_runs=rows)
            with self.assertRaises(A.EvidenceError):
                self.publish()
        self.assertFalse(self.posts)

    def test_lost_response_reconciles_without_retry(self):
        def lost_response():
            raise TimeoutError("untrusted transport detail")
        self.after_send = lost_response
        self.assertEqual(self.publish()["delivery"], "reconciled")
        self.assertEqual(len(self.posts), 1)

    def test_missing_readback_is_not_a_retry_permit(self):
        def lost_response():
            self.data[CHECKS] = dict(total_count=0, check_runs=[])
            raise TimeoutError("untrusted transport detail")
        self.after_send = lost_response
        for attempt in range(2):
            with self.assertRaisesRegex(A.EvidenceError, "head_check_ambiguous_or_missing"):
                self.publish()
        self.assertEqual(len(self.posts), 1)

    def test_changed_dev_after_send_is_not_success(self):
        def drift():
            self.data[PREFIX + "/git/ref/heads/dev"]["object"]["sha"] = HEAD
        self.after_send = drift
        with self.assertRaisesRegex(A.EvidenceError, "live_ref_changed"):
            self.publish()
        self.assertEqual(len(self.posts), 1)

    def test_concurrent_ledger_reservations_have_one_winner(self):
        barrier = Barrier(2)
        def claim(_):
            barrier.wait(timeout=5)
            return publisher._claim(self.ledger, self.pin, "a" * 64)
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(claim, range(2))), [False, True])
        with self.assertRaisesRegex(A.EvidenceError, "head_already_bound"):
            publisher._claim(self.ledger, self.pin, "b" * 64)

    def test_missing_ledger_does_not_bootstrap_another_send(self):
        self.ledger.unlink()
        with self.assertRaisesRegex(A.EvidenceError, "publisher_ledger_unavailable"):
            self.publish()
        self.assertFalse(self.ledger.exists())
        self.assertFalse(self.posts)


if __name__ == "__main__":
    unittest.main()
