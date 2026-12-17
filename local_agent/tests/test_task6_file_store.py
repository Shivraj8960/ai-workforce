import os
import tempfile
import unittest
from pathlib import Path

from local_agent.file_store import FileOperationError, WorkspaceFiles


class WorkspaceFileTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name) / "workspace"
        self.files = WorkspaceFiles(self.root)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_new_file_write_refuses_overwrite_and_delete_can_be_recovered(self):
        self.files.write_new("notes.txt", "synthetic content")
        with self.assertRaises(FileOperationError):
            self.files.write_new("notes.txt", "must not overwrite")

        removed = self.files.delete_to_trash("notes.txt")
        self.assertFalse((self.root / "notes.txt").exists())
        (self.root / "recovered").mkdir()
        restored = self.files.restore_from_trash(
            removed["recovery_id"], "recovered/notes.txt",
        )
        self.assertEqual(restored["restored_to"], "recovered/notes.txt")
        self.assertEqual(
            self.files.read("recovered/notes.txt"),
            "synthetic content",
        )

    def test_traversal_sensitive_paths_and_symlinks_are_rejected(self):
        with self.assertRaises(FileOperationError):
            self.files.read("../outside.txt")
        with self.assertRaises(FileOperationError):
            self.files.read(".ssh/id_ed25519")

        outside = Path(self.temp_dir.name) / "outside.txt"
        outside.write_text("synthetic outside data", encoding="utf-8")
        os.symlink(outside, self.root / "link.txt")
        with self.assertRaises(OSError):
            self.files.read("link.txt")
        self.assertEqual(outside.read_text(encoding="utf-8"), "synthetic outside data")

    def test_file_list_exposes_only_workspace_entries(self):
        self.files.write_new("visible.txt", "synthetic")
        entries = self.files.list(".")
        self.assertEqual([entry["name"] for entry in entries], ["visible.txt"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
