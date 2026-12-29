## Summary

Stage the per-PR validator for separate evaluation. Its candidate, base and trusted checkout must match the expected revisions. Use literal Git paths and reject incomplete, malformed or out-of-scope evidence. Retain the current manifest-based hosted check and supply its task and full publication inventory. The staging script is not invoked by a hosted workflow.

Feature PRs target `dev`. Release/promotion PRs target `main`.

## Validation

- The per-PR staging suite checks exact Git paths, independent identity, policy drift and malformed input.
- The existing hosted workflow and validator remain unchanged.
- Run the repository tests, the exact-head Speculoos contract and whitespace checks.

## Documentation Impact

docs/speculoos-per-pr-staging.md describes the two validation modes and prerequisites for any future activation.

## Publication Boundary

Owner approval covers source review and normal checks only. No credential change, manual rerun, live pilot, merge, deployment or release is authorized. Close the PR to withdraw it.

## Changed Files For Publish

- .speculoos/manifest.yaml
- .speculoos/tasks/speculoos-per-pr-staging.yaml
- docs/speculoos-per-pr-staging.md
- scripts/github/speculoos_per_pr_contract.py
- scripts/github/tests/test_speculoos_per_pr_staging.py
- specs/speculoos-per-pr-staging/commit-message.txt
- specs/speculoos-per-pr-staging/pr-body.md
