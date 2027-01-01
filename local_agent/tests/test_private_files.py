"""Who can open the files of the Local Agent."""

import os
import tempfile
import unittest
from pathlib import Path

from local_agent import private_files
from local_agent.folders import usable_on_windows
from local_agent.private_files import is_private, make_folder, make_private

ME = {"S-1-5-21-1-2-3-1001"}


def let_everyone_read(path):
    if os.name == "nt":
        private_files._windows_set_access_list(
            path, private_files._windows_access_list(path) + "(A;;FR;;;WD)")
    else:
        os.chmod(path, 0o755 if Path(path).is_dir() else 0o644)


class PrivateFileTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_files_and_folders_can_be_closed_and_opened(self):
        target = self.folder / "file"
        target.write_text("text", encoding="utf-8")
        for path in (target, self.folder):
            make_private(path)
            self.assertTrue(is_private(path))
            let_everyone_read(path)
            self.assertFalse(is_private(path))
            make_private(path)
            self.assertTrue(is_private(path))
        self.assertEqual(target.read_text(encoding="utf-8"), "text")

    @unittest.skipIf(os.name == "nt", "Windows has no file modes")
    def test_one_open_permission_is_enough(self):
        target = self.folder / "file"
        target.touch()
        for mode in (0o640, 0o604, 0o610, 0o620):
            target.chmod(mode)
            self.assertFalse(is_private(target), oct(mode))

    def test_a_new_folder_is_private_and_an_old_one_is_not_changed(self):
        new = self.folder / "new" / "inner"
        make_folder(new)
        self.assertTrue(is_private(new))
        let_everyone_read(new)
        make_folder(new)
        self.assertFalse(is_private(new))

    def test_windows_access_lists(self):
        private = private_files._windows_list_is_private
        for good in ("D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;S-1-5-21-1-2-3-1001)", "D:P",
                     "D:AI(A;ID;FA;;;SY)(D;;FA;;;WD)(A;OICIIO;GA;;;CO)", "D:P(A;;FA;;;OW)"):
            self.assertTrue(private(good, ME), good)
        for bad in ("", "D:NO_ACCESS_CONTROL", "D:PNO_ACCESS_CONTROL", "O:BAD:P", "D:P(A;;FA;;;SY)(A;;FR;;;WD)",
                    "D:(A;;0x1200a9;;;BU)", "D:(A;;FA;;;S-1-5-21-1-2-3-1002)", "D:(A;;FA;;;S-1-5-21-1-2-3-10011)",
                    "D:(XA;;FR;;;WD;(@User.x == 1))", "D:(XA;;FR;;;WD;((a) || (((b)))))", "D:(A;;FA)",
                    "D:(A;;FA;;;SY)rest"):
            self.assertFalse(private(bad, ME), bad)

    def test_names_that_windows_reads_differently(self):
        for good in ("report.txt", "console.txt", "com.txt", "com10", "na\u00efve \u0915.md", ".hidden", "a~b"):
            self.assertTrue(usable_on_windows(good), good)
        for bad in ("a:b", "CON", "con.txt", "Lpt1.tar.gz", "COM\u00b9", "a.", "a ", "a|b", 'a"', "a\x01", "PROGRA~1", "CONIN$"):
            self.assertFalse(usable_on_windows(bad), bad)


if __name__ == "__main__":
    unittest.main()
