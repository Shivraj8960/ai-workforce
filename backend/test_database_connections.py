"""The running server keeps its database connections open, without mixing up their users."""

import sqlite3
import threading

import pytest

from database import Database


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "work.db")
    database.initialize()
    return database


def used(db, kind="read"):
    with getattr(db, kind)() as conn:
        return id(conn), conn


def test_only_the_owner_of_a_database_keeps_connections(db):
    _, conn = used(db)
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")
    with db.exclusive():
        _, kept = used(db)
        assert used(db, "transaction")[1] is kept and kept.execute("SELECT 1").fetchone()[0] == 1
    with pytest.raises(sqlite3.ProgrammingError):
        kept.execute("SELECT 1")
    with sqlite3.connect(db.path) as alone:  # Impossible while another connection is open.
        assert alone.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"


def test_a_kept_connection_starts_clean(db):
    with db.exclusive():
        with db.read() as conn:
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("INSERT INTO customers(id,email,password_hash) VALUES ('a','a@test.invalid','x')")
        with db.transaction() as again:
            assert again is conn and again.in_transaction
            again.execute("INSERT INTO customers(id,email,password_hash) VALUES ('a','a@test.invalid','x')")
        with db.read() as other:  # Sees what was written in the meantime.
            assert other.execute("SELECT count(*) FROM customers").fetchone()[0] == 1
        assert not conn.in_transaction


def test_a_connection_is_not_used_again_after_an_error(db):
    with db.exclusive():
        with pytest.raises(KeyError), db.transaction() as conn:
            conn.execute("INSERT INTO customers(id,email,password_hash) VALUES ('a','a@test.invalid','x')")
            raise KeyError
        with db.read() as fresh:
            assert fresh is not conn
            assert fresh.execute("SELECT count(*) FROM customers").fetchone()[0] == 0


def test_two_users_at_once_never_share_a_connection(db):
    with db.exclusive():
        seen, both = [], threading.Barrier(8, timeout=10)

        def work():
            for _ in range(20):
                with db.read() as conn:
                    both.wait()
                    seen.append(id(conn))
                    both.wait()

        threads = [threading.Thread(target=work) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(seen) == 160
        assert all(len(set(seen[i:i + 8])) == 8 for i in range(0, 160, 8))


def test_writers_take_turns_and_one_inside_another_does_not_hang(db, monkeypatch):
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **options: connect(*args, **{**options, "timeout": 0.1}))
    with db.exclusive():
        def add(name):
            with db.transaction() as conn:
                conn.execute("INSERT INTO customers(id,email,password_hash) VALUES (?,?,'x')", (name, f"{name}@test.invalid"))

        threads = [threading.Thread(target=add, args=(f"c{number}",)) for number in range(30)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        with db.read() as conn:
            assert conn.execute("SELECT count(*) FROM customers").fetchone()[0] == 30
        monkeypatch.setattr("database._idle.PATIENCE", 0.1)
        with db.transaction(), pytest.raises(sqlite3.OperationalError, match="locked"), db.transaction():
            pass
        add("after")


def test_a_removed_or_replaced_database_is_noticed(db, tmp_path):
    other = Database(tmp_path / "other.db")
    other.initialize()
    with db.exclusive():
        used(db)
        db.path.rename(tmp_path / "gone.db")
        with pytest.raises(sqlite3.OperationalError):
            used(db)
        other.path.rename(db.path)
        with db.transaction() as conn:
            conn.execute("INSERT INTO customers(id,email,password_hash) VALUES ('new','new@test.invalid','x')")
        with sqlite3.connect(tmp_path / "gone.db") as old:
            assert old.execute("SELECT count(*) FROM customers").fetchone()[0] == 0
