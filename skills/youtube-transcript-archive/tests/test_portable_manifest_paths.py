"""Exercise caption publication and reuse without a downloader or network."""

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import nullcontext, redirect_stdout
from pathlib import Path, PureWindowsPath
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "archive_youtube_transcript.py"
SPEC = importlib.util.spec_from_file_location("archive_youtube_transcript", SCRIPT)
assert SPEC and SPEC.loader
archive = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(archive)


class PortableManifestPathsTests(unittest.TestCase):
    def test_windows_relative_paths_round_trip(self):
        self.round_trip("compressed", windows=True)

    def test_native_paths_round_trip(self):
        for mode in ("legacy", "dual", "compressed"):
            with self.subTest(mode=mode):
                self.round_trip(mode, windows=False)

    def round_trip(self, mode, *, windows):
        info = {"id": "abc123", "subtitles": {"en": [{"url": "https://example.invalid/en"}]}}

        def downloader(cmd, *, cwd=None):
            if "-J" in cmd:
                return mock.Mock(stdout=json.dumps(info))
            if "--version" in cmd:
                return mock.Mock(stdout="fixture")
            if "--list-subs" in cmd:
                return mock.Mock(stdout="en\n", stderr="")
            self.assertIn("--write-subs", cmd)
            (cwd / "abc123.en.vtt").write_bytes(b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHello\n")

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            video = root / info["id"]
            argv = [str(SCRIPT), info["id"], "--archive-root", str(root), "--lang", "en",
                    "--metadata-storage", mode, "--yt-dlp-bin", sys.executable]
            native_relative = type(video).relative_to

            def windows_relative(path, *other, **kwargs):
                # Only emulate the native path type at the serialization boundary.
                relative = native_relative(path, *other, **kwargs)
                return PureWindowsPath(*relative.parts) if other == (video,) else relative

            with (
                mock.patch.object(type(video), "relative_to", windows_relative) if windows else nullcontext(),
                mock.patch.object(sys, "argv", argv),
                mock.patch.object(archive, "run", side_effect=downloader),
                redirect_stdout(io.StringIO()) as output,
            ):
                self.assertEqual(archive.main(), 0)

            manifest = json.loads(output.getvalue())
            self.assertEqual(manifest, archive.metadata_storage.read_manifest(video))
            self.assertEqual(manifest, archive.resolve_existing_archive(video, "en", metadata_storage_mode=mode))
            self.assertEqual(manifest, archive.resolve_existing_archive(video, "best", metadata_storage_mode=mode))
            files = archive.metadata_storage.validate_manifest_files(video, manifest)
            self.assertEqual([name for name in files if "/" in name], [
                "manifests/en.json",
                "raw/en/abc123.en.vtt",
                "transcript/en/clean.txt",
                "transcript/en/clean-deduped.txt",
                "transcript/en/timestamped.txt",
                "transcript/en/timestamped-deduped.txt",
                "reports/en.md",
            ])
            with self.assertRaises(archive.metadata_storage.MetadataPathError):
                archive.metadata_storage.safe_relative_file(video, r"manifests\en.json")


if __name__ == "__main__":
    unittest.main()
