"""Playwright browser contexts with explicit host allowlists.

A window starts empty, or with one sign-in that the person saved on this computer for this purpose.
"""

import asyncio
import base64
import ipaddress
import logging
import re
import socket
from contextlib import suppress
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .sign_ins import inside


MAX_TEXT_RESULT = 32 * 1024
MAX_SCREENSHOT_RESULT = 28 * 1024
MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024
logger = logging.getLogger(__name__)


class BrowserOperationError(RuntimeError):
    pass


def _startup_reason(error):
    # Playwright errors can contain the command line, profile paths and URLs.
    # Only emit fixed diagnostic strings, never the exception or its traceback.
    if isinstance(error, ImportError):
        return "Playwright import failed"
    message = str(error).lower()
    if "failed to move to new namespace" in message or "user namespace" in message:
        return "Linux namespace creation denied"
    if "no usable sandbox" in message or "chromium sandboxing failed" in message:
        return "no usable Chromium sandbox"
    if "suid sandbox helper" in message:
        return "invalid setuid sandbox helper"
    if "error while loading shared libraries" in message or "missing dependencies" in message:
        return "missing system libraries"
    if isinstance(error, FileNotFoundError) or "executable doesn't exist" in message:
        return "executable not installed"
    if isinstance(error, PermissionError) or "permission denied" in message:
        return "permission denied"
    if isinstance(error, TimeoutError) or "timeout" in message:
        return "startup timed out"
    return "unexpected startup failure"


_CONTROL = re.compile(
    r"""^\s*- '?(button|link|textbox|searchbox|combobox|listbox|checkbox|radio|switch|tab|menuitem|spinbutton|option)"""
    r""" "((?:[^"\\]|\\.)*)\""""
)
MAX_CONTROLS = 80


def _clip(text, limit=MAX_TEXT_RESULT):
    """Cut by size on the wire. Other scripts than Latin need several bytes per character."""
    return text.encode("utf-8", "ignore")[:limit].decode("utf-8", "ignore")


def _controls(snapshot):
    """Selectors of the controls on a page, from its accessibility tree.

    A selector must name exactly one element, so names that occur twice are left out.
    Values that somebody typed are never part of it.
    """
    found, options, current = [], {}, None
    for line in snapshot.splitlines():
        match = _CONTROL.match(line)
        if not match:
            continue
        role, name = match[1], re.sub(r"\\(.)", r"\1", match[2]).replace("''", "'").strip()
        if role == "option":
            if current is not None and len(options.setdefault(current, [])) < 30:
                options[current].append(name[:120])
            continue
        current = f"role:{role}:{name}"
        if name and len(name) <= 120:
            found.append(current)
    once = [item for item in found if found.count(item) == 1]
    return [{"target": item, **({"options": options[item]} if options.get(item) else {})}
            for item in once[:MAX_CONTROLS]]


@dataclass
class BrowserSession:
    context: object
    pages: list = field(default_factory=list)
    allowed_hosts: set[str] = field(default_factory=set)
    route_policy: dict = field(default_factory=dict)
    sign_in: tuple | None = None  # The website and the ID of the saved sign-in.


def _allowed_host(host: str, allowlist: set[str]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == item or host.endswith("." + item) for item in allowlist)


async def _host_is_public(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        return address.is_global
    try:
        records = await asyncio.to_thread(
            socket.getaddrinfo, host, None, type=socket.SOCK_STREAM,
        )
    except OSError:
        return False
    addresses = {record[4][0] for record in records}
    if not addresses:
        return False
    try:
        return all(ipaddress.ip_address(item).is_global for item in addresses)
    except ValueError:
        return False


def _url_host(url: str) -> str:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except (TypeError, ValueError):
        raise BrowserOperationError("Only public HTTP/HTTPS pages are permitted") from None
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.fragment
            or port not in {None, 80, 443}):
        raise BrowserOperationError("Only public HTTP/HTTPS pages are permitted")
    return parsed.hostname.lower().rstrip(".")


class BrowserRuntime:
    """Browser with an in-memory context; never attaches to a personal profile."""

    def __init__(self, workspace_files, sign_ins=None):
        self.workspace_files = workspace_files
        self.sign_ins = sign_ins
        self._playwright = None
        self._browser = None
        self._sessions: dict[str, BrowserSession] = {}
        self._lock = asyncio.Lock()

    async def _ensure_browser(self):
        if self._browser:
            return
        manager = driver = None
        try:
            from playwright.async_api import async_playwright
            manager = async_playwright()
            # Playwright only exposes the stop handle after the driver handshake.
            # Cancellation between process creation and that handoff must not
            # orphan the process.
            startup = asyncio.create_task(manager.start())
            try:
                driver = await asyncio.shield(startup)
            except asyncio.CancelledError:
                with suppress(Exception, asyncio.CancelledError):
                    driver = await startup
                raise
            browser = await driver.chromium.launch(
                headless=True,
                chromium_sandbox=True,
                timeout=10_000,
                args=["--disable-background-networking", "--disable-sync"],
            )
        except (Exception, asyncio.CancelledError) as error:
            try:
                if driver is not None:
                    await driver.stop()
                elif manager is not None:
                    # start() may fail before it returns a driver with stop().
                    await manager.__aexit__(None, None, None)
            except Exception:
                logger.warning("Playwright driver cleanup failed")
            if isinstance(error, asyncio.CancelledError):
                raise
            stage = "Chromium launch" if driver is not None else "Playwright driver startup"
            logger.warning("%s failed: %s", stage, _startup_reason(error))
            raise BrowserOperationError(
                "Isolated Playwright Chromium is unavailable; no system browser was opened"
            ) from None
        self._playwright = driver
        self._browser = browser

    async def _new_context(self, allowed_hosts, state=None):
        await self._ensure_browser()
        context = await self._browser.new_context(
            java_script_enabled=True,
            accept_downloads=True,
            service_workers="block",
            viewport={"width": 1280, "height": 800},
            device_scale_factor=1,
            storage_state=state,
        )

        policy = {"post_urls": set()}

        async def guard(route):
            request_url = route.request.url
            try:
                host = _url_host(request_url)
                allowed = _allowed_host(host, allowed_hosts)
                public = allowed and await _host_is_public(host)
                method = route.request.method.upper()
                resource_type = route.request.resource_type
                if (not public or method not in {"GET", "HEAD", "POST"}
                        or (method == "POST" and request_url not in policy["post_urls"])
                        or resource_type in {"websocket", "eventsource"}):
                    await route.abort()
                    return
                await route.continue_()
            except Exception:
                try:
                    await route.abort()
                except Exception:
                    pass

        await context.route("**/*", guard)
        return context, policy

    @staticmethod
    async def _explicit_form_action(page, selector, allowlist):
        try:
            action = await selector.evaluate(
                "(element) => element.form?.action || element.getAttribute('formaction') || ''"
            )
            host = _url_host(action) if action else ""
            if not host or not _allowed_host(host, allowlist) or not await _host_is_public(host):
                raise BrowserOperationError(
                    "Form submission is blocked unless its explicit destination is public and allowlisted"
                )
            return action
        except BrowserOperationError:
            raise
        except Exception:
            raise BrowserOperationError("Could not verify the form destination") from None

    def _saved_sign_in(self, site, host):
        if self.sign_ins is None or not inside(host, site):
            raise BrowserOperationError("This sign-in does not belong to that page")
        try:
            return self.sign_ins.load(site)
        except LookupError as error:
            raise BrowserOperationError(str(error)) from None
        except Exception:
            raise BrowserOperationError(f"The saved sign-in for {site} cannot be used. Sign in again") from None

    async def _end(self, session):
        """Close a window. Many websites renew their cookies, so a saved sign-in keeps the newest ones."""
        if session.sign_in:
            site, record = session.sign_in
            try:
                state = await asyncio.wait_for(session.context.storage_state(indexed_db=True), 5)
                self.sign_ins.save(site, state, replaces=record)
            except Exception:
                logger.warning("A saved sign-in was not updated after its use")
        with suppress(Exception):
            await session.context.close()

    async def _page_for(self, session_id):
        session = self._sessions.get(session_id)
        if not session:
            raise BrowserOperationError("Browser session is unavailable")
        for page in reversed(session.pages):
            if not page.is_closed():
                return session, page
        raise BrowserOperationError("Browser session has no open page")

    @staticmethod
    def _selector(page, selector):
        kind, value = selector.split(":", 1)
        if kind == "css":
            return page.locator(value)
        if kind == "text":
            return page.get_by_text(value, exact=True)
        if kind == "role":
            role, separator, name = value.partition(":")
            if not separator or not role:
                raise BrowserOperationError("Role selectors must include role and name")
            return page.get_by_role(role, name=name, exact=True)
        if kind == "label":
            return page.get_by_label(value, exact=True)
        if kind == "placeholder":
            return page.get_by_placeholder(value, exact=True)
        if kind == "testid":
            return page.get_by_test_id(value)
        raise BrowserOperationError("Unsupported browser selector")

    @staticmethod
    async def _challenge_detected(page):
        try:
            iframe = page.locator(
                'iframe[src*="captcha" i], iframe[src*="recaptcha" i], iframe[src*="hcaptcha" i]'
            )
            if await iframe.count():
                return True
            challenge_inputs = page.locator(
                'input[autocomplete="one-time-code"], input[name*="otp" i], '
                'input[name*="mfa" i], input[name*="captcha" i]'
            )
            if await challenge_inputs.count():
                return True
            text = (await page.locator("body").inner_text(timeout=1500)).lower()
            return any(term in text for term in (
                "verify you are human", "complete the captcha", "two-factor authentication",
                "multi-factor authentication", "one-time passcode", "security code",
            ))
        except Exception:
            # If the page cannot be inspected reliably, do not continue an
            # interaction that may submit data through a challenge page.
            return True

    async def _guard_site_challenge(self, page):
        if await self._challenge_detected(page):
            raise BrowserOperationError(
                "CAPTCHA or MFA detected. Complete it manually; the agent will not bypass it"
            )

    async def execute(self, action, parameters, required_permissions):
        async with self._lock:
            if action == "browser_open":
                host = _url_host(parameters["url"])
                allowed = {
                    item[len("browser.host:"):].lower().rstrip(".")
                    for item in required_permissions
                    if item.startswith("browser.host:")
                }
                if not _allowed_host(host, allowed) or not await _host_is_public(host):
                    raise BrowserOperationError("Page is outside the public host allowlist")
                session_id = parameters["session_id"]
                if session_id in self._sessions:
                    raise BrowserOperationError("Browser session ID has already been used")
                site = parameters.get("sign_in")
                record, state = self._saved_sign_in(site, host) if site else (None, None)
                context, route_policy = await self._new_context(allowed, state)
                page = await context.new_page()
                session = BrowserSession(context, [page], allowed, route_policy, (site, record) if site else None)
                self._sessions[session_id] = session
                try:
                    await page.goto(parameters["url"], wait_until="domcontentloaded", timeout=15_000)
                    summary = await self._page_summary(page)
                    summary["session_id"] = session_id
                    return summary
                except Exception:
                    await self._end(session)
                    self._sessions.pop(session_id, None)
                    raise BrowserOperationError("Page navigation failed or was blocked") from None

            if action == "browser_new_tab":
                session, _ = await self._page_for(parameters["session_id"])
                host = _url_host(parameters["url"])
                if not _allowed_host(host, session.allowed_hosts) or not await _host_is_public(host):
                    raise BrowserOperationError("Page is outside the browser session allowlist")
                page = await session.context.new_page()
                session.pages.append(page)
                try:
                    await page.goto(parameters["url"], wait_until="domcontentloaded", timeout=15_000)
                    summary = await self._page_summary(page)
                    summary["session_id"] = parameters["session_id"]
                    return summary
                except Exception:
                    await page.close()
                    raise BrowserOperationError("Page navigation failed or was blocked") from None

            session, page = await self._page_for(parameters["session_id"])
            # Closing must work wherever the page went, or the window stays open for good.
            if action == "browser_close_tab":
                index = parameters["index"]
                open_pages = [item for item in session.pages if not item.is_closed()]
                if index >= len(open_pages):
                    raise BrowserOperationError("Browser tab index is unavailable")
                if len(open_pages) == 1:
                    self._sessions.pop(parameters["session_id"], None)
                    await self._end(session)
                else:
                    await open_pages[index].close()
                return {"closed": True}

            if not _allowed_host(_url_host(page.url), session.allowed_hosts):
                raise BrowserOperationError("Current page is outside the browser session allowlist")

            if action == "browser_read":
                if parameters["mode"] == "structured":
                    data = await page.locator("body").inner_text(timeout=5000)
                    snapshot = await page.locator("body").aria_snapshot(timeout=5000)
                    return {"url": page.url, "title": (await page.title())[:300],
                            "text": _clip(data, 20 * 1024), "controls": _controls(snapshot)}
                if parameters["mode"] == "dom":
                    data = await page.locator("body").inner_text(timeout=5000)
                    return {"url": page.url, "title": await page.title(), "text": _clip(data)}
                data = await page.locator("body").inner_text(timeout=5000)
                return {"text": _clip(data)}

            if action == "browser_screenshot":
                image = await page.screenshot(
                    type="jpeg", quality=45, animations="disabled",
                    full_page=False, timeout=5000,
                )
                if len(image) > MAX_SCREENSHOT_RESULT:
                    image = await page.screenshot(
                        type="jpeg", quality=25, animations="disabled",
                        full_page=False, timeout=5000,
                    )
                if len(image) > MAX_SCREENSHOT_RESULT:
                    raise BrowserOperationError("Browser screenshot exceeds its transfer limit")
                return {
                    "content_type": "image/jpeg",
                    "image_base64": base64.b64encode(image).decode("ascii"),
                }

            if action == "browser_scroll":
                await page.mouse.wheel(0, parameters["delta_y"])
                return {"url": page.url, "scrolled": parameters["delta_y"]}

            selector = self._selector(page, parameters["selector"])
            if await selector.count() != 1:
                raise BrowserOperationError("Browser selector must identify exactly one element")

            if action in {"browser_click", "browser_submit", "browser_purchase",
                          "browser_send_message"}:
                await self._guard_site_challenge(page)
                element_type = (await selector.get_attribute("type") or "").lower()
                if action == "browser_click" and element_type == "submit":
                    raise BrowserOperationError("Use the separately approved browser_submit action")
                if action == "browser_send_message":
                    await selector.fill(parameters["value"], timeout=5000)
                elif action in {"browser_submit", "browser_purchase"}:
                    form_action = await self._explicit_form_action(
                        page, selector, session.allowed_hosts,
                    )
                    session.route_policy["post_urls"].add(form_action)
                    try:
                        await selector.click(timeout=5000)
                        try:
                            await page.wait_for_load_state("domcontentloaded", timeout=3000)
                        except Exception:
                            pass
                    finally:
                        session.route_policy["post_urls"].discard(form_action)
                else:
                    await selector.click(timeout=5000)
                return await self._page_summary(page)

            if action in {"browser_fill", "browser_select"}:
                await self._guard_site_challenge(page)
                if action == "browser_select":
                    await selector.select_option(label=parameters["value"], timeout=5000)
                else:
                    await selector.fill(parameters["value"], timeout=5000)
                return {"url": page.url, "updated": True}

            if action == "browser_upload":
                await self._guard_site_challenge(page)
                data = self.workspace_files.read_bytes(
                    parameters["path"], MAX_DOWNLOAD_BYTES,
                )
                await selector.set_input_files({
                    "name": parameters["path"].rsplit("/", 1)[-1],
                    "mimeType": "application/octet-stream",
                    "buffer": data,
                }, timeout=5000)
                return {"url": page.url, "uploaded": True}

            if action == "browser_download":
                await self._guard_site_challenge(page)
                try:
                    async with page.expect_download(timeout=10_000) as download_info:
                        await selector.click(timeout=5000)
                    download = await download_info.value
                    temp_path = await download.path()
                    if not temp_path:
                        raise BrowserOperationError("Browser download was not retained")
                    data = await asyncio.to_thread(
                        self.workspace_files.read_external_file, temp_path, MAX_DOWNLOAD_BYTES,
                    )
                    saved = self.workspace_files.write_bytes_new(parameters["path"], data)
                    return {"url": page.url, "download": saved}
                except BrowserOperationError:
                    raise
                except Exception:
                    raise BrowserOperationError("Browser download failed") from None

            raise BrowserOperationError("Browser action is not implemented")

    @staticmethod
    async def _page_summary(page):
        return {
            "url": page.url,
            "title": (await page.title())[:300],
            "text": _clip(await page.locator("body").inner_text(timeout=5000)),
        }

    @property
    def in_use(self):
        return bool(self._sessions)

    async def close(self):
        async with self._lock:
            for session in list(self._sessions.values()):
                await self._end(session)
            self._sessions.clear()
            if self._browser:
                try:
                    await self._browser.close()
                except Exception:
                    pass
                self._browser = None
            if self._playwright:
                try:
                    await self._playwright.stop()
                except Exception:
                    pass
                self._playwright = None
