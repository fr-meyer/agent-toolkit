## Summary

A delayed gate can turn a clean review into a failure after the PR closes. Recheck the live PR before publishing a native result and suppress obsolete deliveries without authorizing follow-up work. Select the signed shadow workflow by task path before evaluating its existing branch and repository conditions. Register a separate owner-only caption regression to exercise ordinary App routing after promotion. This change tracks task `cloud-review-event-scope`.

Feature PRs target `dev`. Release/promotion PRs target `main`.

## Validation

- Skip delayed native deliveries for closed or superseded reviews without changing the check or dispatching follow-up work.
- Keep current review failures blocking and require a matching signed shadow packet for the canary.
- Validate a fresh registration against its introducing merge and retain the review hold.
- Compare all live workflows with their templates and run the Pullfrog and Speculoos suites.

## Documentation Impact

docs/speculoos-per-pr-staging.md describes shadow task paths and the next owner registration. docs/github-actions-template-catalog.md and docs/pullfrog-review-model-fallback.md describe event routing and the final identity check.

## Publication Boundary

- Preserve the owner-only event policy, signer identity, protected destinations and approval requirements.
- No automatic merge, provider activation, permission changes or production deployment.

## Changed Files For Publish

- .github/workflows/speculoos-trusted-canary.yml
- .speculoos/manifest.yaml
- .speculoos/registered-cloud-caption.json
- .speculoos/tasks/cloud-review-event-scope.yaml
- docs/github-actions-template-catalog.md
- docs/pullfrog-review-model-fallback.md
- docs/speculoos-per-pr-staging.md
- scripts/github/pullfrog_review_fallback.py
- scripts/github/pullfrog_speculoos_attestation.py
- scripts/github/speculoos_pr_contract.py
- scripts/github/tests/test_pullfrog_review_fallback.py
- scripts/github/tests/test_pullfrog_speculoos_attestation.py
- scripts/github/tests/test_pullfrog_speculoos_publisher.py
- scripts/github/tests/test_speculoos_pr_contract_per_pr.py
- scripts/github/tests/test_speculoos_registered_caption.py
- specs/cloud-review-event-scope/commit-message.txt
- specs/cloud-review-event-scope/pr-body.md
- templates/starter-workflows/speculoos-trusted-canary.yml
