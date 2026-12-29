## Summary

A caption teaching a markup example can lose a word or its whole cue. Task `caption-entity-20261230` adds regression coverage for escaped angle brackets and real formatting. The initial revision documents the intended behavior. Two tests reproduce the data loss when decoding runs before markup removal.

Feature PRs target `dev`. Release/promotion PRs target `main`.

## Validation

- Preserve the text and original start time of a cue containing only escaped tag text.
- Confirm that actual formatting is removed and nested escapes decode once.
- Run the offline archive suite on Linux and Windows.

## Documentation Impact

The parser docstring records the intended order of tag removal, decoding and whitespace normalization.

## Publication Boundary

Stop after independent review. No merge, workflow changes, archive migration or network retrieval.

## Changed Files For Publish

- skills/youtube-transcript-archive/scripts/archive_youtube_transcript.py
- skills/youtube-transcript-archive/tests/test_archive_youtube_transcript.py
- specs/caption-entity-20261230/commit-message.txt
- specs/caption-entity-20261230/pr-body.md
- specs/caption-entity-20261230/task.yaml
