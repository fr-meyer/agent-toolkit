"""Exercise the real updater in disposable Git repositories with file-only transport."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
UPDATER = TESTS.parent / "cross_repo_workflow_updater.py"
FIXTURE = TESTS / "fixtures/cross_repo_workflow_updater/consumer.json"
MANIFEST = "templates/cross-repo-workflow-distribution-manifest.json"
STARTER = "templates/starter-workflows/example.yml"
TARGET = ".github/workflows/managed.yml"


class ConsumerUpdaterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.shared = self.root / "toolkit"
        self.origin = self.root / "origin"
        self.consumer = self.root / "consumer"
        self.summary = self.root / "summary.json"
        self.fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.manifest = self.fixture["manifest"]

        # Never inherit the caller's Git settings, identity, tokens, or credential helpers.
        fake_gh = self.root / "gh"
        fake_gh.write_text('#!/bin/sh\n: > "$HOME/provider-attempted"\nexit 1\n', encoding="utf-8")
        fake_gh.chmod(0o700)
        self.env = {
            "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
            "HOME": str(self.root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z",
            "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z",
        }
        self.git(self.root, "init", "--initial-branch=dev", "toolkit")
        self.write(self.shared / MANIFEST, json.dumps(self.manifest))
        self.write(self.shared / STARTER, self.fixture["previous"])
        self.previous = self.commit(self.shared, "Initial template")
        self.write(self.shared / STARTER, self.fixture["current"])
        self.source = self.commit(self.shared, "Change template pin")

    def git(self, repo, *args):
        result = subprocess.run(
            ["git", *args], cwd=repo, env=self.env, capture_output=True, text=True, timeout=15
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))

    def commit(self, repo, message):
        self.git(repo, "add", "--all")
        self.git(repo, "commit", "-m", message)
        return self.git(repo, "rev-parse", "HEAD")

    def seed_consumer(self, content):
        self.git(self.root, "init", "--initial-branch=dev", "origin")
        self.write(self.origin / "README.md", "Unmanaged file\n")
        if content is not None:
            self.write(self.origin / TARGET, content)
        return self.commit(self.origin, "Consumer baseline")

    def clone_consumer(self, content):
        base = self.seed_consumer(content)
        self.git(self.root, "clone", "--depth=1", "--branch=dev", self.origin.as_uri(), "consumer")
        return base

    def invoke(self, *flags, execute=False):
        # A failed invocation must never reuse the preceding invocation's receipt.
        self.summary.unlink(missing_ok=True)
        result = subprocess.run(
            [
                sys.executable, "-I", str(UPDATER),
                "--repo-root", str(self.shared), "--manifest-path", MANIFEST,
                "--source-commit", self.source, "--previous-source-commit", self.previous,
                "--consumer-local-root", str(self.root), "--out-summary", str(self.summary),
                "--execute" if execute else "--dry-run", *flags,
            ],
            cwd=self.shared, env=self.env, capture_output=True, text=True, timeout=30,
        )
        self.assertFalse((self.root / "provider-attempted").exists(), "Unexpected gh invocation")
        return result

    def run_updater(self, *flags, execute=False):
        result = self.invoke(*flags, execute=execute)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(self.summary.read_text(encoding="utf-8"))
        self.assertEqual(report["sourceCommitSha"], self.source)
        self.assertEqual(report["previousSourceCommitSha"], self.previous)
        self.assertEqual(report["changedStarterTemplates"], [STARTER])
        self.assertIs(report["dryRun"], not execute)
        self.assertIs(report["execute"], execute)
        self.assertIs(report["createPr"], False)
        for consumer in report["consumers"]:
            for field in ("pullRequestUrl", "pullRequestProvider", "manualReviewCommentUrl"):
                self.assertIsNone(consumer[field])
            if not execute:
                self.assertIsNone(consumer["commitSha"])
        return report["consumers"]

    def test_historical_template_preview_local_update_and_repeat(self):
        base = self.clone_consumer(self.fixture["previous"])
        preview, = self.run_updater()
        expected = self.fixture["expectedPreview"]
        binding, = preview["bindings"]
        expected_binding, = expected["bindings"]
        for key in ("repo", "status", "resolvedBaseBranch"):
            self.assertEqual(preview[key], expected[key])
        self.assertEqual({key: binding[key] for key in expected_binding}, expected_binding)
        self.assertEqual(binding["matchedTemplateCommit"], self.previous)
        self.assertEqual(self.git(self.consumer, "rev-parse", "HEAD"), base)
        self.assertEqual(self.git(self.consumer, "status", "--porcelain"), "")

        applied, = self.run_updater(execute=True)
        self.assertEqual(applied["status"], "committed_no_pr", applied["message"])
        self.assertEqual(applied["commitSha"], self.git(self.consumer, "rev-parse", "HEAD"))
        self.assertEqual(
            self.git(self.consumer, "branch", "--show-current"),
            f"chore/sync-shared-workflows-{self.source[:7]}",
        )
        self.assertEqual(self.git(self.consumer, "diff", "--name-only", base, "HEAD"), TARGET)
        self.assertEqual((self.consumer / TARGET).read_bytes(), self.fixture["current"].encode())
        self.assertEqual(self.git(self.origin, "show-ref", "--heads"), f"{base} refs/heads/dev")

        same, = self.run_updater()
        self.assertEqual(same["status"], "no_change")
        self.assertEqual(same["bindings"][0]["status"], "no_change")

    def test_local_customization_requires_review(self):
        self.clone_consumer(self.fixture["previous"] + "# Local customization\n")
        blocked, = self.run_updater()
        self.assertEqual(blocked["status"], "manual_review_required")
        self.assertEqual(blocked["bindings"][0]["status"], "diverged")
        review, = self.run_updater("--manual-review-on-divergence")
        self.assertEqual(review["status"], "would_open_manual_review_pr")
        self.assertEqual(self.git(self.consumer, "status", "--porcelain"), "")

    def review_only_arguments(self):
        self.manifest["consumers"][0]["managedBindings"][0]["divergencePolicy"] = "review-only"
        self.write(self.shared / MANIFEST, json.dumps(self.manifest))
        self.source = self.commit(self.shared, "Review customized workflow only")
        return ("--consumer-filter", "fixture/consumer", "--starter-template-filter", STARTER,
                "--manual-review-on-divergence")

    def test_review_only_needs_both_manual_filters_before_clone(self):
        args = self.review_only_arguments()
        for scope in ((), args[:2], args[2:4]):
            self.assertEqual(self.run_updater(*scope, "--clone-consumers", "--manual-review-on-divergence"), [])
            self.assertFalse(self.consumer.exists())

    def test_review_only_commits_one_report_without_touching_workflows(self):
        self.write(self.shared / STARTER, "steps:\n  - uses: pullfrog/pullfrog@" + "a" * 40
                   + " # version\n    with:\n      push: disabled\n      shell: restricted\n")
        args = self.review_only_arguments() + (
            "--manual-review-delivery", "pr-comment", "--include-normalization-patch",
            "--manual-review-artifact-dir", ".github/workflows",
        )
        custom = "steps:\n  - uses: pullfrog/pullfrog@v0\n"
        base = self.clone_consumer(custom)
        preview, = self.run_updater(*args)
        self.assertEqual(preview["status"], "would_open_manual_review_pr")
        result, = self.run_updater(*args, execute=True)
        self.assertEqual(result["status"], "committed_manual_review_no_pr", result["message"])
        self.assertEqual(result["manualReviewDelivery"], "commit-artifacts")
        self.assertIsNone(result["normalizationPatchPath"])
        report = result["reviewReportPath"]
        self.assertTrue(report.startswith("docs/shared-workflow-reviews/"))
        self.assertEqual(self.git(self.consumer, "diff", "--name-only", base, "HEAD"), report)
        self.assertEqual((self.consumer / TARGET).read_bytes(), custom.encode())
        text = (self.consumer / report).read_text(encoding="utf-8")
        for expected in ("push: disabled", "shell: restricted", "a" * 40):
            self.assertIn(expected, text)
        for legacy in ("ELEVATED_GITHUB_TOKEN", "auto_push", "shared_repository_ref"):
            self.assertNotIn(legacy, text)

    def test_review_only_rechecks_and_skips_replaced_or_deleted_workflows(self):
        args = self.review_only_arguments()
        self.clone_consumer("# Custom workflow\n")
        preview, = self.run_updater(*args)
        self.assertEqual(preview["status"], "would_open_manual_review_pr")
        for new_content in (self.fixture["previous"], self.fixture["current"], None):
            if new_content is None:
                (self.origin / TARGET).unlink()
            else:
                self.write(self.origin / TARGET, new_content)
            head = self.commit(self.origin, "Consumer changed workflow")
            result, = self.run_updater(*args, execute=True)
            self.assertEqual(result["status"], "review_only_skipped")
            self.assertIsNone(result["commitSha"])
            self.assertEqual(self.git(self.consumer, "rev-parse", "HEAD"), head)
            self.assertEqual(self.git(self.consumer, "status", "--porcelain"), "")

    def test_review_only_rejects_mixed_management(self):
        args = self.review_only_arguments()
        self.manifest["consumers"][0]["managedBindings"].append({
            "starterTemplate": STARTER, "targetPath": ".github/workflows/other.yml", "divergencePolicy": "exact",
        })
        self.write(self.shared / MANIFEST, json.dumps(self.manifest))
        result = self.invoke(*args, "--clone-consumers")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot mix", result.stderr)
        self.assertFalse(self.consumer.exists())

    def map_local_review_origin(self):
        url = "https://github.com/fixture/consumer.git"
        self.git(self.consumer, "remote", "set-url", "origin", url)
        self.env.update({
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{self.origin.as_uri()}.insteadOf",
            "GIT_CONFIG_VALUE_0": url,
        })

    def test_review_only_refuses_to_replace_existing_remote_branch(self):
        args = self.review_only_arguments()
        base = self.clone_consumer("# Custom workflow\n")
        self.map_local_review_origin()
        branch = f"chore/sync-shared-workflows-{self.source[:7]}"
        self.git(self.origin, "branch", branch, base)
        # Only local file transport is possible. The push must fail before any provider lookup.
        result = self.invoke(*args, "--create-pr", execute=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt, = json.loads(self.summary.read_bytes())["consumers"]
        self.assertEqual(receipt["status"], "pr_creation_failed")
        self.assertIn("git push", receipt["message"])
        self.assertEqual(self.git(self.origin, "rev-parse", branch), base)

    def test_review_only_targets_registered_repo_with_report_as_pr_body(self):
        args = self.review_only_arguments()
        base = self.clone_consumer("# Custom workflow\n")
        self.map_local_review_origin()
        (self.root / "gh").write_text(
            '#!/bin/sh\nset -eu\n'
            '[ "$1 $2 $3 $4" = "pr create --base dev" ]\n'
            '[ "${11} ${12}" = "--repo fixture/consumer" ]\n'
            'cat "${10}" > "$HOME/pr-body"\n'
            'echo "https://github.com/fixture/consumer/pull/1"\n',
            encoding="utf-8",
        )
        result = self.invoke(*args, "--create-pr", execute=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt, = json.loads(self.summary.read_bytes())["consumers"]
        self.assertEqual(receipt["status"], "manual_review_pr_opened", receipt["message"])
        self.assertEqual(self.git(self.origin, "rev-parse", "dev"), base)
        report = receipt["reviewReportPath"]
        self.assertEqual(self.git(self.origin, "diff", "--name-only", base, receipt["updaterBranch"]), report)
        body = (self.root / "pr-body").read_text(encoding="utf-8")
        self.assertIn((self.consumer / report).read_text(encoding="utf-8"), body)
        self.assertIn("triggers remain unchanged", body)
        self.assertNotIn("ELEVATED_GITHUB_TOKEN", body)

    def test_local_execution_cannot_request_a_provider_comment(self):
        base = self.clone_consumer(self.fixture["previous"] + "# Customized\n")
        blocked, = self.run_updater(
            "--manual-review-on-divergence", "--manual-review-delivery", "pr-comment", execute=True
        )
        self.assertEqual(blocked["status"], "manual_review_required_no_pr")
        self.assertIsNone(blocked["commitSha"])
        self.assertEqual(self.git(self.consumer, "rev-parse", "HEAD"), base)
        self.assertEqual(self.git(self.consumer, "status", "--porcelain"), "")

    def test_requested_revision_supplies_content_even_when_checkout_has_advanced(self):
        self.clone_consumer(None)
        self.write(self.shared / STARTER, self.fixture["current"].replace("2" * 40, "3" * 40))
        self.commit(self.shared, "Newer template than requested")
        applied, = self.run_updater(execute=True)
        self.assertEqual(applied["status"], "committed_no_pr", applied["message"])
        self.assertEqual(applied["bindings"][0]["candidatePinnedRefs"], ["2" * 40])
        self.assertEqual((self.consumer / TARGET).read_bytes(), self.fixture["current"].encode())

    def test_consumer_changes_on_dev_before_fetch_are_reclassified(self):
        self.clone_consumer(None)
        customized = self.fixture["previous"] + "# Added on dev after clone\n"
        self.write(self.origin / TARGET, customized)
        updated = self.commit(self.origin, "Add customized workflow")
        blocked, = self.run_updater(execute=True)
        self.assertEqual(blocked["status"], "manual_review_required")
        self.assertEqual(blocked["bindings"][0]["status"], "diverged")
        self.assertIsNone(blocked["commitSha"])
        self.assertEqual(self.git(self.consumer, "rev-parse", "HEAD"), updated)
        self.assertEqual((self.consumer / TARGET).read_bytes(), customized.encode())
        self.assertEqual(self.git(self.consumer, "status", "--porcelain"), "")

    def test_missing_final_newline_is_not_exact_history(self):
        self.clone_consumer(self.fixture["previous"].rstrip("\n"))
        blocked, = self.run_updater()
        self.assertEqual(blocked["bindings"][0]["status"], "diverged")

    def test_crlf_is_not_an_exact_match_for_lf(self):
        self.clone_consumer(self.fixture["current"].replace("\n", "\r\n"))
        blocked, = self.run_updater()
        self.assertEqual(blocked["bindings"][0]["status"], "diverged")

    def test_newer_revision_is_not_history_of_requested_source(self):
        future = self.fixture["current"].replace("2" * 40, "3" * 40)
        self.write(self.shared / STARTER, future)
        self.commit(self.shared, "Future revision")
        self.clone_consumer(future)
        blocked, = self.run_updater()
        self.assertEqual(blocked["bindings"][0]["status"], "diverged")
        self.assertIsNone(blocked["bindings"][0]["matchedTemplateCommit"])

    def test_clone_only_selected_consumers_into_fresh_directories(self):
        self.seed_consumer(self.fixture["previous"])
        # Git rewrites this exact fixture URL. GIT_ALLOW_PROTOCOL forbids network transport.
        self.env.update({
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{self.origin.as_uri()}.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://github.com/fixture/consumer.git",
        })
        self.assertEqual(self.run_updater("--clone-consumers", "--consumer-filter", "fixture/other"), [])
        self.assertFalse(self.consumer.exists())
        preview, = self.run_updater("--clone-consumers")
        self.assertEqual(preview["status"], "would_open_pr", preview["message"])
        marker = self.consumer / "local.txt"
        self.write(marker, "Retain me")
        blocked, = self.run_updater("--clone-consumers")
        self.assertEqual(blocked["status"], "checkout_failed")
        self.assertEqual(marker.read_bytes(), b"Retain me")

    def test_missing_target_can_be_created(self):
        self.clone_consumer(None)
        preview, = self.run_updater()
        self.assertEqual(preview["status"], "would_open_pr")
        self.assertEqual(preview["bindings"][0]["status"], "candidate_create")
        self.assertFalse((self.consumer / TARGET).exists())

    def test_missing_clone_is_distinct_from_empty_inventory(self):
        unavailable, = self.run_updater()
        self.assertEqual(unavailable["status"], "preview_incomplete")
        self.assertEqual(unavailable["bindings"][0]["status"], "consumer_repo_unavailable")
        self.assertEqual(self.run_updater("--consumer-filter", "fixture/other"), [])
        self.manifest["consumers"].clear()
        self.write(self.shared / MANIFEST, json.dumps(self.manifest))
        self.source = self.commit(self.shared, "Retire consumer")
        self.assertEqual(self.run_updater(), [])

    def test_non_dev_base_is_rejected(self):
        self.manifest["consumers"][0]["baseBranch"] = "main"
        self.write(self.shared / MANIFEST, json.dumps(self.manifest))
        self.source = self.commit(self.shared, "Wrong base")
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("baseBranch", result.stderr)
        self.assertFalse(self.summary.exists())

    def test_deleted_starter_is_not_a_successful_noop(self):
        self.clone_consumer(self.fixture["previous"])
        (self.shared / STARTER).unlink()
        self.source = self.commit(self.shared, "Remove template")
        failed, = self.run_updater()
        self.assertEqual(failed["bindings"][0]["status"], "render_failed")
        self.assertEqual(failed["status"], "render_failed")


if __name__ == "__main__":
    unittest.main()
