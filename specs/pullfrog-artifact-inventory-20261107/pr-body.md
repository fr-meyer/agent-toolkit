## Summary

Retry repository-wide artifact scans within the existing limits when inventory totals change between pages. Require two matching complete scans, retaining expiry, duplicate, identity and signed-history checks. Supply this branch's own contribution packet for the existing hosted check. This change does not resume a failed remediation or modify the per-PR validator.

Feature PRs target `dev`. Release/promotion PRs target `main`.

## Validation

- Accept two consecutive complete inventories and reject incomplete, duplicate, expired or persistently changing evidence.
- Preserve all existing history validation and limits.
- Run the repository tests, the exact-head Speculoos contract and whitespace checks.

## Documentation Impact

No documentation change is needed. The retry is internal to the existing bounded history reader and changes neither configuration nor the publication contract.

## Publication Boundary

The owner separately authorized manual integration of this PR into `dev` after review and normal checks. No auto-merge, credential or settings changes, live pilot, deployment or release.

## Changed Files For Publish

- .speculoos/manifest.yaml
- .speculoos/tasks/pullfrog-artifact-inventory-20261107.yaml
- scripts/github/pullfrog_cloud_remediation.py
- scripts/github/tests/test_pullfrog_cloud_remediation.py
- specs/pullfrog-artifact-inventory-20261107/commit-message.txt
- specs/pullfrog-artifact-inventory-20261107/pr-body.md
