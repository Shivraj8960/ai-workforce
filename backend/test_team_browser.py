"""Sharing inside a team, in a real browser."""

import os
import secrets
from pathlib import Path

import bcrypt
from playwright.sync_api import expect, sync_playwright

import main
from database.repositories import Customers
from test_browser_auth import _launch_chromium, browser_origin  # noqa: F401 (fixture)
from test_team import Person, execute, team


def test_share_look_copy_and_leave(browser_origin, tmp_path):  # noqa: F811
    password = secrets.token_urlsafe(18)
    people = {}
    with main.database().transaction() as conn:
        for name in ("ann", "ben"):
            digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
            Customers(conn).create(name, name + "@test.invalid", digest)
            conn.execute("UPDATE customers SET email_verified_at=unixepoch() WHERE id=?", (name,))
    from fastapi.testclient import TestClient
    http = TestClient(main.app)  # The server of the browser test already runs the application.
    for name in ("ann", "ben"):
        person = people[name] = Person.__new__(Person)
        person.http, person.name, person.id = http, name, name
        person.session = http.post("/auth/login", json={"email": name + "@test.invalid", "password": password}).json()
    ann, ben = people["ann"], people["ben"]
    project, _ = ann.project("<b>Launch</b>")
    ann.agent(instructions="Rhyme <img src=x onerror=alert(1)> always")
    shots = Path(os.environ.get("NEX_TEST_ARTIFACT_DIR", tmp_path))
    shots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        errors = []

        def open_team(name):
            page = browser.new_context(viewport={"width": 1280, "height": 900}, device_scale_factor=2).new_page()
            page.set_default_timeout(6000)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("dialog", lambda dialog: dialog.accept() if dialog.type == "confirm" else errors.append(dialog.message))
            page.goto(browser_origin)
            page.locator("#loginEmail").fill(name + "@test.invalid")
            page.locator("#loginPassword").fill(password)
            page.locator("#loginButton").click()
            page.locator('.nav-item[data-view="Shared with team"]').click()
            return page

        page = open_team("ann")
        page.get_by_role("button", name="Open Billing & Team").click()
        expect(page.locator(".nav-item.active")).to_have_attribute("data-view", "Billing & Team")
        team(ann, ben)
        page.locator('.nav-item[data-view="Shared with team"]').click()
        form, message = page.locator("#teamShare"), page.locator("#teamMessage")
        expect(page.locator("#teamShareHint")).to_contain_text("finished files")
        form.locator("button").click()
        expect(message).to_have_text("<b>Launch</b> is shared with your team.")
        expect(form.locator("button")).to_be_disabled()  # The only project is shared already.
        form.locator("[name=kind]").select_option("employee")
        form.locator("[name=item_id]").select_option("Poet")
        form.locator("button").click()
        expect(message).to_have_text("Poet is shared with your team.")
        expect(page.get_by_role("button", name="Stop sharing")).to_have_count(2)
        page.screenshot(path=shots / "team-ann.png", full_page=True)

        other = open_team("ben")
        shared = other.locator(".team-share")
        expect(shared).to_have_count(2)
        launch, poet = shared.filter(has_text="Launch"), shared.filter(has_text="Poet")
        launch.locator("> summary").click()
        expect(launch).to_contain_text("Write the plan")
        with other.expect_download() as download:
            launch.get_by_role("button", name="Download").click()
        assert Path(download.value.path()).read_bytes() == b"# Plan"
        launch.get_by_role("button", name="Copy to my files").click()
        expect(other.locator("#teamMessage")).to_contain_text("Copied to your files as")
        poet.locator("> summary").click()
        expect(poet.locator(".team-instructions")).to_have_text("Rhyme <img src=x onerror=alert(1)> always")
        poet.get_by_role("button", name="Add a copy").click()
        expect(other.locator("#teamMessage")).to_have_text("Poet is now one of your employees.")
        other.screenshot(path=shots / "team-ben.png", full_page=True)
        other.set_viewport_size({"width": 390, "height": 844})
        assert other.evaluate("document.documentElement.scrollWidth <= innerWidth")
        other.screenshot(path=shots / "team-phone.png", full_page=True)
        other.set_viewport_size({"width": 1280, "height": 900})

        page.get_by_role("button", name="Stop sharing").first.click()
        expect(page.get_by_role("button", name="Stop sharing")).to_have_count(1)
        other.locator('.nav-item[data-view="Billing & Team"]').click()
        members = other.locator("#billingMembers")
        expect(members).to_contain_text("ben@test.invalid")
        members.get_by_role("button", name="Leave team").click()
        expect(other.get_by_role("heading", name="Join a team")).to_be_visible()
        other.locator('.nav-item[data-view="Shared with team"]').click()
        expect(other.get_by_text("You are not in a team yet")).to_be_visible()
        browser.close()
    assert not errors
    assert execute("SELECT member_id FROM organization_members") == [("ann",)]
