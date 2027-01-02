import hashlib
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from release_tools import build


class BuildTests(unittest.TestCase):
    def test_checksum_order_and_content(self):
        data = {"b": b"two", "a": b"one"}
        self.assertEqual(build.sums(data).decode().splitlines(),
                         [hashlib.sha256(data[k]).hexdigest() + "  " + k for k in ("a", "b")])

    def test_rejects_untracked_and_traversal(self):
        for name in ("../README.md", "local_agent/.env", "not-a-tracked-file"):
            with self.assertRaises(ValueError):
                build.read_blob("HEAD", name)

    def test_agent_bundle_is_deterministic_and_verified(self):
        first = build.agent_zip("HEAD")
        self.assertEqual(first, build.agent_zip("HEAD"))
        with zipfile.ZipFile(io.BytesIO(first)) as archive:
            files = {n: archive.read(n) for n in archive.namelist()}
            manifest = files.pop("SHA256SUMS")
            self.assertEqual(manifest, build.sums(files))
            self.assertIn("local_agent/__main__.py", files)
            self.assertFalse(any("/tests/" in n or n.endswith(".env") for n in files))

    def test_agent_bundle_has_every_module(self):
        modules = {path.name for path in (ROOT / "local_agent").glob("*.py")}
        self.assertEqual({name for name in build.AGENT_FILES if name.endswith(".py")}, modules)

    def test_existing_output_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "existing"
            target.mkdir()
            marker = target / "keep"
            marker.write_text("keep")
            with self.assertRaises(FileExistsError):
                build.stage("HEAD", target)
            self.assertEqual(marker.read_text(), "keep")


if __name__ == "__main__":
    unittest.main()
