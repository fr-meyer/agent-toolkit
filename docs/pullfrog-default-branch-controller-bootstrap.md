# Pullfrog default-branch controller bootstrap

The repository default branch carries the trusted workflow and Python controller source required for GitHub to receive Pullfrog evidence events and run the repository-owned exact-head review, remediation, reconciliation, and merge gates.

The original bootstrap used the reviewed controller at `ca41d2890df2c53433c19efa3d3f7f249640ef7e`. Maintain the canonical workflows in `templates/` and materialize their byte-identical copies through `templates/repo-workflow-materialization-manifest.json`.

The review finalizer publishes `pullfrog-review-gate` only after reconstructing exact repository, PR, base, head, review, thread, profile, and digest evidence. GitHub does not emit `check_run` events for checks created by GitHub Actions, so a current valid gate performs one bounded `workflow_dispatch` handoff carrying only the exact PR number and expected head SHA. In-progress, invalid, stale, drifted, or digest-mismatched gates do not dispatch. Invalid fallback receipts use a distinct non-canonical digest and cannot authorize remediation.

The legacy single-ref merge controller and its push transport are disabled. The remediation workflow has no merge job or contents-write grant. The standalone atomic protocol is limited to `dev` and requires independently qualified custody of both refs. Stable promotion requires a separate owner-authorized PR.

Pullfrog-native repository-wide auto-merge remains disabled. The fallback workflow is inert unless a separately approved manual dispatch authorizes one exact identity or `PULLFROG_REVIEW_FALLBACK_ENABLED` is later enabled after a successful hosted pilot. Pullfrog provider execution receives no repository publication or merge credential. The publisher-only `PULLFROG_REMEDIATION_PUBLISH_TOKEN`, hosted fallback and remediation pilots, required-check migration, release, deployment, settings changes, branch deletion, force-push, and credential provisioning remain separate gates.
