## Summary

The archive parser currently drops spoken lines beginning with header or comment prefixes, including NOTEBOOKS and Language:. The opening commit adds a regression for this existing defect and documents the parser contract. The Windows archive check is expected to expose the failure until the bounded repair supplies the parser change. A follow-up must preserve both text and timestamps. This change tracks task `caption-cue-text-20261229`.

Feature PRs target `dev`. Release/promotion PRs target `main`.

## Validation

- Preserve spoken prefixes in single-line and multiline cues with their timestamps.
- Keep actual metadata and comment blocks out of the transcript.
- Run the offline archive suite and native Windows CI on the repaired revision.

## Documentation Impact

The parser docstring now describes how to treat header-like words inside timed captions. Existing archive formats and operator procedures stay the same.

## Publication Boundary

- No network downloads, caption retrieval changes, workflow changes or archive migrations.
- No change to the private archive configuration or automatic merge.

## Changed Files For Publish

- .speculoos/manifest.yaml
- .speculoos/tasks/caption-cue-text-20261229.yaml
- skills/youtube-transcript-archive/scripts/archive_youtube_transcript.py
- skills/youtube-transcript-archive/tests/test_archive_youtube_transcript.py
- specs/caption-cue-text-20261229/commit-message.txt
- specs/caption-cue-text-20261229/pr-body.md
