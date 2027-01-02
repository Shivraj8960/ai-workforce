"""The data and deletion cards of the account page, in a real browser against the real API."""

import os
import secrets
import zipfile
from pathlib import Path

import bcrypt
from playwright.sync_api import expect, sync_playwright

import main
from database.repositories import Customers
from test_browser_auth import _launch_chromium, browser_origin  # noqa: F401 (fixture)


def test_customer_downloads_and_deletes_and_the_operator_deletes_another(browser_origin, tmp_path):  # noqa: F811
    password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        for owner, role in (("operator", "platform_admin"), ("member", "customer"), ("gone", "customer")):
            digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
            Customers(conn).create(owner, f"{owner}@test.invalid", digest)
            conn.execute("UPDATE customers SET role=?,email_verified_at=unixepoch() WHERE id=?", (role, owner))
        Customers(conn).deactivate("gone")
        conn.execute("INSERT INTO customer_files(id,owner_id,name,content) VALUES ('f','member','notes.txt',?)", (b"my notes",))
    shots = Path(os.environ.get("NEX_TEST_ARTIFACT_DIR", tmp_path))
    shots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        page = browser.new_page(viewport={"width": 1280, "height": 900}, device_scale_factor=2, accept_downloads=True)
        page.set_default_timeout(6000)
        errors, questions = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("dialog", lambda dialog: (questions.append(dialog.message), dialog.accept()))

        def settings(account):
            page.locator("#loginEmail").fill(account + "@test.invalid")
            page.locator("#loginPassword").fill(password)
            page.locator("#loginButton").click()
            page.locator('.nav-item[data-view="Account"]').click()
            expect(page.locator("#profile")).to_contain_text("Verified")

        page.goto(browser_origin)
        settings("member")
        feedback = page.locator(".account-grid + .feedback")
        data = page.locator("#exportData")
        data.locator("[name=current_password]").fill("incorrect")
        data.locator("button").click()
        expect(feedback).to_contain_text("incorrect")
        data.locator("[name=current_password]").fill(password)
        with page.expect_download() as download:
            data.locator("button").click()
        assert download.value.suggested_filename == "nex-ai-data.zip"
        with zipfile.ZipFile(download.value.path()) as archive:
            assert archive.read("files/f/notes.txt") == b"my notes"
        expect(feedback).to_contain_text("was downloaded")
        page.screenshot(path=shots / "account-data.png", full_page=True)
        erase = page.locator("#deleteAccount")
        erase.locator("[name=email]").fill("other@test.invalid")
        erase.locator("[name=current_password]").fill(password)
        erase.locator("button").click()
        expect(feedback).to_contain_text("does not belong")
        erase.locator("[name=email]").fill("member@test.invalid")
        erase.locator("[name=current_password]").fill(password)
        erase.locator("button").click()
        expect(page.locator("#loginMessage")).to_contain_text("were deleted")
        assert len(questions) == 2 and all("cannot be undone" in question for question in questions)

        settings("operator")
        expect(page.locator("#eraseAccount")).to_be_hidden()
        page.locator("#loadAccounts").click()
        form = page.locator("#adminChange")
        form.locator("[name=target]").select_option("gone")
        expect(form.locator("[name=email]")).to_be_hidden()
        form.locator("[name=action]").select_option("delete")
        form.locator("[name=email]").fill("gone@test.invalid")
        form.locator("[name=current_password]").fill(password)
        page.screenshot(path=shots / "account-admin-delete.png", full_page=True)
        form.locator("button").click()
        expect(page.get_by_text("No editable accounts on this page.")).to_be_visible()
        browser.close()
    assert not errors
    with main.database().read() as conn:
        rows = [tuple(row) for row in conn.execute("SELECT id,deleted_at IS NOT NULL FROM customers ORDER BY id")]
    assert rows == [("gone", 1), ("member", 1), ("operator", 0)]
