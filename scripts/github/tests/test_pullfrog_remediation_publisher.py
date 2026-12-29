"""Real local Git receive-pack, synthetic App and independent read ports. No network."""
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import pullfrog_remediation_publisher as broker
import test_pullfrog_cloud_remediation as fixture

repair = broker.repair
MAIN = "f" * 40
MINT = "/app/installations/555/access_tokens"
INSTALL = broker.PREFIX + "/installation"
INVENTORY = "/installation/repositories?per_page=2"
REVOKE = "/installation/token"
BRANCH = "chore/pullfrog-full-automation"


class Publisher(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.repo = self.root / "checkout"
        self.remote = self.root / "fixture.git"
        self.enterContext(patch.dict(os.environ, {
            "HOME": d.name, "TMPDIR": d.name, "PATH": os.environ["PATH"], "GIT_ALLOW_PROTOCOL": "file",
            "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        }, clear=True))
        self.enterContext(patch.object(broker.http.client, "HTTPSConnection", side_effect=AssertionError("network")))
        self.repo.mkdir()
        self.git("init", "-q", "-b", BRANCH)
        (self.repo / "scripts").mkdir()
        target = self.repo / "scripts/example.py"
        target.write_text("value = 1\n")
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "base")
        self.old = self.git("rev-parse", "HEAD").decode().strip()
        self.git("clone", "--bare", "-q", str(self.repo), str(self.remote))
        self.receipt = fixture.remediation_receipt(self.old)
        self.receipt["checks"]["ci"][0]["name"] = "dogfood / Provider-free PR automation contract"
        _, self.claim = repair.prepare_claim(self.receipt, fixture.empty_ledger(), run_id="123", run_attempt=1)
        target.write_text("value = 2\n")
        raw = self.git("diff", "--binary", "--full-index")
        self.git("restore", "--", "scripts/example.py")
        self.candidate, sealed = repair.prepare_candidate_from_patch(
            claim=self.claim, workspace=self.repo, action_outcome="success", raw_patch=raw,
            action_result_raw=fixture.action_result(self.claim), observed_identity=self.claim["identity"])
        self.git("restore", "--staged", "--worktree", "--", "scripts/example.py")
        self.plan = repair.apply_candidate(claim=self.claim, candidate=self.candidate, patch=sealed, workspace=self.repo)
        self.new = self.plan["result_head_sha"]
        self.pin = broker.Installation(444, 555, 42)
        self.approval = broker.Approval(broker.OWNER, self.pin, 7, MAIN, repair._digest(self.claim), repair._digest(self.candidate),
                                        repair._digest(self.plan), int(time.time()) + 180)
        self.grant = self.approval
        self.calls = []
        self.claimed = set()
        self.sent = 0
        self.before_post = lambda: None
        self.after_post = lambda: None
        self.fail_revoke = False
        owner = dict(id=broker.OWNER, login="fr-meyer", type="User")
        perms = dict(contents="write", metadata="read")
        repo = dict(id=42, full_name=broker.REPO, owner=owner, default_branch="main")
        self.run = dict(workflow_id=7, id=123, head_sha=MAIN, head_branch="main", run_attempt=1,
                        repository=repo, status="in_progress", event="check_run", path=repair.WORKFLOW_PATH)
        self.reads = {
            broker.PREFIX: repo, broker.PREFIX + "/git/ref/heads/main": {"object": {"sha": MAIN}},
            broker.PREFIX + "/actions/runs/123": self.run,
        }
        self.records = {
            "/app": dict(id=444, owner=owner, events=[], permissions=perms),
            INSTALL: dict(id=555, app_id=444, account=owner, suspended_at=None, events=[],
                          repository_selection="selected", permissions=perms),
            MINT: dict(token="synthetic-installation", repository_selection="selected", permissions=perms,
                       expires_at=datetime.fromtimestamp(time.time() + 3000, timezone.utc).isoformat()),
            INVENTORY: dict(total_count=1, repositories=[repo]),
        }
        self.enterContext(patch.object(broker, "_request", side_effect=self.request))
        self.enterContext(patch.object(broker, "_exchange", side_effect=self.exchange))

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, stderr=subprocess.PIPE)

    def head(self):
        return self.git("--git-dir", str(self.remote), "rev-parse", "refs/heads/" + BRANCH).decode().strip()

    def get(self, path):
        if path == broker.PREFIX + "/pulls/94":
            return fixture.pull_request(self.head())
        return self.reads[path]

    def reserve(self, attempt, binding):
        if attempt in self.claimed:
            return None
        self.claimed.add(attempt)
        return dict(attempt_id=attempt, approval_digest=binding, state="consumed")

    def request(self, method, path, auth, *, body=None, guard=None):
        if guard:
            guard()
        self.calls.append((method, path))
        self.assertEqual(auth, "synthetic-installation" if path in {INVENTORY, REVOKE} else "synthetic-app")
        if path == MINT:
            self.assertIn(self.claim["attempt_id"], self.claimed)
            self.assertEqual(body, dict(repository_ids=[42], permissions={"contents": "write"}))
        if path == REVOKE:
            if self.fail_revoke:
                raise TimeoutError
            return None
        return self.records[path]

    def exchange(self, token, *, body=None, before_send=None):
        self.assertEqual(token, "synthetic-installation")
        command = ["git", "receive-pack", "--stateless-rpc"]
        if body is None:
            return subprocess.check_output(command + ["--advertise-refs", str(self.remote)])
        self.before_post()
        before_send()
        self.sent += 1
        result = subprocess.check_output(command + [str(self.remote)], input=body, stderr=subprocess.PIPE)
        self.after_post()
        return result

    def publish(self):
        return broker.publish(workspace=self.repo, reader=self, claim=self.claim, candidate=self.candidate,
                              plan=self.plan, approval=self.approval, sign=lambda: "synthetic-app",
                              current_grant=lambda: self.grant, fresh_receipt=lambda: self.receipt,
                              reserve=self.reserve)

    def test_registration_is_read_only(self):
        result = broker.inspect_registration(self.pin, reader=self, sign=lambda: "synthetic-app")
        self.assertFalse(result["publication_authorized"])
        self.assertEqual(self.calls, [("GET", "/app"), ("GET", INSTALL)])

    def test_registration_stops_before_signing_with_wrong_repository(self):
        with self.assertRaises(broker.Hold):
            broker.inspect_registration(replace(self.pin, repository_id=101), reader=self, sign=lambda: self.fail())
        self.assertEqual(self.calls, [])

    def test_changed_review_blocks_even_at_transmission(self):
        def drift():
            self.receipt["cycle_decision"]["review"]["review_id"] = "888"
        self.before_post = drift
        with self.assertRaises(broker.Hold):
            self.publish()
        self.assertEqual(self.sent, 0)
        self.assertEqual(self.head(), self.old)
        self.assertEqual(self.calls[-1], ("DELETE", REVOKE))

    def assert_stopped_during_final_collection(self, mutate):
        collections = []

        def collect():
            collections.append(len(self.claimed))
            if len(collections) == 2:
                mutate()
            return self.receipt

        with self.assertRaises(broker.Hold):
            broker.publish(workspace=self.repo, reader=self, claim=self.claim, candidate=self.candidate,
                           plan=self.plan, approval=self.approval, sign=lambda: "synthetic-app",
                           current_grant=lambda: self.grant, fresh_receipt=collect, reserve=self.reserve)
        self.assertEqual(collections, [0, 1])
        self.assertEqual(self.sent, 0)
        self.assertEqual(self.head(), self.old)
        self.assertEqual(self.calls[-1], ("DELETE", REVOKE))

    def test_cancelled_run_during_final_collection_blocks_push(self):
        self.assert_stopped_during_final_collection(
            lambda: self.run.update(status="completed", conclusion="cancelled"))

    def test_changed_main_during_final_collection_blocks_push(self):
        ref = self.reads[broker.PREFIX + "/git/ref/heads/main"]["object"]
        self.assert_stopped_during_final_collection(lambda: ref.update(sha="7" * 40))

    def test_changed_delivery_during_final_collection_blocks_push(self):
        self.assert_stopped_during_final_collection(
            lambda: self.receipt["event"].update(delivery_id_digest="9" * 64))

    def test_wrong_delivery_or_unrelated_dispatch_stops_before_reservation(self):
        with patch.dict(self.receipt["event"], delivery_id_digest="9" * 64), self.assertRaises(broker.Hold):
            self.publish()
        for event in ("workflow_dispatch", "workflow_run"):
            with self.subTest(event=event), patch.dict(self.run, event=event), self.assertRaises(broker.Hold):
                self.publish()
        self.assertFalse(self.claimed)
        self.assertFalse(self.calls)
        self.assertEqual(self.sent, 0)

    def test_event_names_match_the_coordinator(self):
        payload = dict(id=100, head_sha=self.old, pull_requests=[{"number": 94}], name="pullfrog", status="completed", app={"slug": "pullfrog"})
        self.assertEqual(set(broker.EVENT_KINDS), {"check_run", "workflow_run", "workflow_dispatch"})
        for name, kind in broker.EVENT_KINDS.items():
            context = repair.coordinator.resolve_event_context(name, {name: payload}, "94", self.old, "123")
            self.assertEqual(kind, context["event_kind"])

    def test_dispatch_digest_must_belong_to_this_run(self):
        self.run["event"] = self.receipt["event"]["kind"] = "workflow_dispatch"
        with self.assertRaises(broker.Hold):
            self.publish()
        self.assertEqual(self.calls, [])
        context = repair.coordinator.resolve_event_context("workflow_dispatch", {}, "94", self.old, "123")
        self.receipt["event"]["delivery_id_digest"] = repair._digest(context["delivery_id"])
        _, self.claim = repair.prepare_claim(self.receipt, fixture.empty_ledger(), run_id="123", run_attempt=1)
        self.grant = self.approval = replace(self.approval, claim_digest=repair._digest(self.claim))
        self.assertEqual(self.publish()["status"], "pushed")

    def test_rewritten_commit_does_not_reach_app(self):
        self.git("commit", "--amend", "--quiet", "-m", "A different commit")
        with self.assertRaises(broker.Hold):
            self.publish()
        self.assertEqual(self.calls, [])

    def test_normal_fast_forward_and_revocation(self):
        result = self.publish()
        self.assertEqual(result["status"], "pushed")
        self.assertEqual(self.head(), self.new)
        self.assertFalse(result["mutation"]["merge"])
        self.assertNotIn("synthetic", str(result))
        self.assertEqual([p for m,p in self.calls if m != "GET"], [MINT, REVOKE])
        self.assertEqual(self.sent, 1)
        self.assertEqual(self.git("--git-dir", str(self.remote), "for-each-ref", "--format=%(refname)").decode().strip(),
                         "refs/heads/" + BRANCH)

    def test_no_mint_with_untrusted_run_or_stale_grant(self):
        for changes in (dict(path=".github/workflows/unrelated.yml"), dict(head_branch="dev"), dict(run_attempt=2),
                        dict(head_sha="a"*40), dict(status="completed"), dict(workflow_id=True)):
            with self.subTest(changes=changes), patch.dict(self.run, changes), self.assertRaises(broker.Hold):
                self.publish()
        self.grant = replace(self.grant, expires_at=1)
        with self.assertRaises(broker.Hold):
            self.publish()
        self.assertEqual(self.calls, [])

    def test_reject_mutated_candidate_or_independent_check(self):
        with patch.dict(self.candidate, dict(patch_bytes=900)), self.assertRaises(broker.Hold):
            self.publish()
        self.receipt["checks"]["speculoos"][0]["status"] = "failure"
        with self.assertRaises(broker.Hold):
            self.publish()
        self.assertFalse(self.claimed)

    def test_broader_app_or_installation_stops_before_mint(self):
        for path, change in (("/app", dict(permissions={"contents": "write", "checks": "write"})),
                             (INSTALL, dict(repository_selection="all")), (INSTALL, dict(suspended_at="now")),
                             (INSTALL, dict(app_id=True)), (INSTALL, dict(permissions={"pull_requests":"write"}))):
            with self.subTest(path=path), patch.dict(self.records[path], change), self.assertRaises(broker.Hold):
                self.publish()
        self.assertNotIn(("POST", MINT), self.calls)

    def test_overbroad_token_is_revoked_without_push(self):
        self.records[MINT]["permissions"] = {"contents": "write", "actions": "read"}
        with self.assertRaises(broker.Hold):
            self.publish()
        self.assertEqual(self.calls[-1], ("DELETE", REVOKE))
        self.assertEqual(self.sent, 0)

    def test_revoke_on_wrong_token_inventory(self):
        self.records[INVENTORY]["total_count"] = 2
        with self.assertRaises(broker.Hold):
            self.publish()
        self.assertEqual(self.calls[-1], ("DELETE", REVOKE))
        self.assertEqual(self.sent, 0)

    def test_revoked_approval_blocks_at_send_and_replay(self):
        self.before_post = lambda: setattr(self, "grant", None)
        with self.assertRaises(broker.Hold):
            self.publish()
        self.grant = self.approval
        with self.assertRaises(broker.Hold):
            self.publish()
        self.assertEqual(self.sent, 0)
        self.assertEqual(self.calls.count(("POST", MINT)), 1)
        self.assertEqual(self.calls.count(("DELETE", REVOKE)), 1)

    def test_lost_acknowledgement_retains_hold(self):
        def lose():
            raise TimeoutError
        self.after_post = lose
        with self.assertRaises(broker.Hold):
            self.publish()
        self.assertEqual(self.head(), self.new)
        self.assertEqual(self.sent, 1)
        self.assertEqual(self.calls[-1], ("DELETE", REVOKE))

    def test_revocation_failure_cannot_report_success(self):
        self.fail_revoke = True
        with self.assertRaisesRegex(broker.Hold, "revocation_unconfirmed"):
            self.publish()
        self.assertEqual(self.sent, 1)


if __name__ == "__main__":
    unittest.main()
