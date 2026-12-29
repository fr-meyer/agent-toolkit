---
name: youtube-transcript-archive
description: Use this skill when the user wants to archive, refresh, reuse, summarize, or produce a durable Markdown report from a YouTube video's captions or transcript. Apply it for YouTube URL/video ID transcript extraction, caption-only archival with yt-dlp, duplicate/reprocess decisions, stable transcript folder trees, metadata capture, cleaned/timestamped transcript files, and report generation. Do not use it for downloading YouTube video/audio media, non-YouTube transcripts, live-stream monitoring, or copyright-sensitive media mirroring.
---

# YouTube Transcript Archive

## Goal

Archive a YouTube video's captions/transcript into a stable folder with metadata, raw subtitle evidence, cleaned transcript files, and a canonical Markdown report.

Default to caption/subtitle extraction only. Do not download video or audio unless the user explicitly asks for a separate media workflow.

## Portability contract

Resolve `archive_root` from the first trusted source available:
1. explicit caller input
2. project/repository configuration
3. host-agent local environment notes

Do not hardcode workspace-specific paths in this reusable skill. Host-specific files may act as local adapters, but they are not part of the portable skill contract. If no trusted archive root is available, ask before writing files.

## Required inputs

- YouTube URL or video ID
- trusted `archive_root`
- optional language preference, e.g. `en`, `fr`, `fr-orig`, or `best`
- optional duplicate policy: `reuse` (default), `refresh`, or `resume`

## Archive layout

Use this canonical layout under `archive_root/<video_id>/`:

```text
<video_id>/
├── report.md                  # alias for the latest/default language report
├── manifest.json              # selects the canonical metadata generation
├── metadata.<raw-sha256>.json.gz
├── metadata.json              # optional preserved rollback twin on migrated archives
├── subtitles-list.txt
├── reports/
│   └── <lang>.md
├── manifests/
│   └── <lang>.json
├── raw/
│   └── <lang>/
│       └── <video_id>.<lang>.vtt
└── transcript/
    └── <lang>/
        ├── clean.txt
        ├── clean-deduped.txt
        ├── timestamped.txt
        └── timestamped-deduped.txt
```

Do not create parallel near-duplicate folders for the same video ID. Language variants belong in language-specific subfolders inside the same video folder unless the user explicitly requests a different archive structure. Resolve metadata only through `manifest.json` and the shared storage helper; never require or fall back to `metadata.json` when the manifest declares compressed storage.

Paths in `manifest.files` are relative to the video directory and use forward slashes on every platform, including Windows. Keep absolute paths and parent traversal out of the manifest.

## Duplicate policy

Check local captures **before any network request**. The extraction CLI fetches remote metadata even when it eventually reports `reused`.

1. Resolve the video ID locally when the input identifies it. Deduplicate repeated video and language pairs.
2. Use `resolve_existing_archive(video_dir, requested_lang)` in `scripts/archive_youtube_transcript.py` to validate the manifest, declared files and metadata generation. Check the selected language's report and transcript. For `best`, check the canonical alias. Preserve all existing files if validation reports a storage error.
3. Classify a validated capture with its required files as complete. A confirmed `metadata-only-no-captions` capture has no transcript to summarize. A folder with missing artifacts is partial. An absent folder has no local capture.

Default behavior:
- For a complete capture, reuse the selected report and transcript directly unless a refresh is requested. Exclude it from network batches. A missing summary can be written from the local transcript.
- `partial`: resume/rebuild missing artifacts
- `refresh`: re-run extraction in the same video/language folder and update that language's manifest/report; do not create a sibling duplicate
- different requested language: keep the same video folder and produce separate language-specific raw/transcript/report artifacts

## Workflow

### 1. Confirm scope and safety

- Verify the input is a YouTube URL/video ID.
- Confirm this is transcript/caption archival, not media downloading.
- Resolve `archive_root`; ask if unavailable.
- Choose language policy: use the user's language if given; otherwise use `best` and document what was selected.

### 2. Extract and normalize artifacts

Start with public caption access. Use a trusted tool configuration that does not silently use a signed-in account. An authenticated attempt requires explicit user approval for the affected videos, an account authorized to view them and an approved local authentication mechanism. Never ask the user to paste credentials or cookies into chat. The archive helpers have no authentication flag. Leave the entries blocked if a legitimate approved method is unavailable.

Preferred deterministic helper:

```bash
python skills/youtube-transcript-archive/scripts/archive_youtube_transcript.py \
  --archive-root "$ARCHIVE_ROOT" \
  --lang best \
  "$YOUTUBE_URL"
```

Useful flags:
- `--refresh` — re-download and update existing artifacts
- `--yt-dlp-bin <path>` — use a non-default yt-dlp binary
- `--summary-file <path>` — inject an already-written Markdown summary into `report.md`
- `--no-caption-fallback` — fail immediately if the selected `best` caption track cannot be downloaded
- `--max-caption-candidates <n>` — cap the number of `best` caption tracks tried before failing; default is `12`
- `--metadata-only-on-no-captions` — write manifest-selected compressed metadata, `subtitles-list.txt`, `manifest.json`, and a metadata-only `report.md` instead of failing when YouTube exposes no captions

The helper must call `yt-dlp` in skip-download mode and must not download video/audio streams.

When `--lang best` is used, prefer source/original-language captions when YouTube exposes them, including `*-orig` tracks, then fall back through plain source-language tracks, common archive languages, and remaining caption tracks. Allow bounded fallback only for a track-specific failure, such as an advertised subtitle file with no usable cues. Preserve the helper's `caption_fallback_errors` when it selects another track.

#### When access is blocked

Stop further track attempts and pause network work affected by the same restriction at the first clear signal. Preserve prior captures and continue local summaries and validation. Never treat an access error as evidence that the video has no captions.

| Helper classification | Signal | Response |
| --- | --- | --- |
| `auth_required` | Login, age confirmation or private access required | Leave blocked pending explicit approval and legitimate access. |
| `bot_check` | CAPTCHA, unusual traffic or a request to confirm the viewer is human | Stop automation. Do not try to bypass the challenge. |
| `rate_limited` | HTTP 429 or too many requests | Pause the affected queue and respect any server wait time. Do not start a retry loop. |

A process interruption is separate. Stop that run, preserve its artifacts and recheck local state before resuming. For an ambiguous error, record the failure without guessing the cause.

#### Batch handling

For multi-link batches, use the batch helper:

```bash
python skills/youtube-transcript-archive/scripts/archive_youtube_batch.py \
  --archive-root "$ARCHIVE_ROOT" \
  --lang best \
  --fail-fast \
  "$YOUTUBE_URL_1" "$YOUTUBE_URL_2"
```

Use `--fail-fast` to stop at the first blocked input. It exits **before writing the batch index or manifest** in that case. Keep a separate running record of completed, blocked and unattempted inputs so work can resume without replaying successes. Without this flag the batch helper continues after blocked entries.

The batch helper calls the single-video helper for each input, enables metadata-only no-caption handling by default, continues through per-video no-caption cases, validates generated file lists and absence of video/audio media, and writes `batches/<batch-id>.md` plus `batches/<batch-id>.json`. The generated batch index includes one row per video with the canonical `report.md` path and the preferred cleaned transcript path when captions exist. It also pulls already-filled per-video `## Summary` sections into the batch summary when available; placeholder raw-archive summaries are ignored.

Use `--timestamp-zone kst` when the default batch ID/title should use Korean local time instead of UTC. Treat the generated batch Markdown as a results/index skeleton. After extraction, inspect the JSON stdout or batch manifest `needs_summary` list; for every listed caption-backed video, read the per-video transcript, replace the placeholder summary in `report.md` and `reports/<lang>.md`, then sync the batch index/manifest from the per-video reports:

```bash
python skills/youtube-transcript-archive/scripts/archive_youtube_batch.py \
  --sync-from-reports \
  --require-summaries \
  --batch-manifest "$ARCHIVE_ROOT/batches/<batch-id>.json"
```

`--sync-from-reports` rereads per-video `report.md` files by video ID, updates `report_summary`, `summary_status`, `needs_summary`, transcript paths, and validation errors in the batch manifest, and rewrites the Markdown batch index. Use `--require-summaries` before declaring a summarized batch finished so caption-backed reports with placeholder or missing summaries fail validation; metadata-only no-caption reports do not require transcript summaries.

### 3. Write or update the report

The canonical `report.md` must contain:

```md
# YouTube Transcript Archive — <title>

## Metadata
- URL:
- Video ID:
- Title:
- Channel:
- Upload date:
- Duration:
- Language:
- Transcript source:
- Archived at:
- yt-dlp version:

## Processing status
- Status:
- Duplicate policy:
- Files generated or reused:
- Notes:

## Summary
<agent-written concise summary>

## Detailed summary
<agent-written bullets or sections>

## Full transcript
<timestamped or clean transcript>
```

If the helper generated a placeholder report, read the transcript and replace the summary placeholders with a real concise summary before presenting the archive as finished, unless the user asked only for raw archival.

### 4. Validate

Before final response:
- validate the metadata generation selected by `manifest.json` through the shared storage helper, then confirm `subtitles-list.txt`, raw subtitle file, cleaned transcript, and `report.md` exist
- for metadata-only no-caption entries, validate the manifest-selected metadata through the shared storage helper, then confirm `subtitles-list.txt` and `report.md` exist and the stored manifest status is `metadata-only-no-captions`. A later batch may report `reused` for the operation. The stored capture still has `transcript_source: none` and needs no caption summary
- confirm `report.md` identifies source URL, video ID, title, channel, language, transcript source, and archival timestamp
- confirm no video/audio file was downloaded for transcript-only requests
- for completed batches, validate against the generated manifest. Check that `needs_summary` is empty after summary sync, transcript paths exist, metadata-only entries explain the absence of captions and no media files are present
- after `--fail-fast` stops a batch, verify completed captures against their individual manifests. Reconcile the original inputs with the local running record. Mark the batch incomplete and distinguish blocked inputs from those never attempted
- if reusing an existing archive, report that it was reused rather than reprocessed

## Gotchas

- YouTube captions may be manual or automatic; record which source was used.
- A translated track can fail independently of the source captions. Limit alternate tracks to ordinary caption errors. Changing languages cannot resolve a shared access restriction.
- Official YouTube APIs are not sufficient for arbitrary public transcript retrieval; `yt-dlp` is the default practical tool.
- `yt-dlp` can break when YouTube changes behavior; record `yt-dlp --version` in the report.
- Auto-caption VTT often contains repeated karaoke-style fragments; keep raw VTT and also produce deduped readable text.
- Do not infer that a transcript is accurate just because extraction succeeded.
- Do not treat local adapter files as part of this skill's portable contract.

## Final response

Report:
- batch index path when available, plus one row or bullet with title and ID for each completed video
- archive status: created, reused, resumed, refreshed, or blocked
- selected language and transcript source
- canonical per-video `report.md` path
- transcript path for caption-backed videos, usually `transcript/<lang>/clean-deduped.txt`
- metadata-only/no-caption cases stated plainly as `no transcript available because YouTube exposed no captions`
- caption fallback, ambiguity and refresh notes
- total inputs, captures reused, new or refreshed captures, metadata-only results, blocked counts by class and unattempted inputs. Keep capture outcome and caption availability separate to avoid double-counting.
- for each blocked entry, only the video ID (or input position if unresolved), classification and a short redacted reason. Batch errors may include the original input URL and helper diagnostics. Keep raw logs, URL parameters, account details, private paths, cookies and headers out of shared reports. Review generated JSON and Markdown before sharing.
