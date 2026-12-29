## Summary

Address both archive findings raised during the review of #117 in task `archive-release-validation-20261229`.

- Write video-relative artifact paths with forward slashes on every platform. Keep strict file, traversal and link checks.
- Preserve the difference between reuse and caption availability. A second batch can reuse a validated no-caption capture without requesting a summary.

Feature PRs target `dev`. Release/promotion PRs target `main`.

## Validation

- Exercise Windows path serialization offline and verify portable paths with the real metadata validator.
- Reuse an existing metadata-only capture in a batch, synchronize summaries and test invalid combinations.
- Run the full archive unit suite, the publication contract, the public safety scan and whitespace checks. No live video requests are needed.

## Documentation Impact

`skills/youtube-transcript-archive/SKILL.md` documents relative file names and no-caption reuse.

## Publication Boundary

This correction targets `dev`. Stable promotion remains a separate owner-authorized PR.

## Changed Files For Publish

- .speculoos/manifest.yaml
- .speculoos/tasks/archive-release-validation-20261229.yaml
- skills/youtube-transcript-archive/SKILL.md
- skills/youtube-transcript-archive/scripts/archive_youtube_batch.py
- skills/youtube-transcript-archive/scripts/archive_youtube_transcript.py
- skills/youtube-transcript-archive/tests/test_archive_youtube_transcript.py
- skills/youtube-transcript-archive/tests/test_portable_manifest_paths.py
- specs/archive-release-validation-20261229/commit-message.txt
- specs/archive-release-validation-20261229/pr-body.md
