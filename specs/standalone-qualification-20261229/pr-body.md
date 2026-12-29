## Summary

Add a bounded local coding adapter, durable cancellation and reservations, an independent Speculoos check publisher and a review-only mode for customized consumer workflows. The registration covers one existing customized workflow and requires explicit filters. The adapter cannot publish its output. The App receives checks-only authority from a separate trusted host. Block provider dispatch before persisting a repair claim when the publishing credential is absent. This change tracks task `standalone-qualification-20261229`.

Feature PRs target `dev`. Release/promotion PRs target `main`.

## Validation

- Exercise container identity, resource limits, cancellation, bounded output and cleanup.
- Verify SQLite restart, replay prevention and lost-acknowledgement handling.
- Verify signed evidence against the current branches, restrict the App to checks on one repository and reconcile uncertain results without a second write.
- Require explicit consumer and starter selection to publish a single report while preserving customized workflows.
- Confirm an unavailable publisher blocks repair claims while preserving clean evaluation receipts.

## Documentation Impact

The standalone runtime and SQLite notes document operator responsibilities. The Speculoos staging guide describes the independent App. The distribution specification and updater contract describe review-only comparisons.

- `docs/cross-repo-workflow-distribution-spec.md`
- `docs/cross-repo-workflow-updater-contract.md`
- `docs/speculoos-per-pr-staging.md`
- `docs/standalone-pr-automation.md`
- `docs/standalone-runtime-worker-lane-c.md`
- `docs/standalone-sqlite-lane-a.md`
- `docs/pullfrog-cloud-coordinator.md`

## Publication Boundary

- No automated merges or new default worker activation.
- No personal credentials, gateway configuration or live account data in source or tests.
- No automatic replacement of customized consumer workflows.

## Changed Files For Publish

- .github/workflows/pullfrog-cloud-remediation-loop.yml
- .speculoos/manifest.yaml
- .speculoos/tasks/standalone-qualification-20261229.yaml
- docs/cross-repo-workflow-distribution-spec.md
- docs/cross-repo-workflow-updater-contract.md
- docs/pullfrog-cloud-coordinator.md
- docs/speculoos-per-pr-staging.md
- docs/standalone-pr-automation.md
- docs/standalone-runtime-worker-lane-c.md
- docs/standalone-sqlite-lane-a.md
- scripts/github/cross_repo_workflow_updater.py
- scripts/github/pullfrog_cloud_remediation.py
- scripts/github/pullfrog_offline_coder.py
- scripts/github/pullfrog_speculoos_app.py
- scripts/github/pullfrog_speculoos_publisher.py
- scripts/github/pullfrog_standalone_reservations.py
- scripts/github/pullfrog_standalone_sqlite.py
- scripts/github/tests/test_cross_repo_workflow_updater.py
- scripts/github/tests/test_pullfrog_cloud_remediation.py
- scripts/github/tests/test_pullfrog_cloud_remediation_workflow_policy.py
- scripts/github/tests/test_pullfrog_offline_coder.py
- scripts/github/tests/test_pullfrog_speculoos_app.py
- scripts/github/tests/test_pullfrog_speculoos_publisher.py
- scripts/github/tests/test_pullfrog_standalone_reservations.py
- specs/standalone-qualification-20261229/commit-message.txt
- specs/standalone-qualification-20261229/pr-body.md
- templates/cross-repo-workflow-distribution-manifest.json
- templates/starter-workflows/pullfrog-cloud-remediation-loop.yml
