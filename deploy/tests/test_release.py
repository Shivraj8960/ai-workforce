"""Run with python -m unittest discover -s deploy/tests on the release builder."""

import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

from deploy import release


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_rejects_invalid_archive_before_install(self):
        path = self.root / "bad.tar.gz"
        with tarfile.open(path, "w:gz") as tar:
            info = tarfile.TarInfo("backend/../../escape.py")
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
        with self.assertRaisesRegex(ValueError, "digest"):
            release.unpack(path, "0" * 64)
        with self.assertRaisesRegex(ValueError, "entry"):
            release.unpack(path, release.digest(path))

    def test_manifest_tampering_and_exclusions(self):
        for path in ("frontend/.env.js", "backend/venv/bin/thing.py", "frontend/test_app_api.test.mjs",
                     "backend/test_identity.py", "backend/production.db", "deploy/nex-ai.env"):
            self.assertFalse(release.allowed(path))
        files = {name: b"data" for name in release.REQUIRED}
        files["SHA256SUMS"] = release.manifest(files)
        files["frontend/index.html"] = b"modified"
        archive = self.root / "bad.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        with self.assertRaisesRegex(ValueError, "manifest"):
            release.unpack(archive, release.digest(archive))

    def test_browser_pin_ignores_only_path_registration(self):
        browser = release.BROWSERS + "chromium-1255/chrome-linux64/chrome"
        files = {browser: "original", release.BROWSERS + ".links/installed": "/one"}
        pinned = release.browser_digest(files)
        files[release.BROWSERS + ".links/installed"] = "/two"
        self.assertEqual(release.browser_digest(files), pinned)
        files[browser] = "tampered"
        self.assertNotEqual(release.browser_digest(files), pinned)
        self.assertNotEqual(release.browser_digest({}), pinned)

    def test_two_way_switch_failed_readiness_and_stale_operator(self):
        old, new = "a" * 40, "b" * 40
        root = self.root
        for commit in (old, new):
            directory = root / "releases" / commit
            directory.mkdir(parents=True)
            directory.chmod(0o755)
            (directory / "VERSION").write_text(commit)
            for name in ("backend", "frontend"):
                (directory / name).mkdir()
                (directory / name / "content").write_text(commit)
            (directory / ".installed.json").write_text(json.dumps({
                "archive": hashlib.sha256(commit.encode()).hexdigest(),
                "files": release.inventory(directory),
            }))

        def active():
            return [(root / "current" / part / "content").read_text()
                    for part in ("backend", "frontend")]

        events = []

        class Unhealthy:
            @staticmethod
            def stop():
                events.append("stop")

            @staticmethod
            def start():
                events.append(active())
                if active()[0] == new:
                    raise RuntimeError("Readiness failed")

        release.select(root, old, "none")
        with self.assertRaisesRegex(RuntimeError, "Readiness"):
            release.select(root, new, old, Unhealthy)
        self.assertEqual(events, ["stop", [new, new], "stop", [old, old]])
        release.select(root, new, old)
        with self.assertRaisesRegex(ValueError, "expect"):
            release.select(root, old, old)
        self.assertEqual(active(), [new, new])
        release.select(root, old, new)
        (root / "releases" / new / "backend/content").write_text("changed")
        with self.assertRaisesRegex(ValueError, "checksum"):
            release.select(root, new, old)
        self.assertEqual(active(), [old, old])
