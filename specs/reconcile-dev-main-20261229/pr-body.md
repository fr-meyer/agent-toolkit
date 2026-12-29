## Summary

Reconcile the controller changes on `main` at `eb37740cc3c8659ec4dd6c4ba525614a099fa4e0` with `dev` at `016222c21a6a2f6c150a52a967736addbdf816ce` for task `reconcile-dev-main-20261229`. Preserve both histories for a separate stable promotion.

- Keep the manifest check and add the restricted signed shadow workflow. Resolve the trusted validator from the default branch and handle the candidate as Git data.
- Apply the trusted PR author policy to effect-capable operations, pin the reviewed Pullfrog workflow and keep the old merge transport disabled.
- Remove an installation-specific example from the public Git publication guide.
- Preserve the development updater, reviewed skill changes and isolated worker restrictions.

Feature PRs target `dev`. Release/promotion PRs target `main`.

## Validation

- Run the GitHub controller, Speculoos, Linux relay and YouTube archive test suites.
- Check canonical template parity, workflow syntax, reusable references and the exact-head publication inventory.
- Scan the public diff and review the live checks before merging.

## Documentation Impact

The workflow catalog and controller guides describe the signed canary, trusted author policy, review workflow and manual promotion boundary.

- `docs/github-actions-template-catalog.md`
- `docs/pullfrog-cloud-coordinator.md`
- `docs/pullfrog-default-branch-controller-bootstrap.md`
- `docs/pullfrog-destination-guard.md`
- `docs/pullfrog-review-model-fallback.md`
- `docs/pullfrog-review-only-pilot.md`
- `docs/pullfrog-trusted-author-policy.md`
- `docs/speculoos-per-pr-staging.md`

## Publication Boundary

This PR targets `dev`. A separate owner-authorized PR promotes the reviewed tree to `main`. No credential provisioning, automatic merge or worker activation is included.

## Changed Files For Publish

- .github/workflows/pullfrog-cloud-remediation-loop.yml
- .github/workflows/pullfrog-review-fallback.yml
- .github/workflows/pullfrog-standalone-ci.yml
- .github/workflows/pullfrog.yml
- .github/workflows/speculoos-trusted-canary.yml
- .speculoos/manifest.yaml
- .speculoos/tasks/reconcile-dev-main-20261229.yaml
- docs/github-actions-template-catalog.md
- docs/pullfrog-cloud-coordinator.md
- docs/pullfrog-default-branch-controller-bootstrap.md
- docs/pullfrog-destination-guard.md
- docs/pullfrog-review-model-fallback.md
- docs/pullfrog-review-only-pilot.md
- docs/pullfrog-trusted-author-policy.md
- docs/speculoos-per-pr-staging.md
- scripts/github/pullfrog_cloud_coordinator.py
- scripts/github/pullfrog_cloud_remediation.py
- scripts/github/pullfrog_cycle_contract.py
- scripts/github/pullfrog_destination_guard.py
- scripts/github/pullfrog_dev_auto_merge.py
- scripts/github/pullfrog_review_contract.py
- scripts/github/pullfrog_review_fallback.py
- scripts/github/pullfrog_speculoos_attestation.py
- scripts/github/pullfrog_standalone_actions.py
- scripts/github/pullfrog_standalone_github.py
- scripts/github/pullfrog_standalone_review.py
- scripts/github/pullfrog_standalone_runtime.py
- scripts/github/tests/test_pullfrog_cloud_coordinator.py
- scripts/github/tests/test_pullfrog_cloud_coordinator_workflow_policy.py
- scripts/github/tests/test_pullfrog_cloud_remediation.py
- scripts/github/tests/test_pullfrog_cloud_remediation_workflow_policy.py
- scripts/github/tests/test_pullfrog_cycle_contract.py
- scripts/github/tests/test_pullfrog_destination_guard.py
- scripts/github/tests/test_pullfrog_dev_auto_merge.py
- scripts/github/tests/test_pullfrog_review_contract.py
- scripts/github/tests/test_pullfrog_review_fallback.py
- scripts/github/tests/test_pullfrog_review_fallback_workflow_policy.py
- scripts/github/tests/test_pullfrog_speculoos_attestation.py
- scripts/github/tests/test_pullfrog_standalone_actions.py
- scripts/github/tests/test_pullfrog_standalone_controller.py
- scripts/github/tests/test_pullfrog_standalone_github.py
- scripts/github/tests/test_pullfrog_standalone_review.py
- scripts/github/tests/test_pullfrog_standalone_runtime.py
- scripts/github/tests/test_pullfrog_standalone_store.py
- scripts/github/tests/test_pullfrog_workflow_policy.py
- scripts/github/tests/test_speculoos_pr_contract_per_pr.py
- scripts/github/validate_pullfrog_workflow.sh
- skills/workspace-git-publish/SKILL.md
- specs/reconcile-dev-main-20261229/commit-message.txt
- specs/reconcile-dev-main-20261229/pr-body.md
- templates/repo-workflow-materialization-manifest.json
- templates/starter-workflows/pullfrog-cloud-remediation-loop.yml
- templates/starter-workflows/pullfrog-review-fallback.yml
- templates/starter-workflows/pullfrog-standalone-ci.yml
- templates/starter-workflows/pullfrog.yml
- templates/starter-workflows/speculoos-trusted-canary.yml
