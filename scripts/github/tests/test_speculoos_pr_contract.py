import argparse
import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "speculoos_pr_contract.py"
SPEC = importlib.util.spec_from_file_location("speculoos_pr_contract", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)

TASK = "example-task"
HEAD_REF = "feat/example"
BASE_REF = "dev"


class SpeculoosPrContractUnitTests(unittest.TestCase):
    def test_top_level_scalar_is_strictly_top_level(self):
        text = "id: example-task\nnested:\n  id: wrong\n"
        self.assertEqual(MODULE._top_level_scalar(text, "id"), TASK)

    def test_reads_only_the_delivery_block(self):
        text = 'delivery_policy:\n  mode: "inherit_branch_policy"\nnotes:\n  mode: other\n'
        self.assertEqual(MODULE._task_delivery_mode(text), "inherit_branch_policy")

    def test_explicit_no_merge_policy_requires_reason(self):
        policy = "delivery_policy:\n  mode: stop_after_review\n"
        self.assertEqual(MODULE._task_delivery_mode(policy + "  reason: Owner requested no merge\n"), "stop_after_review")
        for reason in ("", "null", "true", "false", "~", "' '", "# not a reason", "[]", "|"):
            with self.subTest(reason=reason):
                self.assertIsNone(MODULE._task_delivery_mode(policy + "  reason: " + reason + "\nnotes:\n  reason: unrelated\n"))
        self.assertIsNone(MODULE._task_delivery_mode(policy + "notes:\n  reason: wrong section\n"))
        self.assertIsNone(MODULE._task_delivery_mode("delivery_policy:\n  mode: skip_all_gates\n"))

    def test_changed_file_packet_parser(self):
        packet = "## Changed Files For Publish\n\n- `b.py`\n- `a.py`\n\n## Validation\n"
        self.assertEqual(MODULE._packet_changed_files(packet), ["a.py", "b.py"])

    def test_secret_patterns_detect_literal_tokens_but_not_secret_names(self):
        self.assertTrue(MODULE.SECRET_PATTERNS["github_token"].search("ghp_" + "A" * 30))
        self.assertFalse(any(pattern.search("PULLFROG_REMEDIATION_PUBLISH_TOKEN") for pattern in MODULE.SECRET_PATTERNS.values()))


class SpeculoosPrContractIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "-qm", "base")
        self.base_sha = self.git("rev-parse", "HEAD").strip()
        self.git("branch", "-M", BASE_REF)
        self.git("update-ref", f"refs/remotes/origin/{BASE_REF}", self.base_sha)
        self.git("switch", "-qc", HEAD_REF)
        self._write_fixture()
        self.git("add", ".")
        self.git("commit", "-qm", "feature")
        self.head_sha = self.git("rev-parse", "HEAD").strip()

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True)

    def write(self, relative, content):
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def _write_fixture(self):
        changed = [
            ".github/workflows/speculoos.yml",
            ".speculoos/actors.json",
            ".speculoos/manifest.yaml",
            f".speculoos/tasks/{TASK}.yaml",
            "README.md",
            f"specs/{TASK}/commit-message.txt",
            f"specs/{TASK}/pr-body.md",
            "templates/repo-workflow-materialization-manifest.json",
            "templates/starter-workflows/speculoos.yml",
        ]
        workflow = "name: Speculoos\npermissions:\n  contents: read\n"
        self.write(".github/workflows/speculoos.yml", workflow)
        self.write("templates/starter-workflows/speculoos.yml", workflow)
        self.write(
            "templates/repo-workflow-materialization-manifest.json",
            json.dumps({"workflows": [{"source": "templates/starter-workflows/speculoos.yml", "target": ".github/workflows/speculoos.yml"}]}) + "\n",
        )
        self.write(".speculoos/manifest.yaml", f"current_task: {TASK}\n")
        self.write(
            f".speculoos/tasks/{TASK}.yaml",
            f"id: {TASK}\nbranch: {HEAD_REF}\nbase_branch: {BASE_REF}\ndelivery_policy:\n  mode: inherit_branch_policy\n",
        )
        self.write(
            ".speculoos/actors.json",
            json.dumps(
                {
                    "branch_policies": [
                        {
                            "name": "feature_to_non_stable",
                            "auto_merge": {
                                "enabled": True,
                                "forbidden_base_refs": ["main", "master"],
                                "required_evidence": sorted(MODULE.REQUIRED_EVIDENCE),
                            },
                        }
                    ],
                    "profiles": {
                        "github_actions_non_stable_auto_merge": {
                            "same_repository_required": True,
                            "force_push_allowed": False,
                        }
                    },
                }
            ) + "\n",
        )
        packet = (
            "## Summary\n\n"
            f"Task `{TASK}`. Feature PRs target `dev`. Release/promotion PRs target `main`.\n\n"
            "## Changed Files For Publish\n\n"
            + "\n".join(f"- `{path}`" for path in sorted(changed))
            + "\n\n## Documentation Impact\n\nUpdated `README.md`.\n"
        )
        self.write(f"specs/{TASK}/pr-body.md", packet)
        self.write(f"specs/{TASK}/commit-message.txt", f"fix: validate {TASK}\n\nFeature PRs target `dev`. Release/promotion PRs target `main`.\n")
        self.write("README.md", "feature\n")

    def args(self):
        return argparse.Namespace(
            repo=str(self.repo),
            repo_slug="fr-meyer/example",
            task=TASK,
            expected_head_ref=HEAD_REF,
            expected_head_sha=self.head_sha,
            expected_base_ref=BASE_REF,
            expected_base_sha=self.base_sha,
            output=None,
        )

    def test_valid_contract_passes(self):
        report = MODULE.validate(self.args())
        self.assertEqual(report["status"], "ok", report)
        self.assertEqual(report["blockers"], [])
        self.assertEqual(report["delivery_policy"], {"mode": "inherit_branch_policy", "stop_after_review": False})
        self.assertIs(report["merge_allowed"], False)
        self.assertIs(report["auto_merge_allowed"], False)

    def test_explicit_stop_after_review_preserves_all_other_gates(self):
        task_path = self.repo / f".speculoos/tasks/{TASK}.yaml"
        task_path.write_text(task_path.read_text().replace("mode: inherit_branch_policy", "mode: stop_after_review\n  reason: Owner requires human-controlled no-merge delivery"))
        self.git("add", "."); self.git("commit", "-qm", "explicit no-merge policy")
        self.head_sha = self.git("rev-parse", "HEAD").strip()
        report = MODULE.validate(self.args())
        self.assertEqual(report["status"], "ok", report)
        self.assertEqual(report["delivery_policy"], {"mode": "stop_after_review", "stop_after_review": True})
        self.assertIs(report["merge_allowed"], False)
        self.assertIs(report["auto_merge_allowed"], False)
        self.assertNotIn("Owner requires", json.dumps(report))
        self.assertIn("actor_policy", [check["name"] for check in report["checks"]])
        args = self.args()
        args.expected_head_sha = "f" * 40
        blocked = MODULE.validate(args)
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["delivery_policy"], report["delivery_policy"])

    def test_absent_and_ambiguous_policies_never_default_to_inheritance(self):
        path = self.repo / f".speculoos/tasks/{TASK}.yaml"
        prefix = path.read_text().split("delivery_policy:")[0]
        inherit = "delivery_policy:\n  mode: inherit_branch_policy\n"
        hold = "delivery_policy:\n  mode: stop_after_review\n  reason: Held\n"
        for policy in ("", hold + inherit, inherit + hold,
                       inherit + "  mode: stop_after_review\n  reason: Held\n",
                       hold + "  reason: Duplicate\n", inherit + "'delivery_policy': {}\n",
                       "delivery_policy:\n  mode: stop_after_review\nnotes:\n  reason: unrelated\n"):
            with self.subTest(policy=policy):
                path.write_text(prefix + policy)
                self.git("add", ".")
                self.git("commit", "-qm", "change delivery policy")
                self.head_sha = self.git("rev-parse", "HEAD").strip()
                report = MODULE.validate(self.args())
                self.assertEqual(report["status"], "blocked")
                self.assertEqual(report["delivery_policy"], {"mode": None, "stop_after_review": True})
                self.assertTrue(any(item.startswith("delivery_policy:") for item in report["blockers"]))
                self.assertIs(report["merge_allowed"], False)
                self.assertIs(report["auto_merge_allowed"], False)

    def test_declared_task_bindings_must_match_the_reviewed_checkout(self):
        task_path = f".speculoos/tasks/{TASK}.yaml"
        task = (self.repo / task_path).read_text()
        manifest = f"current_task: {TASK}\ncurrent_task_metadata: {task_path}\n"
        for name, pointer, revision, valid in (
            ("matching", manifest, f'base_sha: "{self.base_sha}"\n', True),
            ("stale task path", manifest.replace(task_path, ".speculoos/tasks/other.yaml"), "", False),
            ("stale base", manifest, "base_sha: " + "f" * 40 + "\n", False),
            ("empty base", manifest, "base_sha:\n", False),
            ("ambiguous task", manifest + "current_task: other\n", "", False),
            ("ambiguous path", manifest + "'current_task_metadata': other\n", "", False),
            ("ambiguous base", manifest, f"base_sha: {self.base_sha}\nbase_sha: invalid\n", False),
        ):
            with self.subTest(name=name):
                self.write(".speculoos/manifest.yaml", pointer)
                self.write(task_path, task + revision)
                self.git("add", ".speculoos")
                self.git("commit", "-qm", name)
                self.head_sha = self.git("rev-parse", "HEAD").strip()
                report = MODULE.validate(self.args())
                self.assertEqual(report["status"], "ok" if valid else "blocked")
                self.assertIs(report["delivery_policy"]["stop_after_review"], not valid)
                self.assertIs(report["merge_allowed"], False)
                self.assertIs(report["auto_merge_allowed"], False)

    def test_head_mismatch_fails_closed(self):
        args = self.args()
        args.expected_head_sha = "f" * 40
        report = MODULE.validate(args)
        self.assertEqual(report["status"], "blocked")
        self.assertTrue(any(item.startswith("exact_git_identity:") for item in report["blockers"]))
        self.assertIs(report["delivery_policy"]["stop_after_review"], True)
        self.assertIs(report["auto_merge_allowed"], False)

    def test_packet_drift_fails_closed(self):
        packet = self.repo / f"specs/{TASK}/pr-body.md"
        packet.write_text(packet.read_text(encoding="utf-8").replace("- `README.md`\n", ""), encoding="utf-8")
        self.git("add", str(packet.relative_to(self.repo)))
        self.git("commit", "-qm", "drift")
        self.head_sha = self.git("rev-parse", "HEAD").strip()
        report = MODULE.validate(self.args())
        self.assertIn("changed_files_match: packet=8 actual=9", report["blockers"])

    def test_deleted_path_must_remain_in_inventory_and_documentation_impact(self):
        packet = self.repo / f"specs/{TASK}/pr-body.md"
        packet.write_text(
            packet.read_text(encoding="utf-8")
            .replace("- `README.md`\n", "")
            .replace("Updated `README.md`.", "No documentation changes."),
            encoding="utf-8",
        )
        (self.repo / "README.md").unlink()
        self.git("add", "-A")
        self.git("commit", "-qm", "delete documentation")
        self.head_sha = self.git("rev-parse", "HEAD").strip()
        report = MODULE.validate(self.args())
        self.assertIn("changed_files_match: packet=8 actual=9", report["blockers"])
        self.assertIn("documentation_impact: changed_docs=1", report["blockers"])


if __name__ == "__main__":
    unittest.main()
