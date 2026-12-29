## Summary

Verify the archive on a hosted Windows runner and exercise a real child process that exits with the Windows logoff status. The workflow checks the proposed revision, uses read-only permissions and runs on archive changes. This change tracks task `archive-windows-20261229`.

Feature PRs target `dev`. Release/promotion PRs target `main`.

## Validation

- Verify the pull request head on Windows and run the archive suite with Python 3.13.
- Confirm that an interrupted child stops caption retries.
- Check workflow lint, materialization and reusable workflow references.
- Treat Python syntax warnings as errors and preserve the metadata fixture bytes exactly.

## Documentation Impact

docs/github-actions-template-catalog.md records the archive workflow and its canonical mapping.

## Publication Boundary

- No live media requests or publishing credentials in the archive job.
- No changes to automated merge policy.

## Changed Files For Publish

- .github/workflows/youtube-transcript-archive-ci.yml
- .speculoos/manifest.yaml
- .speculoos/tasks/archive-windows-20261229.yaml
- docs/github-actions-template-catalog.md
- skills/youtube-transcript-archive/tests/test_process_interruption.py
- skills/youtube-transcript-archive/tests/test_youtube_metadata_storage.py
- specs/archive-windows-20261229/commit-message.txt
- specs/archive-windows-20261229/pr-body.md
- templates/repo-workflow-materialization-manifest.json
- templates/starter-workflows/youtube-transcript-archive-ci.yml
