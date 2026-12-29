"""Exercise the bounded caption task against real, disposable Git objects."""

import argparse
import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/github/speculoos_pr_contract.py"
SPEC = importlib.util.spec_from_file_location("speculoos_pr_contract", SCRIPT)
CONTRACT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CONTRACT)

REPO = "fr-meyer/agent-toolkit"
SETUP = "registered-caption-pilot"
TASK = "caption-short-times-20261229"
BRANCH = f"fix/{TASK}"
REGISTRY = ".speculoos/registered-caption.json"
MANIFEST = ".speculoos/manifest.yaml"
POINTER = f"current_task: {SETUP}\ncurrent_task_metadata: .speculoos/tasks/{SETUP}.yaml\n"
PARSER = "skills/youtube-transcript-archive/scripts/archive_youtube_transcript.py"
TEST = "skills/youtube-transcript-archive/tests/test_archive_youtube_transcript.py"
METADATA = f"specs/{TASK}/task.yaml"
MESSAGE = f"specs/{TASK}/commit-message.txt"
BODY = f"specs/{TASK}/pr-body.md"
FILES = (PARSER, TEST, METADATA, MESSAGE, BODY)
HOLD = "delivery_policy:\n  mode: stop_after_review\n  reason: Owner must review independently\n"


class RegisteredCaptionTests(unittest.TestCase):
    def git(self, *args, data=None):
        return subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", "-c", "core.hooksPath=.no-hooks", *args],
            input=data, capture_output=True, text=True, check=True,
        ).stdout.strip()

    def write(self, path, content):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def commit(self, message="caption change"):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def packet(self, files=FILES):
        return (
            f"## Summary\n\nTask `{TASK}`. Feature PRs target `dev`. Release/promotion PRs target `main`.\n\n"
            "## Changed Files For Publish\n\n" + "".join(f"- `{path}`\n" for path in files)
        )

    def pilot(self, *, registration=None, manifest=POINTER, prior=False, preexisting=False, advance=False):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.git("init", "-q", "-b", "dev")
        source, live = "templates/starter-workflows/speculoos.yml", ".github/workflows/speculoos.yml"
        for path in (source, live):
            self.write(path, "name: Speculoos\npermissions:\n  contents: read\n")
        self.write("templates/repo-workflow-materialization-manifest.json",
                   json.dumps({"workflows": [{"source": source, "target": live}]}) + "\n")
        actors = ".speculoos/actors.json"
        self.write(actors, (ROOT / actors).read_text(encoding="utf-8"))
        self.write(MANIFEST, "current_task: previous-task\n")
        self.write(PARSER, "# original parser\n")
        (self.repo / PARSER).chmod(0o755)
        self.write(TEST, "# original tests\n")
        if prior:
            self.write(REGISTRY, "{}\n")
        if preexisting:
            self.write(MESSAGE, "previous packet\n")
        self.parent = self.commit("before registration")

        # GitHub's setup merge has the old dev tip as its first parent.
        self.git("switch", "-qc", f"feat/{SETUP}")
        self.write(MANIFEST, manifest)
        self.write(f".speculoos/tasks/{SETUP}.yaml",
                   f"id: {SETUP}\nbranch: feat/{SETUP}\nbase_branch: dev\nbase_sha: {self.parent}\n" + HOLD)
        approved = dict(task=TASK, branch=BRANCH, parent=self.parent)
        if isinstance(registration, str):
            self.write(REGISTRY, registration)
        else:
            self.write(REGISTRY, json.dumps(dict(approved, **(registration or {}))) + "\n")
        self.commit("register caption pilot")
        self.git("switch", "-q", "dev")
        self.git("merge", "--no-ff", "-qm", "setup merge", f"feat/{SETUP}")
        if advance:
            self.write("README.md", "subsequent dev change\n")
            self.commit("advance dev")
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/dev", self.base)
        self.git("switch", "-qc", BRANCH)
        self.task = f"id: {TASK}\nbranch: {BRANCH}\nbase_branch: dev\nbase_sha: {self.base}\n" + HOLD
        self.write(METADATA, self.task)
        self.write(BODY, self.packet())
        self.write(MESSAGE, f"Support short caption timestamps for {TASK}\n")
        self.write(PARSER, "# changed parser\n")
        self.write(TEST, "# changed tests\n")
        self.head = self.commit()

    def report(self, **overrides):
        args = dict(repo=str(self.repo), repo_slug=REPO, task=SETUP, expected_head_repo=REPO,
                    expected_head_ref=BRANCH, expected_head_sha=self.head,
                    expected_base_ref="dev", expected_base_sha=self.base, output=None)
        return CONTRACT.validate(argparse.Namespace(**{**args, **overrides}))

    def blocked(self, **overrides):
        result = self.report(**overrides)
        self.assertEqual(result["status"], "blocked", result)
        self.assertTrue(result["blockers"])
        self.assertIs(result["delivery_policy"]["stop_after_review"], True)
        self.assertIs(result["merge_allowed"], False)
        self.assertIs(result["auto_merge_allowed"], False)

    def test_registered_feature_has_its_own_task_and_mandatory_hold(self):
        self.pilot()
        result = self.report()
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["task"], TASK)
        self.assertEqual(result["blockers"], [])
        self.assertEqual(result["delivery_policy"], {"mode": "stop_after_review", "stop_after_review": True})
        self.assertIs(result["merge_allowed"], False)
        self.assertIs(result["auto_merge_allowed"], False)
        self.assertNotIn("Owner must review", json.dumps(result))
        passed = {row["name"] for row in result["checks"] if row["status"] == "passed"}
        self.assertTrue({"actor_policy", "workflow_materialization", "private_data_scan",
                         "diff_check", "changed_files_match", "release_policy_wording"} <= passed)

    def test_repository_task_and_git_identity(self):
        self.pilot()
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        other = "other/agent-toolkit"
        for changes in (dict(expected_head_repo=other), dict(expected_head_repo=""),
                        dict(repo_slug=other, expected_head_repo=other), dict(task=TASK),
                        dict(expected_head_ref=BRANCH + "-other"), dict(expected_base_ref="main"),
                        dict(expected_head_sha=self.base), dict(expected_base_sha=self.parent)):
            with self.subTest(changes=changes):
                self.blocked(**changes)

    def test_setup_manifest_requires_both_exact_fields(self):
        for manifest in (POINTER.replace(f"current_task: {SETUP}", "current_task: other"),
                         POINTER.splitlines()[0] + "\n", POINTER.replace(SETUP + ".yaml", "other.yaml")):
            with self.subTest(manifest=manifest):
                self.pilot(manifest=manifest)
                self.blocked()

    def test_registration_binds_branch_task_and_first_parent(self):
        for value in (dict(task="other"), dict(branch=BRANCH + "-other"), dict(parent="f" * 40),
                      dict(unexpected=True), "{", "[]"):
            with self.subTest(value=value):
                self.pilot(registration=value)
                self.blocked()

    def test_registration_must_be_new_and_expires_when_dev_advances(self):
        for options in (dict(prior=True), dict(advance=True)):
            with self.subTest(options=options):
                self.pilot(**options)
                self.blocked()

    def test_head_with_same_tree_but_without_the_registered_base_is_blocked(self):
        self.pilot()
        self.head = self.git("commit-tree", "HEAD^{tree}", "-p", self.parent, "-m", "divergent history")
        self.git("switch", "-q", "--detach", self.head)
        self.blocked()

    def test_feature_metadata_binds_base_identity_and_explicit_review_hold(self):
        self.pilot()
        for old, new in ((f"id: {TASK}", "id: other"), (BRANCH, "fix/another"),
                         ("base_branch: dev", "base_branch: main"), (self.base, self.parent),
                         (f"base_sha: {self.base}\n", ""), (HOLD, "delivery_policy:\n  mode: inherit_branch_policy\n"),
                         (HOLD, "delivery_policy:\n  mode: stop_after_review\n"), (HOLD, HOLD + HOLD)):
            with self.subTest(old=old, new=new):
                self.write(METADATA, self.task.replace(old, new))
                self.head = self.commit()
                self.blocked()

    def test_packet_cannot_expand_or_shrink_the_registered_scope(self):
        self.pilot()
        self.write(BODY, self.packet(FILES[1:]))
        self.head = self.commit()
        self.blocked()
        self.write(PARSER, "# original parser\n")
        self.head = self.commit()
        self.blocked()
        self.write(PARSER, "# changed parser\n")
        self.write(REGISTRY, "{}\n")
        self.write(BODY, self.packet((*FILES, REGISTRY)))
        self.head = self.commit()
        self.blocked()

    def test_preexisting_packet_file_is_not_an_addition(self):
        self.pilot(preexisting=True)
        self.blocked()

    def test_source_deletion_is_not_a_modification(self):
        self.pilot()
        (self.repo / TEST).unlink()
        self.head = self.commit()
        self.blocked()

    def test_file_modes_and_symlinks_are_checked_in_git(self):
        self.pilot()
        original = self.head
        for mode, path in (("100644", PARSER), ("100755", TEST), ("100755", MESSAGE), ("120000", TEST)):
            with self.subTest(mode=mode, path=path):
                self.git("read-tree", original)
                oid = (self.git("hash-object", "-w", "--stdin", data="relative-target") if mode == "120000"
                       else self.git("rev-parse", f"{original}:{path}"))
                self.git("update-index", "--cacheinfo", f"{mode},{oid},{path}")
                self.git("commit", "-qm", "change tracked mode")
                self.head = self.git("rev-parse", "HEAD")
                self.blocked()

    def test_packet_wording_and_private_data_checks_still_apply(self):
        self.pilot()
        self.write(BODY, self.packet().replace("target `main`", "target stable"))
        self.head = self.commit()
        self.blocked()
        self.write(BODY, self.packet())
        self.write(TEST, "# sample ghp_" + "A" * 30 + "\n")
        self.head = self.commit()
        self.blocked()


if __name__ == "__main__":
    unittest.main()
