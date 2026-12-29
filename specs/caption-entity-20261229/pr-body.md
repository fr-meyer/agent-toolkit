## Summary

A caption that teaches the literal name of the nonbreaking-space entity can lose the whole cue. Task `caption-entity-20261229` adds regression coverage for literal text and ordinary whitespace. The initial revision documents the intended behavior. Two tests reproduce the data loss until the redundant second decode in the parser is removed.

Feature PRs target `dev`. Release/promotion PRs target `main`.

## Validation

- Preserve the text and original start time of a cue containing only an escaped entity.
- Confirm that actual nonbreaking spaces still normalize and that other escaped entities decode once.
- Run the offline archive suite on Linux and Windows.

## Documentation Impact

The parser docstring records the single decoding step before whitespace normalization.

## Publication Boundary

Stop after independent review. No merge, workflow changes, archive migration or network retrieval.

## Changed Files For Publish

- skills/youtube-transcript-archive/scripts/archive_youtube_transcript.py
- skills/youtube-transcript-archive/tests/test_archive_youtube_transcript.py
- specs/caption-entity-20261229/commit-message.txt
- specs/caption-entity-20261229/pr-body.md
- specs/caption-entity-20261229/task.yaml
