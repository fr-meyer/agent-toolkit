#!/usr/bin/env python3
"""Archive YouTube captions/transcripts without downloading video/audio media."""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, Iterable

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import youtube_metadata_storage as metadata_storage

TIMESTAMP_RE = re.compile(r"^(?P<start>(?:\d{2}:)?\d{2}:\d{2}\.\d{3})\s+-->\s+(?P<end>(?:\d{2}:)?\d{2}:\d{2}\.\d{3})")
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
LANG_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CAPTION_CIRCUIT_MARKERS = {
    "bot_check": ("confirm you’re not a bot", "confirm you're not a bot", "captcha", "unusual traffic"),
    "rate_limited": ("http error 429", "too many requests", "rate limit"),
    "auth_required": (
        "login required",
        "authentication required",
        "sign in to confirm your age",
        "sign in if you have been granted access",
        "sign in if you've been granted access",
    ),
}
CAPTION_CIRCUIT_DIAGNOSTICS = {
    "bot_check": "bot_check; CAPTCHA or sign in to confirm you're not a bot",
    "rate_limited": "rate_limited; HTTP Error 429",
    "auth_required": "auth_required; authentication required",
}


def validate_video_id(video_id: Any) -> str:
    if not isinstance(video_id, str) or not VIDEO_ID_RE.fullmatch(video_id):
        raise metadata_storage.MetadataPathError(f"unsafe YouTube video ID: {video_id!r}")
    return video_id


def validate_language_token(lang: Any) -> str:
    if not isinstance(lang, str) or not LANG_TOKEN_RE.fullmatch(lang):
        raise metadata_storage.MetadataPathError(f"unsafe caption language key: {lang!r}")
    return lang


class YtDlpProcessInterrupted(RuntimeError):
    """Sanitized fatal process state; helper fallbacks must propagate it."""


class YtDlpCircuitBlocked(RuntimeError):
    """A fresh shared source circuit cannot be repaired by another caption track."""

    def __init__(self, failure_class: str, detail: str) -> None:
        self.failure_class = failure_class
        super().__init__(detail)


def run(cmd: list[str], *, capture: bool = True, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            check=True,
            text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
        )
    except subprocess.CalledProcessError as exc:
        if caption_process_interrupted(exc):
            raise YtDlpProcessInterrupted(caption_error_summary(exc)) from None
        circuit_class = caption_circuit_class(exc)
        if circuit_class:
            raise YtDlpCircuitBlocked(circuit_class, caption_error_summary(exc)) from None
        raise


def safe_write(path: Path, text: str) -> None:
    metadata_storage.durable_atomic_write(path, text.encode("utf-8"))


def ensure_real_subdirectories(root: Path, *parts: str) -> Path:
    """Create trusted descendants without accepting a symlinked ancestor."""
    unresolved_root = root.absolute()
    try:
        resolved_root = root.resolve(strict=True)
    except FileNotFoundError as exc:
        raise metadata_storage.MetadataPathError("archive root directory is missing") from exc
    if unresolved_root != resolved_root or not resolved_root.is_dir():
        raise metadata_storage.MetadataPathError("archive root is not a stable real directory")
    current = resolved_root
    for part in parts:
        if (
            not isinstance(part, str)
            or part in {"", ".", ".."}
            or "/" in part
            or "\\" in part
            or "\x00" in part
        ):
            raise metadata_storage.MetadataPathError(f"unsafe archive directory component: {part!r}")
        candidate = current / part
        try:
            candidate.mkdir(mode=0o700)
        except FileExistsError:
            pass
        try:
            value = candidate.lstat()
            resolved = candidate.resolve(strict=True)
        except (FileNotFoundError, OSError) as exc:
            raise metadata_storage.MetadataPathError(
                f"archive directory component is unavailable: {part!r}"
            ) from exc
        if not candidate.is_dir() or candidate.is_symlink() or candidate.absolute() != resolved:
            raise metadata_storage.MetadataPathError(
                f"archive directory component is not a stable real directory: {part!r}"
            )
        current = candidate
    return current


def load_json_from_yt_dlp(yt_dlp: str, url: str) -> dict[str, Any]:
    cp = run([yt_dlp, "--skip-download", "-J", url])
    return json.loads(cp.stdout)


def yt_dlp_version(yt_dlp: str) -> str:
    try:
        return run([yt_dlp, "--version"]).stdout.strip()
    except (YtDlpProcessInterrupted, YtDlpCircuitBlocked):
        raise
    except Exception:
        return "unknown"


CaptionChoice = tuple[str, str, list[dict[str, Any]]]
CaptionDownload = tuple[Path, bytes]
CaptionDownloader = Callable[[str, str], CaptionDownload]


def has_any_captions(info: dict[str, Any]) -> bool:
    subtitles = info.get("subtitles") or {}
    autos = info.get("automatic_captions") or {}
    return any(subtitles.values()) or any(autos.values())


def add_caption_choice(
    out: list[CaptionChoice],
    seen: set[tuple[str, str]],
    lang: str,
    source: str,
    entries: list[dict[str, Any]] | None,
) -> None:
    if entries and (lang, source) not in seen:
        out.append((lang, source, entries))
        seen.add((lang, source))


def caption_candidates(info: dict[str, Any], requested: str) -> list[CaptionChoice]:
    subtitles = info.get("subtitles") or {}
    autos = info.get("automatic_captions") or {}

    def exact(pool: dict[str, Any], key: str) -> tuple[str, list[dict[str, Any]]] | None:
        if key in pool and pool[key]:
            return key, pool[key]
        return None

    def prefix(pool: dict[str, Any], key: str) -> tuple[str, list[dict[str, Any]]] | None:
        base = key.split("-")[0]
        for lang in sorted(pool):
            if lang == base or lang.startswith(base + "-"):
                return lang, pool[lang]
        return None

    if requested and requested != "best":
        for source, pool in (("manual", subtitles), ("automatic", autos)):
            found = exact(pool, requested) or prefix(pool, requested)
            if found:
                return [(found[0], source, found[1])]
        raise SystemExit(f"No captions found for requested language: {requested}")

    candidates: list[CaptionChoice] = []
    seen: set[tuple[str, str]] = set()

    def add_key(key: str, *, allow_prefix: bool = True) -> None:
        for source, pool in (("manual", subtitles), ("automatic", autos)):
            found = exact(pool, key) or (prefix(pool, key) if allow_prefix else None)
            if found:
                add_caption_choice(candidates, seen, found[0], source, found[1])

    source_language = info.get("language")
    source_base = source_language.split("-")[0] if isinstance(source_language, str) and source_language else None
    source_original_preferences = []
    for key in (f"{source_base}-orig" if source_base else None,):
        if key and key not in source_original_preferences:
            source_original_preferences.append(key)

    for key in source_original_preferences:
        add_key(key, allow_prefix=False)

    for source, pool in (("manual", subtitles), ("automatic", autos)):
        for lang in sorted(pool):
            if lang.endswith("-orig"):
                add_caption_choice(candidates, seen, lang, source, pool.get(lang))

    source_plain_preferences = []
    for key in (source_language, source_base):
        if key and key not in source_plain_preferences:
            source_plain_preferences.append(key)

    for key in source_plain_preferences:
        add_key(key)

    preferences = ["en", "fr", "ko"]
    for key in preferences:
        add_key(key)

    for source, pool in (("manual", subtitles), ("automatic", autos)):
        for lang in sorted(pool):
            entries = pool.get(lang) or []
            if entries:
                add_caption_choice(candidates, seen, lang, source, entries)

    if not candidates:
        raise SystemExit("No subtitles or automatic captions found for this video")
    return candidates


def choose_caption(info: dict[str, Any], requested: str) -> CaptionChoice:
    return caption_candidates(info, requested)[0]


def list_subs(yt_dlp: str, url: str) -> str:
    try:
        cp = run([yt_dlp, "--list-subs", url])
        return cp.stdout + (cp.stderr or "")
    except subprocess.CalledProcessError as exc:
        return sanitize_caption_error(caption_exception_detail(exc))


def caption_exception_detail(exc: subprocess.CalledProcessError | RuntimeError) -> str:
    values = [getattr(exc, "stderr", None), getattr(exc, "stdout", None)]
    if not isinstance(exc, subprocess.CalledProcessError):
        values.insert(0, str(exc))
    return "\n".join(value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value) for value in values if value)


def caption_process_interrupted(exc: subprocess.CalledProcessError | RuntimeError) -> bool:
    """Session logoff invalidates every caption candidate in this process."""
    if isinstance(exc, YtDlpProcessInterrupted):
        return True
    if isinstance(exc, subprocess.CalledProcessError) and type(exc.returncode) is int and exc.returncode & 0xFFFFFFFF == 0xC000026B:
        return True
    detail = caption_exception_detail(exc).casefold()
    return bool(re.search(r"(?<![A-Za-z0-9_])(?:0xc000026b|3221226091|-1073741205)(?![A-Za-z0-9_])", detail)) or any(marker in detail for marker in (
        "status_dll_init_failed_logoff", "window station is shutting down",
    ))


def caption_circuit_class(exc: subprocess.CalledProcessError | RuntimeError) -> str | None:
    if isinstance(exc, YtDlpCircuitBlocked):
        return exc.failure_class
    detail = caption_exception_detail(exc).casefold()
    for failure_class, markers in CAPTION_CIRCUIT_MARKERS.items():
        if any(marker in detail for marker in markers):
            return failure_class
    return None


def sanitize_caption_error(detail: str) -> str:
    # Redact complete fields before applying any public diagnostic bound.
    detail = re.sub(r"""(?im)\b(?:authorization|proxy-authorization|set-cookie|cookie)["']?\s*[:=]\s*[^\r\n]+""", "[redacted sensitive header]", detail)
    detail = re.sub(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9_./+=-]+", "[redacted authentication]", detail)
    detail = re.sub(r"(?i)(--(?:password|username|video-password|cookies(?:-from-browser)?|netrc(?:-location|-cmd)?|add-header|proxy))(?:\s+|=)(?:\"[^\"]*\"|'[^']*'|\S+)", r"\1 [redacted]", detail)
    detail = re.sub(r"""(?im)\b([A-Za-z0-9_]*(?:token|secret|password|credential|api[_-]?key)[A-Za-z0-9_]*)(["']?\s*[:=]\s*)[^\r\n]+""", r"\1\2[redacted]", detail)
    detail = re.sub(r"(?i)(https?://)[^\s/@]+:[^\s/@]+@", r"\1[redacted]@", detail)
    detail = re.sub(
        r"""(?i)\b((?:GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS)\s+[^?\s\"'<>]*)\?[^ \t\r\n\"'<>]+(\s+HTTP/\d(?:\.\d)?)""",
        r"\1?[redacted query]\2",
        detail,
    )
    detail = re.sub(
        r"""(?im)\b((?:header:\s*)?location:\s*[^?\s\"'<>]*)\?[^ \t\r\n\"'<>]+""",
        r"\1?[redacted query]",
        detail,
    )
    detail = re.sub(r"(?i)https?://[^\s\"'<>]+", lambda match: match.group(0).split("?")[0].split("#")[0] + ("?[redacted query]" if "?" in match.group(0) else ""), detail)
    detail = re.sub(r"(?:AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,})", "[redacted credential]", detail)
    detail = re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b", "[redacted JWT]", detail)
    return "".join(char for char in detail if ord(char) >= 32 or char in "\n\r\t")


def caption_error_summary(exc: subprocess.CalledProcessError | RuntimeError) -> str:
    captured = caption_exception_detail(exc).strip()
    interrupted = caption_process_interrupted(exc)
    circuit_class = None if interrupted else caption_circuit_class(exc)
    fatal_lines = [line.strip() for line in captured.splitlines() if line.strip().casefold().startswith("error:")]
    priority_lines = [line for line in fatal_lines if (
        caption_process_interrupted(RuntimeError(line)) if interrupted else circuit_class and caption_circuit_class(RuntimeError(line)) == circuit_class
    )]
    detail = " ".join(priority_lines or fatal_lines) if fatal_lines else captured
    if isinstance(exc, subprocess.CalledProcessError):
        status = f"yt-dlp exited with status {exc.returncode}"
    else:
        status = ""
    if interrupted:
        status += " (0xC000026B; STATUS_DLL_INIT_FAILED_LOGOFF)"
    elif circuit_class:
        status += f" ({CAPTION_CIRCUIT_DIAGNOSTICS[circuit_class]})"
    status = status.strip()
    detail = WS_RE.sub(" ", sanitize_caption_error(detail)).strip()
    prefix = status + (": " if detail and status else "")
    available = 500 - len(prefix)
    if len(detail) > available:
        # Root process/circuit evidence remains in the closed prefix. Keep the
        # diagnostic tail so a late fatal error survives long wrapper output.
        detail = "..." + detail[-(available - 3):] if interrupted or circuit_class else detail[:available - 3].rstrip() + "..."
    return prefix + detail


def download_caption_vtt(
    yt_dlp: str,
    url: str,
    video_id: str,
    lang: str,
    source: str,
    video_dir: Path,
) -> CaptionDownload:
    video_id = validate_video_id(video_id)
    lang = validate_language_token(lang)
    with tempfile.TemporaryDirectory(prefix="youtube-transcript-") as tmp_s:
        tmp = Path(tmp_s)
        cmd = [
            yt_dlp,
            "--skip-download",
            "--sub-langs",
            lang,
            "--sub-format",
            "vtt/best",
            "-o",
            f"{video_id}.%(ext)s",
        ]
        cmd.append("--write-subs" if source == "manual" else "--write-auto-subs")
        cmd.append(url)
        run(cmd, cwd=tmp)
        candidates = sorted(tmp.glob(f"{video_id}*.vtt"))
        if not candidates:
            produced = sorted(path.name for path in tmp.glob(f"{video_id}*") if path.is_file())
            detail = f"; produced unsupported files: {', '.join(produced)}" if produced else ""
            raise RuntimeError(f"yt-dlp did not produce WebVTT subtitles for language {lang}{detail}")
        raw_parent = ensure_real_subdirectories(video_dir, "raw", lang)
        raw_vtt = raw_parent / f"{video_id}.{lang}.vtt"
        caption_bytes = metadata_storage.read_regular_bytes(
            candidates[0],
            max_bytes=64 * 1024 * 1024,
        )
        _clean_lines, cues = parse_vtt_bytes(caption_bytes)
        if not cues:
            raise RuntimeError(f"WebVTT subtitles for language {lang} contain no cues")
        metadata_storage.durable_atomic_write(raw_vtt, caption_bytes)
        return raw_vtt, caption_bytes


def select_caption_vtt(
    choices: list[CaptionChoice],
    requested: str,
    no_caption_fallback: bool,
    download: CaptionDownloader,
) -> tuple[str, str, Path, bytes, list[str]]:
    attempt_errors: list[str] = []
    for lang, source, _entries in choices:
        try:
            raw_vtt, caption_bytes = download(lang, source)
            return lang, source, raw_vtt, caption_bytes, attempt_errors
        except (subprocess.CalledProcessError, RuntimeError) as exc:
            summary = caption_error_summary(exc)
            attempt_errors.append(f"{lang} ({source}): {summary}")
            if caption_process_interrupted(exc):
                # Session shutdown invalidates every candidate; retain only
                # the sanitized root diagnostic in the public traceback.
                raise YtDlpProcessInterrupted(f"Caption download interrupted for {lang} ({source}): {summary}") from None
            circuit_class = caption_circuit_class(exc)
            if circuit_class:
                raise YtDlpCircuitBlocked(circuit_class, f"Caption download stopped for {lang} ({source}): {summary}") from None
            if requested != "best" or no_caption_fallback:
                raise RuntimeError(f"Caption download failed for {lang} ({source}): {summary}") from None

    details = "\n".join(f"- {error}" for error in attempt_errors)
    raise RuntimeError(f"Caption download failed for all selected caption candidates:\n{details}")


def clean_text(text: str) -> str:
    text = html.unescape(text)
    text = TAG_RE.sub("", text)
    text = text.replace("&nbsp;", " ")
    text = WS_RE.sub(" ", text).strip()
    return text


def parse_vtt_bytes(raw_vtt: bytes) -> tuple[list[str], list[tuple[str, str]]]:
    """Return cleaned WebVTT cues and their original start timestamps, with or without hours."""
    blocks: list[tuple[str, list[str]]] = []
    current_start: str | None = None
    current_lines: list[str] = []

    def flush() -> None:
        nonlocal current_start, current_lines
        if current_start and current_lines:
            joined = clean_text(" ".join(current_lines))
            if joined:
                blocks.append((current_start, [joined]))
        current_start = None
        current_lines = []

    for raw in raw_vtt.decode("utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line:
            flush()
            continue
        if line.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")):
            continue
        m = TIMESTAMP_RE.match(line)
        if m:
            flush()
            current_start = m.group("start")
            continue
        if current_start:
            current_lines.append(line)
    flush()

    clean_lines = [text for _, lines in blocks for text in lines]
    timestamped = [(ts, text) for ts, lines in blocks for text in lines]
    return clean_lines, timestamped


def parse_vtt(vtt_path: Path) -> tuple[list[str], list[tuple[str, str]]]:
    raw_vtt = metadata_storage.read_regular_bytes(vtt_path, max_bytes=64 * 1024 * 1024)
    return parse_vtt_bytes(raw_vtt)


def dedupe_consecutive(items: Iterable[Any]) -> list[Any]:
    out: list[Any] = []
    sentinel = object()
    prev: Any = sentinel
    for item in items:
        if item != prev:
            out.append(item)
        prev = item
    return out


def word_key(word: str) -> str:
    return re.sub(r"^\W+|\W+$", "", word.casefold())


def deoverlap_caption_stream(items: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Collapse YouTube karaoke-style repeated fragments into new text only.

    Auto-caption VTT often emits overlapping cues: phrase A, then phrase A+B,
    then phrase B+C. This keeps only the non-overlapping suffix from each cue.
    """
    out: list[tuple[str, str]] = []
    accumulated_keys: list[str] = []
    for ts, text in items:
        words = text.split()
        keys = [word_key(w) for w in words]
        if not any(keys):
            continue
        max_overlap = 0
        max_possible = min(len(accumulated_keys), len(keys))
        for k in range(max_possible, 0, -1):
            if accumulated_keys[-k:] == keys[:k]:
                max_overlap = k
                break
        new_words = words[max_overlap:]
        new_keys = keys[max_overlap:]
        if not any(new_keys):
            continue
        accumulated_keys.extend(new_keys)
        out.append((ts, " ".join(new_words)))
    return out


def duration_text(seconds: Any) -> str:
    if not isinstance(seconds, (int, float)):
        return "unknown"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def validate_archive_artifacts(
    video_dir: Path,
    manifest: dict[str, Any],
    *,
    include_canonical_manifest: bool,
) -> None:
    """Validate every currently publishable artifact and the selected metadata."""
    candidate = manifest
    if not include_canonical_manifest:
        candidate = dict(manifest)
        files = manifest.get("files")
        if isinstance(files, list):
            candidate["files"] = [relative for relative in files if relative != "manifest.json"]
    metadata_storage.validate_manifest_files(video_dir, candidate)
    metadata_storage.read_metadata_json(video_dir, manifest)


def commit_canonical_manifest(
    video_dir: Path,
    manifest: dict[str, Any],
    metadata_descriptor: dict[str, Any] | None,
) -> bytes:
    """Validate artifacts, publish the canonical manifest, then verify it and its files."""
    serialized = metadata_storage.manifest_bytes(manifest)
    validate_archive_artifacts(video_dir, manifest, include_canonical_manifest=False)
    if metadata_descriptor is not None:
        metadata_storage.commit_manifest(video_dir, manifest)
    else:
        metadata_storage.durable_atomic_write(video_dir / "manifest.json", serialized)

    canonical_path = video_dir / "manifest.json"
    committed_raw = metadata_storage.read_regular_bytes(canonical_path, max_bytes=4 * 1024 * 1024)
    if committed_raw != serialized:
        raise metadata_storage.MetadataIntegrityError("committed canonical manifest readback mismatch")
    committed = metadata_storage.read_manifest(video_dir)
    validate_archive_artifacts(video_dir, committed, include_canonical_manifest=True)
    if metadata_storage.read_regular_bytes(canonical_path, max_bytes=4 * 1024 * 1024) != serialized:
        raise metadata_storage.MetadataIntegrityError("canonical manifest changed during publication validation")
    return serialized


def commit_archive_manifests(
    video_dir: Path,
    language_manifest: Path,
    manifest: dict[str, Any],
    metadata_descriptor: dict[str, Any] | None,
) -> None:
    """Publish a language alias, canonical marker, then durable language completion."""
    _mark_current_language_complete(video_dir)
    serialized = metadata_storage.manifest_bytes(manifest)
    metadata_storage.durable_atomic_write(language_manifest, serialized)
    if metadata_storage.read_regular_bytes(language_manifest, max_bytes=4 * 1024 * 1024) != serialized:
        raise metadata_storage.MetadataIntegrityError("language manifest readback mismatch")
    commit_canonical_manifest(video_dir, manifest, metadata_descriptor)
    if metadata_storage.read_regular_bytes(language_manifest, max_bytes=4 * 1024 * 1024) != serialized:
        raise metadata_storage.MetadataIntegrityError("language manifest changed during publication validation")
    marker_path = language_completion_marker_path(language_manifest)
    marker_bytes = language_completion_marker_bytes(serialized)
    metadata_storage.durable_atomic_write(marker_path, marker_bytes)
    if metadata_storage.read_regular_bytes(marker_path, max_bytes=128) != marker_bytes:
        raise metadata_storage.MetadataIntegrityError("language completion marker readback mismatch")


def language_completion_marker_path(language_manifest: Path) -> Path:
    return language_manifest.with_suffix(".complete")


def language_completion_marker_bytes(serialized_manifest: bytes) -> bytes:
    return f"{metadata_storage.sha256_bytes(serialized_manifest)}\n".encode("ascii")


def _mark_current_language_complete(video_dir: Path) -> None:
    """Backfill a marker while the current canonical manifest still proves completion."""
    canonical_path = video_dir / "manifest.json"
    if not canonical_path.exists():
        return
    try:
        canonical_raw = metadata_storage.read_regular_bytes(canonical_path, max_bytes=4 * 1024 * 1024)
        canonical = json.loads(canonical_raw.decode("utf-8"))
        if not isinstance(canonical, dict):
            return
        language = canonical.get("language")
        if not isinstance(language, str):
            return
        alias_name = validate_language_token(language)
        alias_path = video_dir / "manifests" / f"{alias_name}.json"
        if f"manifests/{alias_name}.json" not in canonical.get("files", []):
            return
        alias_raw = metadata_storage.read_regular_bytes(alias_path, max_bytes=4 * 1024 * 1024)
        if alias_raw != canonical_raw:
            return
        metadata_storage.validate_manifest_files(video_dir, canonical)
        metadata_storage.read_metadata_json(video_dir, canonical)
        metadata_storage.durable_atomic_write(
            language_completion_marker_path(alias_path),
            language_completion_marker_bytes(alias_raw),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, metadata_storage.MetadataStorageError):
        return


def manifest_path_for(video_dir: Path, lang: str | None) -> Path:
    if lang and lang != "best":
        return video_dir / "manifests" / f"{validate_language_token(lang)}.json"
    return video_dir / "manifest.json"


def resolve_existing_archive(
    video_dir: Path,
    requested_lang: str,
    *,
    metadata_storage_mode: str = "compressed",
) -> dict[str, Any] | None:
    manifest_path = manifest_path_for(video_dir, requested_lang)
    canonical_path = video_dir / "manifest.json"
    if not manifest_path.exists():
        return None
    try:
        raw_manifest = metadata_storage.read_regular_bytes(manifest_path, max_bytes=4 * 1024 * 1024)
        if manifest_path != canonical_path:
            if not canonical_path.exists():
                return None
            canonical_raw = metadata_storage.read_regular_bytes(canonical_path, max_bytes=4 * 1024 * 1024)
            marker_path = language_completion_marker_path(manifest_path)
            if marker_path.exists():
                marker_raw = metadata_storage.read_regular_bytes(marker_path, max_bytes=128)
                if marker_raw != language_completion_marker_bytes(raw_manifest):
                    return None
            elif canonical_raw != raw_manifest:
                return None
        manifest = json.loads(raw_manifest.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(manifest, dict):
        return None

    existing_lang = manifest.get("language")
    if requested_lang != "best" and existing_lang != requested_lang:
        return None
    if requested_lang == "best" and isinstance(existing_lang, str):
        try:
            alias_name = validate_language_token(existing_lang)
        except metadata_storage.MetadataPathError:
            return None
        alias_relative = f"manifests/{alias_name}.json"
        if alias_relative in manifest.get("files", []):
            alias_path = video_dir / alias_relative
            if not alias_path.exists():
                return None
            alias_raw = metadata_storage.read_regular_bytes(alias_path, max_bytes=4 * 1024 * 1024)
            if alias_raw != raw_manifest:
                return None
    if metadata_storage_mode in {"dual", "compressed"}:
        descriptor = manifest.get("metadata_storage")
        if descriptor is not None and (
            not isinstance(descriptor, dict) or descriptor.get("state") not in {"dual", "compressed"}
        ):
            return None

    declared_storage = manifest.get("metadata_storage") is not None
    try:
        metadata_storage.validate_manifest_files(video_dir, manifest)
        metadata_storage.read_metadata_json(video_dir, manifest)
        if "metadata.json" in manifest.get("files", []):
            validated_optional_plaintext_metadata_files(video_dir)
    except metadata_storage.MetadataStorageError:
        if declared_storage:
            raise
        return None
    return manifest


def report_markdown(meta: dict[str, Any], manifest: dict[str, Any], summary: str | None, transcript: str) -> str:
    title = meta.get("title") or meta.get("id") or "Untitled video"
    summary_block = summary.strip() if summary else "Raw transcript archival is complete. Summary not yet written; read the transcript and replace this section when a summarized report is requested."
    detailed_block = "Detailed summary pending. Add bullet points or section-level notes after reading the transcript." if not summary else "See summary above; expand with detailed bullets if needed."
    files = "\n".join(f"- `{p}`" for p in manifest.get("files", []))
    return f"""# YouTube Transcript Archive — {title}

## Metadata
- URL: {meta.get('webpage_url') or meta.get('original_url') or ''}
- Video ID: {meta.get('id') or ''}
- Title: {title}
- Channel: {meta.get('channel') or meta.get('uploader') or 'unknown'}
- Upload date: {meta.get('upload_date') or 'unknown'}
- Duration: {duration_text(meta.get('duration'))}
- Language: {manifest.get('language') or 'unknown'}
- Transcript source: {manifest.get('transcript_source') or 'unknown'}
- Archived at: {manifest.get('archived_at') or ''}
- yt-dlp version: {manifest.get('yt_dlp_version') or 'unknown'}

## Processing status
- Status: {manifest.get('status') or 'unknown'}
- Duplicate policy: {manifest.get('duplicate_policy') or 'unknown'}
- Files generated or reused:
{files}
- Notes: {manifest.get('notes') or 'none'}

## Summary
{summary_block}

## Detailed summary
{detailed_block}

## Full transcript
{transcript}
"""


def metadata_only_report_markdown(meta: dict[str, Any], manifest: dict[str, Any]) -> str:
    title = meta.get("title") or meta.get("id") or "Untitled video"
    files = "\n".join(f"- `{p}`" for p in manifest.get("files", []))
    return f"""# YouTube Transcript Archive — {title}

## Metadata
- URL: {manifest.get('url') or meta.get('webpage_url') or meta.get('original_url') or ''}
- Video ID: {meta.get('id') or ''}
- Title: {title}
- Channel: {meta.get('channel') or meta.get('uploader') or 'unknown'}
- Upload date: {meta.get('upload_date') or 'unknown'}
- Duration: {duration_text(meta.get('duration'))}
- Language: {manifest.get('language') or 'unknown'}
- Transcript source: none
- Archived at: {manifest.get('archived_at') or ''}
- yt-dlp version: {manifest.get('yt_dlp_version') or 'unknown'}

## Processing status
- Status: {manifest.get('status') or 'metadata-only-no-captions'}
- Duplicate policy: {manifest.get('duplicate_policy') or 'unknown'}
- Files generated or reused:
{files}
- Notes: no subtitles or automatic captions exposed by YouTube; video/audio media not downloaded

## Summary
Metadata-only archive. YouTube exposed no manual subtitles or automatic captions for this video, so no transcript-based summary is available.

## Detailed summary
- Title: {title}
- Channel: {meta.get('channel') or meta.get('uploader') or 'unknown'}
- This entry is retained as provenance for the shared link, but it should not be treated as a transcript archive.

## Full transcript
No transcript available.
"""


def write_base_artifacts(
    video_dir: Path,
    info: dict[str, Any],
    subtitles_list: str,
    *,
    refresh: bool,
    metadata_storage_mode: str,
) -> dict[str, Any] | None:
    video_dir = ensure_real_subdirectories(video_dir.parent, video_dir.name)
    subtitles_path = video_dir / "subtitles-list.txt"
    retained_subtitles = not refresh and (subtitles_path.exists() or subtitles_path.is_symlink())
    if retained_subtitles:
        metadata_storage.read_regular_bytes(subtitles_path, max_bytes=16 * 1024 * 1024)
    requested_raw = json.dumps(info, indent=2, ensure_ascii=False, sort_keys=True).encode("utf-8")
    existing_manifest: dict[str, Any] | None = None
    canonical_manifest = video_dir / "manifest.json"
    if canonical_manifest.exists() or canonical_manifest.is_symlink():
        existing_manifest = metadata_storage.read_manifest(video_dir)
    existing_storage = existing_manifest.get("metadata_storage") if existing_manifest else None
    if existing_storage is not None:
        if metadata_storage_mode == "legacy":
            raise metadata_storage.MetadataIntegrityError(
                "refusing to downgrade an existing compressed archive through the legacy writer"
            )
        existing_raw = metadata_storage.read_metadata_bytes(video_dir, existing_manifest)
        if metadata_storage_mode == "dual" and existing_raw != requested_raw:
            raise metadata_storage.MetadataIntegrityError(
                "refusing non-atomic dual refresh/reuse with changed metadata bytes"
            )
        if metadata_storage_mode == "dual":
            raw = metadata_storage.write_plaintext_metadata(video_dir, requested_raw, replace=False)
        else:
            raw = requested_raw
            metadata_storage.parse_metadata_json(raw)
    elif existing_manifest is not None and metadata_storage_mode == "legacy":
        existing_raw = metadata_storage.read_metadata_bytes(video_dir, existing_manifest)
        if existing_raw != requested_raw:
            raise metadata_storage.MetadataIntegrityError(
                "refusing non-atomic legacy refresh with changed metadata bytes"
            )
        raw = metadata_storage.write_plaintext_metadata(video_dir, requested_raw, replace=False)
    elif existing_manifest is not None and metadata_storage_mode == "dual":
        # G2 can opt an unchanged legacy archive into dual storage, but changed
        # legacy metadata needs the separate migration lane: replacing the
        # plaintext before the manifest switch would violate manifest-last
        # atomicity if the process stopped between those steps.
        existing_raw = metadata_storage.read_metadata_bytes(video_dir, existing_manifest)
        if existing_raw != requested_raw:
            raise metadata_storage.MetadataIntegrityError(
                "refusing non-atomic legacy-to-dual refresh with changed metadata bytes"
            )
        raw = metadata_storage.write_plaintext_metadata(video_dir, requested_raw, replace=False)
    elif existing_manifest is not None and metadata_storage_mode == "compressed":
        # A compressed-canonical commit may preserve a legacy plaintext file as
        # rollback evidence while selecting fresh compressed bytes atomically in
        # the manifest. Prove that rollback evidence is still readable and valid
        # before preparing any replacement generation; the plaintext is never
        # replaced here.
        metadata_storage.read_metadata_json(video_dir, existing_manifest)
        raw = requested_raw
        metadata_storage.parse_metadata_json(raw)
    else:
        plaintext = video_dir / "metadata.json"
        if plaintext.exists() or plaintext.is_symlink():
            existing_raw = metadata_storage.read_regular_bytes(
                plaintext,
                max_bytes=metadata_storage.DEFAULT_MAX_RAW_BYTES,
            )
            metadata_storage.parse_metadata_json(existing_raw)
            if existing_raw != requested_raw:
                raise metadata_storage.MetadataIntegrityError(
                    "refusing orphaned plaintext metadata mismatch without a canonical manifest"
                )
            if metadata_storage_mode == "compressed":
                raw = requested_raw
            else:
                raw = metadata_storage.write_plaintext_metadata(video_dir, requested_raw, replace=False)
        else:
            if metadata_storage_mode == "compressed":
                raw = requested_raw
                metadata_storage.parse_metadata_json(raw)
            else:
                raw = metadata_storage.write_plaintext_metadata(video_dir, requested_raw, replace=refresh)
    if raw != requested_raw:
        raise metadata_storage.MetadataIntegrityError(
            "metadata bytes changed during non-replacing archive creation"
        )
    if not retained_subtitles:
        safe_write(subtitles_path, subtitles_list)
    if metadata_storage_mode == "legacy":
        return None
    if metadata_storage_mode == "dual":
        return metadata_storage.prepare_dual_generation(video_dir, raw)
    return metadata_storage.prepare_compressed_generation(video_dir, raw)


def write_metadata_only_archive(
    video_dir: Path,
    info: dict[str, Any],
    *,
    yt_dlp_version_text: str,
    duplicate_policy: str,
    metadata_descriptor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    video_id = info.get("id") or video_dir.name
    plaintext_metadata_files = validated_optional_plaintext_metadata_files(video_dir)
    manifest = {
        "status": "metadata-only-no-captions",
        "duplicate_policy": duplicate_policy,
        "video_id": video_id,
        "url": info.get("webpage_url") or info.get("original_url") or "",
        "title": info.get("title"),
        "channel": info.get("channel") or info.get("uploader"),
        "language": info.get("language") or "unknown",
        "transcript_source": "none",
        "archived_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "yt_dlp_version": yt_dlp_version_text,
        "files": [
            "manifest.json",
            *plaintext_metadata_files,
            "subtitles-list.txt",
            "report.md",
        ],
        "notes": "metadata-only archive; no subtitles or automatic captions exposed by YouTube; video/audio media not downloaded",
    }
    if metadata_descriptor is not None:
        manifest = metadata_storage.prepare_manifest_with_storage(manifest, metadata_descriptor)
    safe_write(video_dir / "report.md", metadata_only_report_markdown(info, manifest))
    commit_canonical_manifest(video_dir, manifest, metadata_descriptor)
    return manifest


def validated_optional_plaintext_metadata_files(video_dir: Path) -> list[str]:
    """Return the rollback twin only after stable no-follow validation."""
    plaintext = video_dir / "metadata.json"
    if not (plaintext.exists() or plaintext.is_symlink()):
        return []
    raw = metadata_storage.read_regular_bytes(
        plaintext,
        max_bytes=metadata_storage.DEFAULT_MAX_RAW_BYTES,
    )
    metadata_storage.parse_metadata_json(raw)
    return ["metadata.json"]


def archive_resolved_video(
    args: argparse.Namespace,
    yt_dlp: str,
    info: dict[str, Any],
    video_id: str,
    video_dir: Path,
) -> int:
    subtitles_text: str | None = None
    metadata_descriptor: dict[str, Any] | None = None

    def ensure_base_artifacts() -> None:
        nonlocal subtitles_text, metadata_descriptor
        if subtitles_text is None:
            subtitles_text = list_subs(yt_dlp, args.url)
        metadata_descriptor = write_base_artifacts(
            video_dir,
            info,
            subtitles_text,
            refresh=args.refresh,
            metadata_storage_mode=args.metadata_storage,
        )

    try:
        choices = caption_candidates(info, args.lang)
    except SystemExit:
        if args.metadata_only_on_no_captions and not has_any_captions(info):
            ensure_base_artifacts()
            manifest = write_metadata_only_archive(
                video_dir,
                info,
                yt_dlp_version_text=yt_dlp_version(yt_dlp),
                duplicate_policy="refresh" if args.refresh else "reuse-existing-complete-archive",
                metadata_descriptor=metadata_descriptor,
            )
            print(json.dumps(manifest, indent=2, ensure_ascii=False))
            return 0
        raise
    if args.lang == "best":
        max_candidates = max(1, args.max_caption_candidates)
        choices = choices[:max_candidates]

    if args.lang == "best" and not args.refresh:
        for candidate_lang, _candidate_source, _entries in choices:
            existing = resolve_existing_archive(
                video_dir,
                candidate_lang,
                metadata_storage_mode=args.metadata_storage,
            )
            if existing:
                existing["status"] = "reused"
                existing["notes"] = "complete existing archive reused after resolving best language; use --refresh to reprocess"
                print(json.dumps(existing, indent=2, ensure_ascii=False))
                return 0

    ensure_base_artifacts()
    plaintext_metadata_files = validated_optional_plaintext_metadata_files(video_dir)

    def download_selected(candidate_lang: str, candidate_source: str) -> CaptionDownload:
        return download_caption_vtt(yt_dlp, args.url, video_id, candidate_lang, candidate_source, video_dir)

    try:
        lang, source, raw_vtt, caption_bytes, attempt_errors = select_caption_vtt(
            choices,
            args.lang,
            args.no_caption_fallback,
            download_selected,
        )
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc

    transcript_dir = ensure_real_subdirectories(video_dir, "transcript", lang)
    reports_dir = ensure_real_subdirectories(video_dir, "reports")
    manifests_dir = ensure_real_subdirectories(video_dir, "manifests")

    clean_lines, timestamped = parse_vtt_bytes(caption_bytes)
    timestamped_deduped = deoverlap_caption_stream(dedupe_consecutive(timestamped))
    clean_deduped = [text for _, text in timestamped_deduped]

    safe_write(transcript_dir / "clean.txt", "\n".join(clean_lines).strip() + "\n")
    safe_write(transcript_dir / "clean-deduped.txt", "\n".join(clean_deduped).strip() + "\n")
    safe_write(transcript_dir / "timestamped.txt", "\n".join(f"[{ts}] {text}" for ts, text in timestamped).strip() + "\n")
    safe_write(transcript_dir / "timestamped-deduped.txt", "\n".join(f"[{ts}] {text}" for ts, text in timestamped_deduped).strip() + "\n")

    lang_manifest = manifests_dir / f"{lang}.json"
    lang_report = reports_dir / f"{lang}.md"
    rel_files = [
        "manifest.json",
        *plaintext_metadata_files,
        "subtitles-list.txt",
        lang_manifest.relative_to(video_dir).as_posix(),
        raw_vtt.relative_to(video_dir).as_posix(),
        (transcript_dir / "clean.txt").relative_to(video_dir).as_posix(),
        (transcript_dir / "clean-deduped.txt").relative_to(video_dir).as_posix(),
        (transcript_dir / "timestamped.txt").relative_to(video_dir).as_posix(),
        (transcript_dir / "timestamped-deduped.txt").relative_to(video_dir).as_posix(),
        lang_report.relative_to(video_dir).as_posix(),
        "report.md",
    ]
    manifest = {
        "status": "refreshed" if args.refresh else "created",
        "duplicate_policy": "refresh" if args.refresh else "reuse-existing-complete-archive",
        "video_id": video_id,
        "url": info.get("webpage_url") or args.url,
        "title": info.get("title"),
        "channel": info.get("channel") or info.get("uploader"),
        "language": lang,
        "transcript_source": source,
        "archived_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "yt_dlp_version": yt_dlp_version(yt_dlp),
        "files": rel_files,
        "notes": "caption-only archive; video/audio media not downloaded",
    }
    if attempt_errors:
        manifest["notes"] += f"; selected {lang} after caption download fallback"
        manifest["caption_fallback_errors"] = attempt_errors
    if metadata_descriptor is not None:
        manifest = metadata_storage.prepare_manifest_with_storage(manifest, metadata_descriptor)
    summary = Path(args.summary_file).read_text(encoding="utf-8") if args.summary_file else None
    report = report_markdown(info, manifest, summary, "\n".join(f"[{ts}] {text}" for ts, text in timestamped_deduped))
    safe_write(lang_report, report)
    safe_write(video_dir / "report.md", report)
    commit_archive_manifests(video_dir, lang_manifest, manifest, metadata_descriptor)

    print(json.dumps(manifest, indent=2, ensure_ascii=False))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="YouTube URL or video ID")
    parser.add_argument("--archive-root", required=True, help="Trusted archive root directory")
    parser.add_argument("--lang", default="best", help="Caption language preference, e.g. en, fr, fr-orig, or best")
    parser.add_argument("--refresh", action="store_true", help="Refresh an existing complete archive in place")
    parser.add_argument("--yt-dlp-bin", default=os.environ.get("YT_DLP", "yt-dlp"), help="yt-dlp binary path")
    parser.add_argument("--summary-file", help="Optional Markdown summary to inject into report.md")
    parser.add_argument(
        "--no-caption-fallback",
        action="store_true",
        help="Do not retry alternate caption tracks when --lang best selects a track that yt-dlp cannot download",
    )
    parser.add_argument(
        "--max-caption-candidates",
        type=int,
        default=12,
        help="Maximum best-mode caption tracks to try before failing; ignored for explicit --lang values",
    )
    parser.add_argument(
        "--metadata-only-on-no-captions",
        action="store_true",
        help="Create a metadata-only archive instead of failing when YouTube exposes no captions",
    )
    parser.add_argument(
        "--metadata-storage",
        choices=["legacy", "dual", "compressed"],
        default="compressed",
        help="Metadata storage mode. compressed is the canonical deterministic-gzip default and never removes an existing plaintext rollback twin.",
    )
    # The canonical queue owns the writer lock and projection refresh. Accept
    # its explicit carrier context so this sibling script can be deployed as a
    # drop-in helper without loading or mutating those coordinator resources.
    parser.add_argument("--state-root", help="Coordinator-owned state root; accepted for queue compatibility")
    parser.add_argument("--projection-root", help="Coordinator-owned projection root; accepted for queue compatibility")
    parser.add_argument("--storage-module", help="Coordinator storage module path; accepted for queue compatibility")
    parser.add_argument("--writer-lock-held", action="store_true", help="Asserted by the coordinator-held writer lock")
    args = parser.parse_args()

    yt_dlp = shutil.which(args.yt_dlp_bin) or args.yt_dlp_bin
    if not shutil.which(yt_dlp) and not Path(yt_dlp).exists():
        raise SystemExit(f"yt-dlp binary not found: {args.yt_dlp_bin}")

    archive_root = Path(args.archive_root).expanduser().resolve()
    archive_root.mkdir(parents=True, exist_ok=True)

    info = load_json_from_yt_dlp(yt_dlp, args.url)
    video_id = info.get("id")
    if not video_id:
        raise SystemExit("Could not resolve YouTube video ID")
    video_id = validate_video_id(video_id)

    video_dir = archive_root / video_id
    video_dir.mkdir(parents=False, exist_ok=True)
    with metadata_storage.writer_lock(video_dir):
        if not args.refresh:
            existing = resolve_existing_archive(
                video_dir,
                args.lang,
                metadata_storage_mode=args.metadata_storage,
            )
            if existing:
                existing["status"] = "reused"
                existing["notes"] = "complete existing archive reused; use --refresh to reprocess"
                print(json.dumps(existing, indent=2, ensure_ascii=False))
                return 0
        return archive_resolved_video(args, yt_dlp, info, video_id, video_dir)


if __name__ == "__main__":
    raise SystemExit(main())
