import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
TEMPLATE = REPO_ROOT / "templates/starter-workflows/pullfrog-review-fallback.yml"
LIVE = REPO_ROOT / ".github/workflows/pullfrog-review-fallback.yml"
PRIMARY_TEMPLATE = REPO_ROOT / "templates/starter-workflows/pullfrog.yml"
PRIMARY_LIVE = REPO_ROOT / ".github/workflows/pullfrog.yml"
MANIFEST = REPO_ROOT / "templates/repo-workflow-materialization-manifest.json"
EXPECTED_HEADER = (
    "# Managed by templates/repo-workflow-materialization-manifest.json.\n"
    "# Edit templates/starter-workflows/pullfrog-review-fallback.yml, then rematerialize the live workflow.\n"
)


def top_level_section(text: str, name: str) -> str:
    lines = text.splitlines()
    start = lines.index(f"{name}:") + 1
    end = len(lines)
    for index in range(start, len(lines)):
        line = lines[index]
        if line and not line.startswith((" ", "#")):
            end = index
            break
    return "\n".join(lines[start:end])


class PullfrogReviewFallbackWorkflowPolicyTests(unittest.TestCase):
    def setUp(self):
        self.template = TEMPLATE.read_text(encoding="utf-8")
        self.live = LIVE.read_text(encoding="utf-8")
        self.primary = PRIMARY_TEMPLATE.read_text(encoding="utf-8")

    def test_materialization_is_registered_and_byte_identical(self):
        self.assertEqual(self.template, self.live)
        self.assertTrue(self.template.startswith(EXPECTED_HEADER))
        self.assertEqual(PRIMARY_TEMPLATE.read_bytes(), PRIMARY_LIVE.read_bytes())
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        self.assertIn(
            {
                "source": "templates/starter-workflows/pullfrog-review-fallback.yml",
                "target": ".github/workflows/pullfrog-review-fallback.yml",
            },
            manifest["workflows"],
        )

    def test_primary_is_explicitly_sol_xhigh_and_review_only(self):
        self.assertIn("          model: openai/gpt-sol\n", self.primary)
        self.assertIn("          effort: xhigh\n", self.primary)
        self.assertIn("          push: disabled\n", self.primary)
        self.assertIn("          shell: restricted\n", self.primary)
        self.assertNotIn("openai/gpt-astra", self.primary)

    def test_fallback_trigger_is_inert_without_explicit_activation(self):
        trigger = top_level_section(self.template, "on")
        keys = re.findall(r"^  ([a-zA-Z0-9_-]+):", trigger, flags=re.MULTILINE)
        self.assertEqual(keys, ["check_run", "workflow_dispatch"])
        self.assertIn("      authorize_fallback:\n", trigger)
        self.assertIn("        default: false\n", trigger)
        evaluate = self.template.split("  evaluate:\n", 1)[1].split("  gate_initial:\n", 1)[0]
        fallback = self.template.split("  fallback:\n", 1)[1].split("  finalize:\n", 1)[0]
        self.assertNotIn("PULLFROG_REVIEW_FALLBACK_ENABLED", evaluate)
        self.assertIn("vars.PULLFROG_REVIEW_FALLBACK_ENABLED == 'true'", fallback)
        self.assertIn("github.event.check_run.app.slug == 'pullfrog'", self.template)
        self.assertIn("github.event.check_run.name == 'pullfrog'", self.template)
        self.assertIn("github.event.check_run.name == 'pullfrog-approval'", self.template)
        self.assertNotIn("pull_request_target", trigger)
        self.assertNotRegex(trigger, r"(?m)^  push:")

    def test_jobs_isolate_read_review_and_gate_write_authority(self):
        self.assertEqual(top_level_section(self.template, "permissions"), "  contents: read\n")
        self.assertRegex(
            self.template,
            r"(?s)  evaluate:.*?    permissions:\n      actions: read\n      checks: read\n      contents: read\n      pull-requests: read\n",
        )
        self.assertRegex(
            self.template,
            r"(?s)  gate_initial:.*?    permissions:\n      actions: write\n      checks: write\n      contents: read\n      pull-requests: read\n",
        )
        self.assertRegex(
            self.template,
            r"(?s)  fallback:.*?    permissions:\n      id-token: write\n      contents: read\n      pull-requests: read\n",
        )
        fallback_section = self.template.split("  fallback:\n", 1)[1].split(
            "  publish_review:\n", 1
        )[0]
        publisher_section = self.template.split("  publish_review:\n", 1)[1].split(
            "  finalize:\n", 1
        )[0]
        self.assertNotIn("checks: write", fallback_section)
        self.assertNotIn("contents: write", fallback_section)
        self.assertNotIn("actions: write", fallback_section)
        self.assertNotRegex(fallback_section, r"\$\{\{\s*secrets\.")
        self.assertNotIn("PULLFROG_REMEDIATION_PUBLISH_TOKEN", self.template)
        self.assertIn("          GH_TOKEN: ${{ github.token }}\n", fallback_section)
        self.assertIn("          PULLFROG_FORCE_LOCAL_CLI: '1'\n", fallback_section)
        self.assertNotIn("steps.review_token.outputs.credential", fallback_section)
        self.assertNotIn("mint-review-token", fallback_section)
        self.assertIn("mint-review-token", publisher_section)
        self.assertIn("publish-review-draft", publisher_section)
        self.assertIn(
            "--identity-preflight artifacts/pullfrog-review-fallback/evaluate/publisher-preflight.json",
            publisher_section,
        )
        self.assertIn(
            "          PULLFROG_REVIEW_TOKEN: ${{ steps.review_token.outputs.credential }}\n",
            publisher_section,
        )
        self.assertNotIn("uses: pullfrog/pullfrog@", publisher_section)
        finalize_section = self.template.split("  finalize:\n", 1)[1]
        self.assertIn("      actions: write\n", finalize_section)
        self.assertIn("      checks: write\n", finalize_section)
        self.assertNotIn("contents: write", finalize_section)
        self.assertNotIn("id-token: write", finalize_section)

    def test_single_fallback_is_astra_xhigh_with_structured_output(self):
        fallback_section = self.template.split("  fallback:\n", 1)[1].split(
            "  publish_review:\n", 1
        )[0]
        self.assertEqual(self.template.count("uses: pullfrog/pullfrog@"), 1)
        self.assertIn("          model: openai/gpt-astra\n", self.template)
        self.assertIn("          effort: xhigh\n", self.template)
        self.assertIn("          push: disabled\n", self.template)
        self.assertIn("          shell: restricted\n", self.template)
        self.assertEqual(
            fallback_section.count("          PULLFROG_FORCE_LOCAL_CLI: '1'\n"),
            1,
        )
        self.assertIn("pullfrog-review-draft.v2", self.template)
        self.assertIn("pullfrog-review-fallback-result.v1", self.template)
        self.assertIn("          cwd: source\n", self.template)
        self.assertIn("Seal trusted preflight outside candidate workspace", self.template)
        self.assertIn(
            'python -I -B -S "$RUNNER_TEMP/pullfrog-fallback-preflight/pullfrog_review_fallback.py" verify-identity',
            fallback_section,
        )
        self.assertIn("\"additionalProperties\":false", self.template)
        self.assertIn("needs.evaluate.outputs.status == 'fallback_ready'", self.template)
        self.assertIn("needs.evaluate.outputs.status != 'ignored_fallback_run'", self.template)
        self.assertIn("cancel-in-progress: false", self.template)
        self.assertIn("      github.run_attempt == 1 &&\n", self.template)
        self.assertIn('            --run-attempt "$GITHUB_RUN_ATTEMPT" \\\n', self.template)

    def test_review_draft_requires_explicit_diff_side(self):
        raw = self.template.split("          output_schema: >-\n", 1)[1].splitlines()[0]
        schema = json.loads(raw.replace("${{ needs.evaluate.outputs.pr_number }}", "7"))
        self.assertEqual(schema["properties"]["schema"]["const"], "pullfrog-review-draft.v2")
        finding = schema["properties"]["findings"]["items"]
        self.assertEqual(finding["required"], ["severity", "path", "line", "side", "body"])
        self.assertEqual(finding["properties"]["side"], {"enum": ["LEFT", "RIGHT"]})
        self.assertFalse(finding["additionalProperties"])
        prompt = " ".join(self.template.split())
        self.assertIn("Use LEFT and the original line number for deletions", prompt)
        self.assertIn("Use RIGHT and the new line number for additions or context", prompt)

    def test_sealed_preflight_after_trusted_checkout_removal(self):
        seal = self.template.split("      - name: Seal trusted preflight outside candidate workspace", 1)[1]
        commands = textwrap.dedent(seal.split("        run: |\n", 1)[1].split("\n      - name:", 1)[0])
        files = ("pullfrog_review_fallback.py", "pullfrog_review_contract.py",
                 "pullfrog_trusted_author_policy.py", "pullfrog_trusted_author_policy.json")
        scripts = REPO_ROOT / "scripts/github"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            runner = root / "runner temp"
            runner.mkdir()
            trusted = workspace / "trusted-controller/scripts/github"
            trusted.mkdir(parents=True)
            for name in files:
                (trusted / name).write_bytes((scripts / name).read_bytes())
            (trusted / "unrelated.py").write_text("raise SystemExit(91)\n")
            env = {"PATH": os.defpath, "HOME": temp, "RUNNER_TEMP": str(runner)}
            subprocess.run(["bash", "-c", commands], cwd=workspace, env=env, check=True)
            self.assertFalse((workspace / "trusted-controller").exists())
            sealed = runner / "pullfrog-fallback-preflight"
            self.assertEqual({item.name for item in sealed.iterdir()}, set(files))
            for name in files:
                self.assertEqual((sealed / name).read_bytes(), (scripts / name).read_bytes())
                self.assertEqual((sealed / name).stat().st_mode & 0o777, 0o444)

            # Mimic the next checkout. No import or policy read may consult it.
            candidate = workspace / "source"
            candidate.mkdir()
            env["PYTHONPATH"] = str(candidate)
            for name in (*files, "sitecustomize.py"):
                (candidate / name).write_text("raise SystemExit(92)\n")
            policy = json.loads((sealed / files[-1]).read_bytes())
            repo = policy["repository_slug"]
            author = policy["trusted_authors"][0]
            pr = {
                "number": 7, "state": "open", "draft": False,
                "user": {"id": author["account_id"], "login": author["login"], "type": author["type"]},
                "head": {"ref": "feat/example", "sha": "a" * 40, "repo": {"full_name": repo}},
                "base": {"ref": "dev", "sha": "b" * 40, "repo": {"full_name": repo}},
            }
            # Exercise the sealed CLI and real policy loader. Stub only the GET.
            read_fixture = textwrap.dedent("""
                import io, runpy, sys, urllib.request
                sys.argv = sys.argv[1:]
                repo = sys.argv[sys.argv.index("--repository") + 1]
                def read(request, timeout):
                    expected = f"https://fixture.invalid/repos/{repo}/pulls/7"
                    if request.get_method() != "GET" or request.full_url != expected:
                        raise AssertionError("unexpected API request")
                    return io.BytesIO(sys.stdin.buffer.read())
                urllib.request.urlopen = read
                runpy.run_path(sys.argv[0], run_name="__main__")
            """)
            receipt = root / "preflight.json"
            command = [
                sys.executable, "-I", "-B", "-S", "-c", read_fixture,
                str(sealed / files[0]), "verify-identity", "--api-url", "https://fixture.invalid",
                "--repository", repo, "--pr-number", "7", "--expected-head-sha", "a" * 40,
                "--expected-base-sha", "b" * 40, "--run-attempt", "1", "--out", str(receipt),
            ]
            env["GITHUB_TOKEN"] = "offline-test"
            result = subprocess.run(command, cwd=candidate, env=env, input=json.dumps(pr),
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            evidence = json.loads(receipt.read_bytes())
            self.assertEqual(evidence["status"], "valid")
            policy["trusted_authors"].sort(key=lambda entry: entry["account_id"])
            canonical = json.dumps(policy, sort_keys=True, separators=(",", ":")).encode()
            self.assertEqual(evidence["trusted_author_policy_digest"], hashlib.sha256(canonical).hexdigest())
            receipt.unlink()
            (sealed / files[-1]).unlink()
            result = subprocess.run(command, cwd=candidate, env=env, input=json.dumps(pr),
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("policy_unavailable", result.stderr)
            self.assertFalse(receipt.exists())

    def test_provider_uses_one_scoped_pullfrog_app_lease_and_revokes_it(self):
        fallback_section = self.template.split("  fallback:\n", 1)[1].split(
            "  publish_review:\n", 1
        )[0]
        publisher_section = self.template.split("  publish_review:\n", 1)[1].split(
            "  finalize:\n", 1
        )[0]
        self.assertNotIn("review_token", fallback_section)
        self.assertIn("Mint least-privilege Pullfrog review token", publisher_section)
        self.assertIn("mint-review-token", publisher_section)
        self.assertIn("Revoke least-privilege Pullfrog review token", publisher_section)
        self.assertIn("revoke-review-token", publisher_section)
        self.assertIn("TOKEN_REVOCATION_OUTCOME", publisher_section)
        self.assertIn("token-revocation-outcome.txt", publisher_section)
        self.assertIn("token-lease.json", publisher_section)
        self.assertNotIn("checks: write", publisher_section)
        self.assertNotIn("actions: write", publisher_section)
        self.assertNotIn("contents: write", publisher_section)

    def test_failed_job_rerun_recovers_only_with_active_authorization(self):
        fallback_section = self.template.split("  fallback:\n", 1)[1].split(
            "  publish_review:\n", 1
        )[0]
        finalize_section = self.template.split("  finalize:\n", 1)[1]
        self.assertIn("github.run_attempt == 1", fallback_section)
        self.assertIn("needs.gate_initial.result == 'success'", finalize_section)
        self.assertIn(
            "needs.evaluate.outputs.authorized_fallback == 'true'",
            finalize_section,
        )
        self.assertIn(
            "((github.event_name == 'workflow_dispatch' && inputs.authorize_fallback) ||\n"
            "       vars.PULLFROG_REVIEW_FALLBACK_ENABLED == 'true')",
            finalize_section,
        )
        self.assertIn(
            "(needs.fallback.result != 'skipped' || github.run_attempt > 1)",
            finalize_section,
        )
        self.assertIn("token-revocation-outcome-file", finalize_section)
        self.assertIn("      - publish_review\n", self.template)

    def test_custom_gate_is_exact_head_and_not_the_raw_primary_check(self):
        self.assertIn("pullfrog-review-gate", self.template)
        self.assertIn("publish-gate", self.template)
        self.assertIn("verify-fallback-result", self.template)
        self.assertIn("verify-identity", self.template)
        self.assertIn("needs.evaluate.outputs.head_sha", self.template)
        self.assertNotIn("gh pr merge", self.template)
        self.assertNotIn("git push", self.template)
        self.assertNotIn("force-with-lease", self.template)
        self.assertEqual(self.template.count("handoff-controller"), 2)
        self.assertEqual(
            self.template.count("Hand off deliverable gate to exact-head controller"),
            2,
        )
        self.assertIn(
            "--source-receipt artifacts/pullfrog-review-fallback/evaluate/coordinator.json",
            self.template,
        )
        self.assertIn(
            "--gate-receipt artifacts/pullfrog-review-fallback/gate/initial.json",
            self.template,
        )
        self.assertIn(
            "--gate-receipt artifacts/pullfrog-review-fallback/final/gate.json",
            self.template,
        )

    def test_every_third_party_action_is_immutably_pinned(self):
        uses = re.findall(r"^\s+uses:\s+([^\s#]+)", self.template, flags=re.MULTILINE)
        self.assertGreater(len(uses), 0)
        for use in uses:
            self.assertRegex(use, r"@[0-9a-f]{40}$")
        self.assertIn(
            "pullfrog/pullfrog@25a837a2b078177c3acdce790506d1fd1acedd82",
            uses,
        )

    def test_only_bounded_results_cross_provider_boundary(self):
        self.assertIn("provider/review-draft.json", self.template)
        self.assertIn("pullfrog-review-fallback-provider-${{ github.run_id }}", self.template)
        self.assertIn("action-outcome.txt", self.template)
        self.assertIn("action-result.json", self.template)
        self.assertIn("retention-days: 7", self.template)
        self.assertNotIn("remediation.patch", self.template)
        self.assertNotIn("snapshot.json", self.template)
        self.assertNotIn("review_comments", self.template)

    def test_provider_preflight_failures_still_finalize_the_gate(self):
        self.assertRegex(
            self.template,
            r"(?s)- name: Download bounded untrusted fallback result\n"
            r"        continue-on-error: true\n"
            r"        uses: actions/download-artifact@[0-9a-f]{40}",
        )
        self.assertRegex(
            self.template,
            r"(?s)- name: Validate structured result and exact-head Pullfrog review\n"
            r"        id: validate\n"
            r"        continue-on-error: true\n",
        )
        self.assertRegex(
            self.template,
            r"(?s)- name: Finalize composite exact-head gate\n"
            r"        if: always\(\)\n",
        )


if __name__ == "__main__":
    unittest.main()
