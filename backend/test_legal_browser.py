"""Reading and accepting the privacy policy and terms in a real browser."""

import os
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

import legal
import main
from test_browser_auth import _launch_chromium, browser_origin  # noqa: F401 (fixture)
from test_legal import TEXT, folder, fresh  # noqa: F401 (fixtures)


@pytest.fixture
def legal_site(folder, monkeypatch, browser_origin):  # noqa: F811
    monkeypatch.setenv("NEX_REQUIRE_EMAIL_VERIFICATION", "false")
    with (folder / "privacy.md").open("a", encoding="utf-8") as stream:
        stream.write("\n\n## What we store\n\n| Data | Why |\n| --- | --- |\n| Email address | To sign you in |\n")
    legal.start()
    return browser_origin


def test_read_accept_and_hear_about_a_change(legal_site, folder, tmp_path):  # noqa: F811
    shots = Path(os.environ.get("NEX_TEST_ARTIFACT_DIR", tmp_path))
    shots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        page = browser.new_context(viewport={"width": 1280, "height": 900}, device_scale_factor=2).new_page()
        page.set_default_timeout(8000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(legal_site + "/privacy.html")
        expect(page.locator("#legalText td").first).to_have_text("Email address")
        page.screenshot(path=shots / "legal-privacy.png")
        page.get_by_role("link", name="Terms of service").click()
        expect(page.locator("#legalText h1")).to_have_text("Terms")

        page.goto(legal_site)
        page.locator("[data-page=register]").click()
        box = page.locator("[name=accepted_version]")
        expect(box).not_to_be_checked()  # Nobody accepts by accident.
        page.locator("#registerEmail").fill("new@test.invalid")
        page.locator("#registerPassword").fill("correct horse battery")
        page.locator("#registerButton").click()
        assert page.locator("#registerForm").evaluate("form => !form.checkValidity()")
        page.screenshot(path=shots / "legal-register.png")
        box.check()
        page.locator("#registerButton").click()
        expect(page.locator("#firstTask")).to_be_visible()
        expect(page.locator("#legalNotice")).to_have_count(0)

        (folder / "terms.md").write_text(TEXT.format("New terms"), encoding="utf-8")
        legal.start()
        page.locator("#logoutButton").click()
        page.locator("#loginEmail").fill("new@test.invalid")
        page.locator("#loginPassword").fill("correct horse battery")
        page.locator("#loginButton").click()
        notice = page.locator("#legalNotice")
        expect(notice).to_contain_text("We changed our terms or privacy policy.")
        page.screenshot(path=shots / "legal-changed.png")
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path=shots / "legal-changed-phone.png")
        notice.get_by_role("button", name="Accept").click()
        expect(notice).to_have_count(0)
        with main.database().read() as conn:
            assert conn.execute("SELECT count(*) FROM legal_acceptances").fetchone()[0] == 2
        assert errors == []
        browser.close()
