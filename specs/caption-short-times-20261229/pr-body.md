## Summary

The archive reader drops short WebVTT cues and can lose the cue crossing an hour boundary. Task `caption-short-times-20261229` starts with regression tests and the reader contract. Two tests are expected to fail until the bounded repair updates the timestamp expression. Preserve each original timestamp and keep existing hour-based cues and settings working.

Feature PRs target `dev`. Release/promotion PRs target `main`.

## Validation

- Check both endpoints with and without hours.
- Preserve existing long formats and ignore unrelated text and timestamps without milliseconds.
- Run the archive suite offline and on Windows.

## Documentation Impact

The parser docstring explains the timestamp formats and preservation of the original start time.

## Publication Boundary

Stop after independent review. No merge, workflow changes, archive migration or network retrieval.

## Changed Files For Publish

- skills/youtube-transcript-archive/scripts/archive_youtube_transcript.py
- skills/youtube-transcript-archive/tests/test_archive_youtube_transcript.py
- specs/caption-short-times-20261229/commit-message.txt
- specs/caption-short-times-20261229/pr-body.md
- specs/caption-short-times-20261229/task.yaml
