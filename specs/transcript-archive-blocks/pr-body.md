## Summary

Check the selected language and metadata generation before requesting captions. Explain when to stop on access restrictions, how to preserve completed work and how to record an interrupted batch without storing sensitive diagnostics. Keep authenticated access subject to the user’s explicit approval.

Feature PRs target `dev`. Release/promotion PRs target `main`.

## Validation

- Distinguish complete, partial, metadata-only and absent captures.
- Record blocked and unattempted inputs separately and avoid automatic retries after an access restriction.
- Verify the existing helper commands and run the transcript archive test suite.
- Run the repository tests, the exact-head Speculoos contract and whitespace checks.

## Documentation Impact

The portable instructions in skills/youtube-transcript-archive/SKILL.md use the current helper interfaces. No runtime behavior or access policy changes.

## Publication Boundary

Owner approval covers source review and normal checks only. No credential change, manual rerun, live pilot, merge, deployment or release is authorized. Close the PR to withdraw it.

## Changed Files For Publish

- .speculoos/manifest.yaml
- .speculoos/tasks/transcript-archive-blocks.yaml
- skills/youtube-transcript-archive/SKILL.md
- specs/transcript-archive-blocks/commit-message.txt
- specs/transcript-archive-blocks/pr-body.md
