## Summary

Separate publication from the CI worker. Add an opt-in host library that validates delivery, approval, parent, patch, author and destination, consumes one attempt before requesting a scoped token and rechecks before sending. Keep an ambiguous response on hold across process restarts. Classify Speculoos check events as evidence so a dry-run receipt no longer describes them as Pullfrog reviews. The existing workflow remains inactive when its publisher is unavailable. This change tracks task `repair-publisher-20261229`.

Feature PRs target `dev`. Release/promotion PRs target `main`.

## Validation

- Run all 868 Python helper tests on Linux and 129 focused tests on macOS.
- Test a single conditional feature branch update against a local Git repository. Verify lost acknowledgements, concurrent claims, stale restores, controller cancellation and revocation handling.
- Keep a Speculoos trigger distinct from a native review. Reject invalid review events and require the legacy check even with a successful independent check.
- Verify this source introduces no active workflow caller, installation, credential or merge path.

## Documentation Impact

The host guide describes the required independent review and credential boundary. The reservation guide covers the external checkpoint and recovery after an uncertain write.

- `docs/pullfrog-remediation-publisher.md`
- `docs/pullfrog-remediation-reservations.md`

## Publication Boundary

- No workflow activation, publication credential, account configuration or change to the merge policy.
- No provider request or automatic repair. Live publisher qualification remains separate.
- No substitution of shadow evidence for required release checks.

## Changed Files For Publish

- .speculoos/manifest.yaml
- .speculoos/tasks/repair-publisher-20261229.yaml
- docs/pullfrog-remediation-publisher.md
- docs/pullfrog-remediation-reservations.md
- scripts/github/pullfrog_cloud_coordinator.py
- scripts/github/pullfrog_destination_guard.py
- scripts/github/pullfrog_remediation_publisher.py
- scripts/github/pullfrog_remediation_reservations.py
- scripts/github/tests/test_pullfrog_cloud_coordinator.py
- scripts/github/tests/test_pullfrog_destination_guard.py
- scripts/github/tests/test_pullfrog_remediation_publisher.py
- scripts/github/tests/test_pullfrog_remediation_reservations.py
- specs/repair-publisher-20261229/commit-message.txt
- specs/repair-publisher-20261229/pr-body.md
