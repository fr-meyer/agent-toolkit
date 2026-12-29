## Summary

A caption repair needs an independent task packet without changing protected files. Bind the packet to its reviewed registration and owner on the exact development base. Start the provider-free automation suite on archive changes so it runs on both the regression and the repair. This change tracks task `cloud-caption-registration`.

Feature PRs target `dev`. Release/promotion PRs target `main`.

## Validation

- Reject unregistered or stale task packets, forks, unexpected authors and files outside the registered scope.
- Retain review-only delivery and check that each workflow matches its template.
- Run validation, materialization and workflow checks.

## Documentation Impact

docs/speculoos-per-pr-staging.md documents owner identity, scope, registration expiry and the review hold. docs/github-actions-template-catalog.md describes the new archive path trigger.

## Publication Boundary

- No merge of the caption repair, stable branch promotion or production rollout.
- No changes to the canary, publisher authority, credential handling or branch protections.

## Changed Files For Publish

- .github/workflows/pr-automation-dogfood-pr-trigger.yml
- .github/workflows/speculoos.yml
- .speculoos/manifest.yaml
- .speculoos/registered-cloud-caption.json
- .speculoos/tasks/cloud-caption-registration.yaml
- docs/github-actions-template-catalog.md
- docs/speculoos-per-pr-staging.md
- scripts/github/speculoos_pr_contract.py
- scripts/github/tests/test_pullfrog_speculoos_workflow_policy.py
- scripts/github/tests/test_speculoos_registered_caption.py
- specs/cloud-caption-registration/commit-message.txt
- specs/cloud-caption-registration/pr-body.md
- templates/starter-workflows/pr-automation-dogfood-pr-trigger.yml
- templates/starter-workflows/speculoos.yml
