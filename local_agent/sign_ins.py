"""Website sign-ins that the person saved on this computer for NEX AI.

The person signs in by hand, in a normal browser window of its own. Only what the browser
keeps for that one website is saved: cookies and site storage. They stay on this computer
and are never part of a command result. NEX AI learns the name of the website and the
expiry date, nothing else, and may use a saved sign-in only for a job that names it.
"""

import asyncio
import json
import logging
import os
import re
import secrets
import stat
import time
from pathlib import Path

from .credentials import SERVICE_NAME, _keyring
from .private_files import is_private, make_private

KEPT_SECONDS = 30 * 24 * 3600
MAX_SAVED = 20
MAX_BYTES = 20 * 1024 * 1024
_SITE = re.compile(r"(?=.{3,253}\Z)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
                   r"\.[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
logger = logging.getLogger("nex.local_agent")


def valid_site(site):
    return isinstance(site, str) and _SITE.fullmatch(site) is not None


def inside(host, site):
    return host == site or host.endswith("." + site)


def only_for(state, site):
    """Drop everything that the browser kept for other websites, such as a shared sign-in service."""
    from urllib.parse import urlsplit

    def cookie(item):
        domain = str(item.get("domain", "")).lower().lstrip(".")
        # A cookie of example.com is also sent to app.example.com.
        return inside(domain, site) or (str(item.get("domain", "")).startswith(".") and inside(site, domain))

    return {
        "cookies": [item for item in state.get("cookies", []) if cookie(item)],
        "origins": [item for item in state.get("origins", [])
                    if inside((urlsplit(item.get("origin", "")).hostname or "").lower(), site)],
    }


class SignIns:
    def __init__(self, directory: Path):
        self.directory = Path(directory)

    @classmethod
    def for_workspace(cls, workspace):
        """One folder for each customer and paired device, next to the workspace and not inside it."""
        from .identity import state_directory
        workspace = Path(workspace)
        return cls(state_directory() / "sign-ins" / workspace.parent.name / workspace.name)

    def _path(self, site):
        if not valid_site(site):
            raise ValueError("Name a website such as example.com")
        return self.directory / (site + ".json")

    @staticmethod
    def _read(path):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or not is_private(path) or info.st_size > 2 * MAX_BYTES:
            raise PermissionError("A saved sign-in has unsafe file permissions")
        value = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(value, dict) or not isinstance(value.get("id"), str)
                or type(value.get("expires_at")) is not int):
            raise ValueError("A saved sign-in is damaged")
        return value

    def list(self):
        """Names and expiry dates only. Expired ones are removed."""
        found = []
        for path in sorted(self.directory.glob("*.json")) if self.directory.is_dir() else []:
            site = path.name[:-5]
            try:
                if not valid_site(site):
                    continue
                expires = self._read(path)["expires_at"]
            except (OSError, ValueError):
                continue
            if expires <= time.time():
                self.forget(site)
            else:
                found.append({"site": site, "expires_at": expires})
        return found[:MAX_SAVED]

    def load(self, site):
        """Returns the record ID and what the browser needs."""
        try:
            record = self._read(self._path(site))
        except FileNotFoundError:
            raise LookupError(f"There is no saved sign-in for {site} on this computer") from None
        if record["expires_at"] <= time.time():
            self.forget(site)
            raise LookupError(f"The saved sign-in for {site} is too old. Sign in again on this computer")
        data = record.get("state")
        if "sealed" in record:
            keyring = _keyring()
            key = keyring and keyring.get_password(SERVICE_NAME, "sign-in:" + record["id"])
            if not key:
                raise LookupError(f"The saved sign-in for {site} cannot be opened. Sign in again on this computer")
            from cryptography.fernet import Fernet
            data = json.loads(Fernet(key.encode()).decrypt(record["sealed"].encode()))
        return record["id"], only_for(data, site)

    def save(self, site, state, *, replaces=None):
        """Save a new sign-in, or what changed while it was used. Returns how it is protected.

        A website may renew its cookies at every visit, so the newest ones must be kept. `replaces`
        makes sure that a sign-in that was removed or renewed in the meantime does not come back.
        """
        path = self._path(site)
        state = only_for(state, site)
        if not state["cookies"] and not state["origins"]:
            raise ValueError(f"{site} saved nothing in the browser, so there is no sign-in to keep")
        text = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
        if len(text.encode()) > MAX_BYTES:
            raise ValueError(f"The data of {site} is too large to keep")
        if replaces is None:
            others = [item for item in self.list() if item["site"] != site]
            if len(others) >= MAX_SAVED:
                raise ValueError(f"At most {MAX_SAVED} sign-ins can be saved. Remove one first")
            self.forget(site)
            record = {"id": secrets.token_hex(16), "expires_at": int(time.time()) + KEPT_SECONDS}
        else:
            old = self._read(path)
            if old["id"] != replaces:
                raise LookupError("This sign-in was replaced")
            record = {"id": old["id"], "expires_at": old["expires_at"]}
        key = None
        if keyring := _keyring():
            from cryptography.fernet import Fernet
            name = "sign-in:" + record["id"]
            try:
                key = keyring.get_password(SERVICE_NAME, name)
                if not key:
                    key = Fernet.generate_key().decode()
                    keyring.set_password(SERVICE_NAME, name, key)
            except Exception:  # A locked or missing keyring raises its own types.
                key = None
        if key:
            record["sealed"] = Fernet(key.encode()).encrypt(text.encode()).decode()
        else:
            record["state"] = state
        for directory in (self.directory.parent.parent, self.directory.parent, self.directory):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            make_private(directory)
        temporary = path.with_name(f".{secrets.token_hex(8)}.tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(record, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            make_private(temporary)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return "os_keyring" if key else "private_file"

    def forget(self, site):
        path = self._path(site)
        try:
            record = self._read(path)
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            record = {}
        path.unlink(missing_ok=True)
        if "sealed" in record and (keyring := _keyring()):
            try:
                keyring.delete_password(SERVICE_NAME, "sign-in:" + record["id"])
            except Exception:
                logger.warning("The key of a removed sign-in is still in the keyring")
        return True

    def forget_all(self):
        for path in list(self.directory.glob("*.json")) if self.directory.is_dir() else []:
            if valid_site(path.name[:-5]):
                self.forget(path.name[:-5])


async def sign_in(sign_ins, url, site, *, done, launch=None):
    """Open a window where the person signs in. `done` waits until they say that they are finished."""
    from playwright.async_api import Error, async_playwright

    async with async_playwright() as playwright:
        browser = await (launch(playwright) if launch else playwright.chromium.launch(
            headless=False, chromium_sandbox=True, args=["--disable-sync"]))
        try:
            context = await browser.new_context(service_workers="block", no_viewport=True)
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            await done()
            try:
                state = await asyncio.wait_for(context.storage_state(indexed_db=True), 30)
            except (Error, TimeoutError):
                raise RuntimeError("The browser was closed before the sign-in could be saved. Leave it open, and press "
                                   "Enter here when you are signed in") from None
        finally:
            try:
                await browser.close()
            except Error:
                pass
    return sign_ins.save(site, state)
