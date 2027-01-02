"""Privacy policy and terms: whose they are, who sees them, and what is recorded."""

import shutil
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import legal
import main
import nex_config
from database import identity
from database.repositories import Customers

DRAFTS = Path(__file__).resolve().parents[1] / "deploy/legal"
TEXT = "# {}\n\nValid from today. " + "We keep what you enter to do your work. " * 10


@pytest.fixture
def folder(tmp_path, monkeypatch):
    path = tmp_path / "legal"
    path.mkdir()
    for name in ("privacy", "terms"):
        (path / f"{name}.md").write_text(TEXT.format(name.title()), encoding="utf-8")
    monkeypatch.setenv("NEX_LEGAL_DIR", str(path))
    return path


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(legal, "_current", None)


@pytest.fixture
def server(folder, inbox):
    with TestClient(main.app, base_url="https://testserver") as client:
        yield client


def accepted():
    with main.database().read() as conn:
        return [tuple(row) for row in conn.execute("SELECT owner_id,version FROM legal_acceptances")]


def sign_up(client, email, **extra):
    return client.post("/auth/register", json={"email": email, "password": "correct horse battery", **extra})


def test_everybody_can_read_both_texts_before_an_account_exists(server):
    answer = server.get("/legal").json()
    assert [item["kind"] for item in answer["documents"]] == ["privacy", "terms"]
    assert "<h1>Privacy</h1>" in answer["documents"][0]["html"]
    assert len(answer["version"]) == 32


def test_an_account_needs_the_current_version(server):
    version = server.get("/legal").json()["version"]
    refused = sign_up(server, "one@test.invalid")
    assert refused.status_code == 422 and "Accept the terms" in refused.json()["detail"]
    assert sign_up(server, "one@test.invalid", accepted_version="0" * 32).status_code == 409
    with main.database().read() as conn:
        assert conn.execute("SELECT count(*) FROM customers").fetchone()[0] == 0
    assert sign_up(server, "one@test.invalid", accepted_version=version).status_code == 201
    assert [row[1] for row in accepted()] == [version]


def test_a_taken_address_looks_the_same_and_records_nothing(server):
    version = server.get("/legal").json()["version"]
    first = sign_up(server, "one@test.invalid", accepted_version=version)
    again = sign_up(server, "one@test.invalid", accepted_version=version)
    assert (again.status_code, again.json()) == (first.status_code, first.json())
    assert sign_up(server, "one@test.invalid").json() == sign_up(server, "two@test.invalid").json()
    assert len(accepted()) == 1


def test_without_texts_nobody_is_asked(inbox):
    with TestClient(main.app, base_url="https://testserver") as client:
        assert client.get("/legal").json() == {"available": False}
        assert sign_up(client, "one@test.invalid").status_code == 201
        headers = {"Authorization": "Bearer " + _session(client, inbox, "two@test.invalid")}
        assert client.get("/legal/acceptance", headers=headers).json()["available"] is False
        assert client.post("/legal/acceptance", headers=headers, json={"version": "x"}).status_code == 404
    assert accepted() == []


def _session(client, inbox, email, **extra):
    """Sign in a confirmed customer without going through the mail."""
    assert sign_up(client, email, **extra).status_code == 201
    with main.database().transaction() as conn:
        conn.execute("UPDATE customers SET email_verified_at=unixepoch() WHERE email=?", (email,))
    answer = client.post("/auth/login", json={"email": email, "password": "correct horse battery"})
    return answer.json()["access_token"]


def test_a_change_is_read_after_a_restart_and_asks_again(folder, inbox):
    with TestClient(main.app, base_url="https://testserver") as client:
        old = client.get("/legal").json()["version"]
        token = _session(client, inbox, "one@test.invalid", accepted_version=old)
        headers = {"Authorization": "Bearer " + token}
        state = client.get("/legal/acceptance", headers=headers).json()
        assert state["accepted_at"] and state["asked_before"]
        (folder / "terms.md").write_text(TEXT.format("New terms"), encoding="utf-8")
        assert client.get("/legal").json()["version"] == old
    with TestClient(main.app, base_url="https://testserver") as client:
        state = client.get("/legal/acceptance", headers=headers).json()
        assert state["version"] != old and state["accepted_at"] is None and state["asked_before"]
        assert client.post("/legal/acceptance", headers=headers, json={"version": old}).status_code == 409
        new = {"version": state["version"]}
        first = client.post("/legal/acceptance", headers=headers, json=new).json()
        assert first["accepted_at"]
        assert client.post("/legal/acceptance", headers=headers, json=new).json() == first
        assert {row[1] for row in accepted()} == {old, state["version"]}


def test_acceptance_belongs_to_the_signed_in_customer(server, inbox):
    version = server.get("/legal").json()["version"]
    assert server.get("/legal/acceptance").status_code == 401
    assert server.post("/legal/acceptance", json={"version": version}).status_code == 401
    with main.database().transaction() as conn:
        Customers(conn).create("old", "old@test.invalid", "unused")
        conn.execute("UPDATE customers SET email_verified_at=unixepoch() WHERE id='old'")
        other = {"Authorization": "Bearer " + identity.start_session(conn, "old")["access_token"]}
    token = _session(server, inbox, "one@test.invalid", accepted_version=version)
    server.post("/legal/acceptance", headers={"Authorization": "Bearer " + token}, json={"version": version})
    state = server.get("/legal/acceptance", headers=other).json()
    assert state["accepted_at"] is None and not state["asked_before"]
    assert "old" not in {row[0] for row in accepted()}


def test_an_acceptance_cannot_be_rewritten(server):
    sign_up(server, "one@test.invalid", accepted_version=server.get("/legal").json()["version"])
    with pytest.raises(sqlite3.IntegrityError, match="cannot change"):
        with main.database().transaction() as conn:
            conn.execute("UPDATE legal_acceptances SET accepted_at=1")


@pytest.mark.parametrize("name", ["privacy", "terms"])
def test_our_drafts_can_never_go_live_unfinished(tmp_path, name):
    shutil.copytree(DRAFTS, tmp_path / "copy")
    other = tmp_path / "copy" / ("terms.md" if name == "privacy" else "privacy.md")
    other.write_text(TEXT.format("Done"), encoding="utf-8")
    with pytest.raises(legal.LegalDocumentError, match=f"{name}.md .*still a draft"):
        legal.load({"NEX_LEGAL_DIR": str(tmp_path / "copy")})


@pytest.mark.parametrize("content", [None, b"", b"short", b"\xff" * 300, b"a" * (legal.MAX_BYTES + 1)])
def test_unusable_texts_stop_the_start(folder, content):
    if content is None:
        (folder / "terms.md").unlink()
    else:
        (folder / "terms.md").write_bytes(content)
    with pytest.raises(legal.LegalDocumentError, match="terms.md"):
        legal.load()


def test_the_configuration_check_covers_the_texts(folder, tmp_path):
    values = {"NEX_ENV": "development", "NEX_JWT_SECRET": "A" * 44, "NEX_DATABASE_PATH": str(tmp_path / "x.db")}
    nex_config.validate_startup_config({**values, "NEX_LEGAL_DIR": str(folder)})
    with pytest.raises(nex_config.ConfigurationError, match="absolute"):
        nex_config.validate_startup_config({**values, "NEX_LEGAL_DIR": "legal"})


def test_html_and_scripts_in_a_text_do_nothing(folder):
    with (folder / "terms.md").open("a", encoding="utf-8") as stream:
        stream.write("\n\n<script>alert(1)</script>\n\n[a](javascript:alert(1)) ![b](https://test.invalid/x.png)")
    html = legal.load()["documents"]["terms"]
    assert "<script" not in html and 'href="javascript' not in html and "<img" not in html


def test_open_sign_up_without_texts_is_noted_in_the_log(monkeypatch, caplog):
    monkeypatch.setenv("NEX_ALLOW_PUBLIC_REGISTRATION", "true")
    legal.start()
    assert "no privacy policy" in caplog.text
