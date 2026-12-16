import tempfile
import unittest
import uuid
from pathlib import Path

from local_agent.state_store import ReplayJournal


class ReplayJournalTests(unittest.TestCase):
    def test_each_command_id_can_start_only_once(self):
        with tempfile.TemporaryDirectory() as root:
            journal = ReplayJournal(Path(root) / "synthetic-replay.sqlite3")
            command_id = str(uuid.uuid4())
            digest = "a" * 64
            self.assertTrue(journal.start(command_id, digest, 4_000_000_000))
            self.assertFalse(journal.start(command_id, digest, 4_000_000_000))
            journal.finish(command_id, "completed")
            self.assertFalse(journal.start(command_id, digest, 4_000_000_000))

    def test_journal_rejects_unknown_terminal_states(self):
        with tempfile.TemporaryDirectory() as root:
            journal = ReplayJournal(Path(root) / "synthetic-replay.sqlite3")
            with self.assertRaises(ValueError):
                journal.finish(str(uuid.uuid4()), "retry")


if __name__ == "__main__":
    unittest.main(verbosity=2)
