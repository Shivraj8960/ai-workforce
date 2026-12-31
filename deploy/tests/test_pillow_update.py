import importlib.util
from pathlib import Path
import unittest

path = Path(__file__).resolve().parents[1] / "prepare_pillow_update.py"
spec = importlib.util.spec_from_file_location("prepare_pillow_update", path)
update = importlib.util.module_from_spec(spec)
spec.loader.exec_module(update)


class PillowUpdateTests(unittest.TestCase):
    def test_requires_official_version_and_compatible_wheel(self):
        digest = "a" * 64
        wheel = {"filename": "pillow-13.1.0-cp313-cp313-manylinux_2_28_x86_64.whl",
                 "packagetype": "bdist_wheel", "digests": {"sha256": digest}}
        self.assertEqual(update.wheel_hashes({"info": {"version": "13.1.0"}, "urls": [wheel]}), {digest})
        self.assertFalse(update.wheel_hashes({"info": {"version": "13.0.0"}, "urls": [wheel]}))
        self.assertFalse(update.wheel_hashes({"info": {"version": "13.1.0"}, "urls": [{**wheel, "yanked": True}]}))
        self.assertFalse(update.wheel_hashes({"info": {"version": "13.1.0"}, "urls": [{**wheel, "filename": "wrong.whl"}]}))

    def test_lock_comparison_ignores_only_pillow(self):
        first = "a==1\npillow==13.0.0 \\\n    --hash=sha256:aaa\nz==2\n"
        second = "a==1\npillow==13.1.0 \\\n    --hash=sha256:bbb\nz==2\n"
        self.assertEqual(update.without_pillow(first), update.without_pillow(second))
        self.assertNotEqual(update.without_pillow(first), update.without_pillow(second.replace("z==2", "z==3")))
        with self.assertRaises(ValueError):
            update.without_pillow("a==1\n")

class PrepareTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from unittest.mock import patch
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        files = {
            "backend/constraints.txt": "Pillow==13.0.0\n",
            "backend/requirements.txt": "Pillow>=13,<14\n",
            "backend/requirements.lock": "# header\n# target\na==1\npillow==13.0.0 \\\n    --hash=sha256:old\nz==2\n",
            "local_agent/requirements.txt": "Pillow>=10,<14\n",
            "local_agent/constraints.txt": "keyring==1\n",
        }
        for name, value in files.items():
            p = self.root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(value)
        self.patch = patch.object(update, "ROOT", self.root)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_prepare_verifies_lock_before_writing(self):
        from unittest.mock import patch
        digest = "a" * 64
        def compile_lock(*args, **kwargs):
            p = kwargs["cwd"] / "backend/requirements.lock"
            p.write_text("a==1\npillow==13.1.0 \\\n    --hash=sha256:" + digest + "\nz==2\n")
        with patch.object(update.subprocess, "run", side_effect=compile_lock):
            update.prepare({digest})
        self.assertIn("Pillow==13.1.0", (self.root / "backend/constraints.txt").read_text())
        self.assertIn("Pillow==13.1.0", (self.root / "local_agent/constraints.txt").read_text())
        self.assertIn("pillow==13.1.0", (self.root / "backend/requirements.lock").read_text())

    def test_unrelated_lock_change_is_rejected(self):
        from unittest.mock import patch
        digest = "a" * 64
        def compile_lock(*args, **kwargs):
            p = kwargs["cwd"] / "backend/requirements.lock"
            p.write_text("a==2\npillow==13.1.0 \\\n    --hash=sha256:" + digest + "\nz==2\n")
        with patch.object(update.subprocess, "run", side_effect=compile_lock):
            with self.assertRaises(ValueError):
                update.prepare({digest})
        self.assertEqual((self.root / "backend/constraints.txt").read_text(), "Pillow==13.0.0\n")


if __name__ == "__main__":
    unittest.main()
