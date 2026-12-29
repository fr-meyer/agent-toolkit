"""Offline checks for the updater and the separate provider-free PR fixture."""
from pathlib import Path
import json
import re
import unittest


ROOT = Path(__file__).resolve().parents[3]
TEMPLATES = ROOT / "templates"
REUSABLE = "cross-repo-workflow-updater-reusable.yml"
HARNESS = "pr-automation-dogfood-reusable.yml"


def source(filename):
    return (TEMPLATES / "reusable-workflows" / filename).read_text(encoding="utf-8")


class ConsumerWorkflowTests(unittest.TestCase):
    def test_canonical_live_equivalence(self):
        manifest = json.loads((TEMPLATES / "repo-workflow-materialization-manifest.json").read_bytes())
        mapped = {item["target"]: item["source"] for item in manifest["workflows"]}
        self.assertEqual(set(mapped), {p.relative_to(ROOT).as_posix() for p in (ROOT / ".github/workflows").glob("*.yml")})
        for target, template in mapped.items():
            with self.subTest(workflow=target):
                self.assertEqual((ROOT / template).read_bytes(), (ROOT / target).read_bytes())

    def test_toolkit_checkout_is_independent_of_consumer_auth(self):
        workflow = source(REUSABLE)
        before, update = workflow.split("      - name: Run cross-repo workflow updater\n")
        self.assertIn("\npermissions:\n  contents: read\n  actions: read\n\njobs:", before)
        self.assertEqual(workflow.count("permissions:"), 1)
        self.assertNotIn("secrets.", before)
        self.assertNotIn("    env:", before)
        checkout = before.split("      - name: Checkout shared workflow repository\n")[1].split("\n\n")[0]
        self.assertRegex(checkout, r"^        uses: actions/checkout@[a-f0-9]{40} # v6\n")
        self.assertEqual(checkout.split("        with:\n")[1].splitlines(), [
            "          fetch-depth: 0",
            "          persist-credentials: false",
            "          token: ${{ github.token }}",
        ])
        step, after = update.split("      - name: Fail on critical updater failures")
        self.assertIn("GITHUB_TOKEN: ${{ secrets.ELEVATED_GITHUB_TOKEN || github.token }}", step)
        self.assertIn("GIT_CONFIG_VALUE_0: '!gh auth git-credential'", step)
        self.assertIn('"--clone-consumers"', step)
        self.assertNotIn("secrets.", after)
        self.assertNotIn(".tmp/", after)
        self.assertRegex(after, r"(?m)^          path: artifacts/cross-repo-workflow-updater-summary.json$")
        self.assertNotIn("x-access-token:", workflow)

    def test_pr_fixture_is_separate_from_distribution(self):
        harness = source(HARNESS)
        self.assertIn("\npermissions:\n  contents: read\n\njobs:", harness)
        self.assertIn("persist-credentials: false", harness)
        for action in re.findall(r"uses: (\S+)", harness):
            self.assertRegex(action, r"@[a-f0-9]{40}$")
        self.assertIn("python -I scripts/github/tests/test_cross_repo_workflow_updater.py -v", harness)
        self.assertNotIn("secrets.", harness)
        self.assertNotIn("--clone-consumers", harness)
        self.assertNotIn("--create-pr", harness)
        self.assertNotIn(REUSABLE, harness)
        trigger = (TEMPLATES / "starter-workflows/pr-automation-dogfood-pr-trigger.yml").read_text(encoding="utf-8")
        self.assertIn(f"uses: ./.github/workflows/{HARNESS}", trigger)
        for path in ("scripts/github/tests/**", "scripts/github/cross_repo_workflow_updater.py",
                     f"templates/reusable-workflows/{REUSABLE}"):
            self.assertIn(f"- '{path}'", trigger)


if __name__ == "__main__":
    unittest.main()
