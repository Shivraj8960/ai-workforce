import os
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from local_agent.file_store import FileOperationError, WorkspaceFiles, validate_relative_path
from local_agent.private_files import is_private, make_private
from local_agent.tests.test_private_files import let_everyone_read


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

    def test_binary_content_survives_every_way_through_the_workspace(self):
        data = bytes(range(256)) * 300 + b"\r\n\n\x1a end"
        self.files.write_bytes_new("a.bin", data)
        self.assertEqual((self.root / "a.bin").read_bytes(), data)
        self.files.copy("a.bin", "b.bin")
        self.files.move("b.bin", "c.bin")
        self.assertEqual(self.files.read_bytes("c.bin"), data)
        self.assertEqual(self.files.read_external_file(self.root / "a.bin", len(data)), data)
        for read in (lambda: self.files.read_external_file(self.root / "a.bin", len(data) - 1),
                     lambda: self.files.read_bytes("a.bin", len(data) - 1)):
            with self.assertRaises(FileOperationError):
                read()
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["a.bin", "c.bin"])

    def test_nothing_is_ever_replaced(self):
        for name in ("one.txt", "two.txt"):
            self.files.write_new(name, name)
        removed = self.files.delete_to_trash("one.txt")["recovery_id"]
        self.files.write_new("one.txt", "new")
        for attempt in (lambda: self.files.move("one.txt", "two.txt"), lambda: self.files.copy("one.txt", "two.txt"),
                        lambda: self.files.restore_from_trash(removed, "two.txt"),
                        lambda: self.files.write_bytes_new("two.txt", b"x")):
            with self.assertRaises(FileOperationError):
                attempt()
        self.assertEqual(self.files.read("two.txt"), "two.txt")
        self.assertEqual(self.files.read("one.txt"), "new")
        self.assertEqual(self.files.restore_from_trash(removed, "back.txt")["restored_to"], "back.txt")

    def test_a_file_with_a_second_name_elsewhere_is_refused(self):
        outside = Path(self.temp_dir.name) / "outside.txt"
        outside.write_text("private", encoding="utf-8")
        os.link(outside, self.root / "hard.txt")
        for attempt in (self.files.read, self.files.delete_to_trash, lambda name: self.files.move(name, "x.txt")):
            with self.assertRaises(FileOperationError):
                attempt("hard.txt")

    def test_a_linked_folder_leads_nowhere(self):
        outside = Path(self.temp_dir.name) / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("private", encoding="utf-8")
        link = self.root / "folder"
        if os.name == "nt":
            import _winapi
            try:
                _winapi.CreateJunction(str(outside), str(link))
            except OSError as exc:
                self.skipTest(f"no junctions here: {exc}")
        else:
            os.symlink(outside, link)
        for attempt in (lambda: self.files.read("folder/secret.txt"), lambda: self.files.list("folder"),
                        lambda: self.files.write_new("folder/new.txt", "x")):
            with self.assertRaises(OSError):
                attempt()
        self.assertEqual(self.files.list("."), [])
        self.assertEqual([path.name for path in outside.iterdir()], ["secret.txt"])

    @unittest.skipUnless(os.name == "nt", "other systems refuse links when they open them")
    def test_every_kind_of_windows_link_is_recognised(self):
        from types import SimpleNamespace

        from local_agent.folders import WindowsFolder

        self.assertTrue(WindowsFolder._is_link(SimpleNamespace(st_file_attributes=0x410)))
        self.assertFalse(WindowsFolder._is_link(SimpleNamespace(st_file_attributes=0x10)))
        with patch.object(WindowsFolder, "_is_link", return_value=True):
            with self.assertRaises(OSError):
                WindowsFolder(self.root)

    def test_errors_do_not_name_folders_of_this_computer(self):
        for attempt in (lambda: self.files.read("none.txt"), lambda: self.files.list("none"),
                        lambda: self.files.write_new("none/new.txt", "x"), lambda: self.files.move("none", "other")):
            with self.assertRaises(OSError) as caught:
                attempt()
            self.assertNotIn(self.root.parent.name, str(caught.exception))

    def test_an_opened_recovery_folder_is_not_used(self):
        self.files.write_new("a.txt", "a")
        self.files.write_new("b.txt", "b")
        recovery_id = self.files.delete_to_trash("a.txt")["recovery_id"]
        trash = self.root / ".nex-trash"
        self.assertTrue(is_private(trash))
        let_everyone_read(trash)
        for attempt in (lambda: self.files.delete_to_trash("b.txt"),
                        lambda: self.files.restore_from_trash(recovery_id, "a.txt")):
            with self.assertRaisesRegex(FileOperationError, "unsafe"):
                attempt()
        make_private(trash)
        self.files.restore_from_trash(recovery_id, "a.txt")

    def test_other_spellings_of_closed_names_are_refused(self):
        for name in (".SSH/key", "Credentials/x", "pa\u017f\u017fwords/x", ".ENV", "ID_RSA.pub"):
            with self.subTest(name=name), self.assertRaises(FileOperationError):
                validate_relative_path(name)

    @unittest.skipUnless(os.name == "nt", "only Windows gives these names another meaning")
    def test_special_windows_names_are_refused(self):
        for name in ("C:x", "a.txt:stream", "NUL", "com1.txt", "x/aux", "NEX-TR~1/x", "a.", "a ", "a?", "a*"):
            with self.subTest(name=name), self.assertRaises(FileOperationError):
                self.files.write_new(name, "x")

    @unittest.skipUnless(os.name == "nt", "other systems open files relative to an open folder")
    def test_a_folder_in_use_cannot_be_exchanged(self):
        (self.root / "folder").mkdir()
        with self.files._folder(("folder",)):
            with self.assertRaises(OSError):
                (self.root / "folder").rename(self.root / "other")
            with self.assertRaises(OSError):
                self.root.rename(self.root.parent / "other")
        (self.root / "folder").rename(self.root / "other")


if __name__ == "__main__":
    unittest.main(verbosity=2)
