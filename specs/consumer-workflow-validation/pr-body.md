## Summary

Use the built-in read-only credential for Toolkit checkout. Restrict consumer credentials to the updater step and upload only its summary. Clone only impacted, selected repositories. Compare exact template bytes at the requested commit, recheck fetched consumer content before local writes, and keep local-only execution separate from PR operations. Run an isolated Git fixture with explicit expected outputs through the read-only PR harness.

Feature PRs target `dev`. Release/promotion PRs target `main`.

## Validation

- Checkout never selects or persists the optional cross-repository credential.
- Local synthetic tests prove current, historical, diverged, missing and retired consumer outcomes.
- Canonical workflows match their runtime copies and ref bindings remain valid.
- Run the repository tests, the exact-head Speculoos contract and whitespace checks.

## Documentation Impact

docs/github-actions-template-catalog.md and docs/cross-repo-workflow-updater-contract.md describe the credential boundary and reproducible synthetic check.

## Publication Boundary

The owner separately authorized manual integration of this PR into `dev` after review and normal checks. No auto-merge, credential or settings changes, live pilot, deployment or release.

## Changed Files For Publish

- .github/workflows/cross-repo-workflow-updater-reusable.yml
- .github/workflows/pr-automation-dogfood-pr-trigger.yml
- .github/workflows/pr-automation-dogfood-reusable.yml
- .speculoos/manifest.yaml
- .speculoos/tasks/consumer-workflow-validation.yaml
- docs/cross-repo-workflow-updater-contract.md
- docs/github-actions-template-catalog.md
- scripts/github/cross_repo_workflow_updater.py
- scripts/github/tests/fixtures/cross_repo_workflow_updater/consumer.json
- scripts/github/tests/test_consumer_workflow_policy.py
- scripts/github/tests/test_cross_repo_workflow_updater.py
- specs/consumer-workflow-validation/commit-message.txt
- specs/consumer-workflow-validation/pr-body.md
- templates/reusable-workflows/cross-repo-workflow-updater-reusable.yml
- templates/reusable-workflows/pr-automation-dogfood-reusable.yml
- templates/starter-workflows/pr-automation-dogfood-pr-trigger.yml
