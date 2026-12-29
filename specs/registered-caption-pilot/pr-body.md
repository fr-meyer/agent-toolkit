## Summary

The manifest route currently makes a caption repair change protected task files. A base registration lets one same-repository caption task provide its own exact packet, checked by the validator from dev. The registration expires on the next advance of dev. The normal validator remains the default. This change tracks task `registered-caption-pilot`.

Feature PRs target `dev`. Release/promotion PRs target `main`.

## Validation

- Reject forks, stale bases, changed registrations, invalid packets and unauthorized paths.
- Validate the exact caption task with the reviewed base validator and preserve the explicit review hold.
- Run the existing contract tests, materialization and workflow checks.

## Documentation Impact

docs/speculoos-per-pr-staging.md documents the registered task, expiration, file inventory and review hold.

## Publication Boundary

- No change to the destination guard, trusted canary, App permissions or merge policy.
- No new workflow trigger, reusable workflow reference, deployment or promotion.

## Changed Files For Publish

- .github/workflows/speculoos.yml
- .speculoos/manifest.yaml
- .speculoos/registered-caption.json
- .speculoos/tasks/registered-caption-pilot.yaml
- docs/speculoos-per-pr-staging.md
- scripts/github/speculoos_pr_contract.py
- scripts/github/tests/test_speculoos_registered_caption.py
- specs/registered-caption-pilot/commit-message.txt
- specs/registered-caption-pilot/pr-body.md
- templates/starter-workflows/speculoos.yml
