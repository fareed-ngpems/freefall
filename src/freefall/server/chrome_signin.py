"""On-device Chrome sign-in for explicitly configured sites and direct user requests."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from ..act.ax import _attr
from ..brain import RunResult

SITES = Path.home() / ".config/freefall/chrome-signins.json"


@dataclass(frozen=True)
class Request:
    host: str
    login: str
    success: str
    followup: str


def match(text: str) -> Request | None:
    """Only affirmative, site-specific requests. Never match quoted text or a negation."""
    if not re.search(r"\b(?:log|sign)\s*in(?:to)?\b", text, re.I):
        return None
    try:
        sites = json.loads(SITES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(sites, dict):
        return None
    for name, site in sites.items():
        if not name.strip() or not isinstance(site, dict):
            continue
        host, login, success = (site.get(k) for k in ("host", "login", "success"))
        if not all(isinstance(x, str) and x for x in (host, login, success)):
            continue
        if not re.fullmatch(r"[a-z0-9.-]+", host) or not login.startswith("/") or not success.startswith("/"):
            continue
        if success == "/" or login.startswith(success):
            continue
        target = rf"(?:{re.escape(name)}|{re.escape(host)})"
        verb = r"(?:log|sign)\s*in"
        sep = r"(?:,\s*|\s+)(?:and\s+)?(?:then\s+)?"
        pattern = (
            rf"(?:please )?(?:open (?:google )?chrome{sep})?"
            rf"(?:{verb}(?: to | on |to | ){target}|(?:go to |open ){target}{sep}{verb})"
            rf"(?: (?:using|with) (?:my |chrome's )?(?:saved )?(?:credentials|autofill|password))?"
            r"(?:,? (?:and |then )(?:then )?(.+))?[.!]?"
        )
        if m := re.fullmatch(pattern, " ".join(text.split()), re.I):
            return Request(host, login, success, m[1] or "")
    return None


def page(url, request):
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc.lower() != request.host:
        return None
    if parts.path == request.login:
        return "login"
    if parts.path.startswith(request.success):
        return "signed_in"
    return None


def children(get, node):
    return get(node, "AXChildren") or ()


def find_form(get, root):
    """Return references only. Never request AXValue, selected text or password contents."""
    pending = list(children(get, root))
    email, passwords, buttons = [], [], []
    for _ in range(250):
        if not pending:
            break
        node = pending.pop()
        role = get(node, "AXRole")
        if role in ("AXWebArea", "AXIFrame", "AXSheet", "AXDialog"):
            continue  # do not enter embedded pages or dialogs
        if role in ("AXTextField", "AXSecureTextField"):
            if role == "AXSecureTextField" or get(node, "AXSubrole") == "AXSecureTextField":
                passwords.append(node)
            elif label(get, node) in ("email", "email address", "username"):
                email.append(node)
        elif role == "AXButton" and label(get, node) in ("sign in", "log in", "login"):
            buttons.append(node)
        else:
            pending.extend(children(get, node))
    if not pending and len(email) == len(passwords) == len(buttons) == 1:
        return email[0], passwords[0], buttons[0]
    return None


def label(get, node):
    return str(get(node, "AXTitle") or get(node, "AXDescription") or "").strip().casefold()


class Chrome:
    """Inspect only the focused Chrome window. All actions use native AX references."""

    def __init__(self):
        import ApplicationServices as AS
        from AppKit import NSWorkspace

        self.ax = AS
        self.workspace = NSWorkspace.sharedWorkspace()
        self.window = None
        self.root = None

    def get(self, node, key):
        return _attr(self.ax, node, key)

    def inspect(self, request):
        app = self.workspace.frontmostApplication()
        if not app or app.bundleIdentifier() != "com.google.Chrome":
            return None
        ax = self.ax.AXUIElementCreateApplication(app.processIdentifier())
        self.ax.AXUIElementSetMessagingTimeout(ax, 0.25)
        window = self.get(ax, "AXFocusedWindow")
        if not window or (self.window is not None and self.window != window):
            return None
        self.window = window
        # AXDocument is browser-provided, unlike page text and the address bar draft.
        document = self.get(window, "AXDocument")
        state = page(document, request)
        if document and not state:
            return None
        pending = [window]
        for _ in range(300):
            if not pending:
                break
            node = pending.pop()
            role = self.get(node, "AXRole")
            if role == "AXWebArea":
                # Chrome versions without AXDocument still expose the top-level AXURL.
                location = page(self.get(node, "AXURL"), request)
                if document and state != location:
                    continue
                if location == "signed_in":
                    return location
                if location == "login":
                    if self.root is not None and self.root != node:
                        return None
                    self.root = node
                    return find_form(self.get, node)
            elif role not in ("AXToolbar", "AXTabGroup", "AXMenu", "AXSheet", "AXDialog"):
                pending.extend(children(self.get, node))
        return None

    def populated(self, field):
        count = self.get(field, "AXNumberOfCharacters")
        return isinstance(count, int) and count > 0

    def focus(self, field):
        return self.ax.AXUIElementSetAttributeValue(field, "AXFocused", True) == 0

    def press(self, button):
        return bool(self.get(button, "AXEnabled")) and self.ax.AXUIElementPerformAction(button, "AXPress") == 0


HANDOFF = "Chrome needs your help. Select the saved login or complete sign-in in Chrome, then ask me to continue."


async def attempt(session, request, browser):
    """One attempt, never type a credential, retry a submission or select an ambiguous account."""

    def allowed():
        return (
            session.owner
            and session.mode == "drive"
            and session.consent
            and not session.stopping
            and not session.guard_tripped()
            and session.live is None
            and not session.state.get("held")
            and not session.target_app
            and not session.private_capture
        )

    if not allowed():
        return "Chrome sign-in requires the Mac app in whole-screen Drive mode with Live off."
    form = await asyncio.to_thread(browser.inspect, request)
    if form == "signed_in":
        return None
    if not form:
        return f"Open the sign-in page for {request.host} in the active Chrome tab, then ask again."
    if session.confirmations:
        key = uuid.uuid4().hex
        await session.label("Waiting for you")
        approved = await session.request(
            key,
            "confirm.request",
            60,
            confirm_id=key,
            cmd_id=key,
            summary=f"Use Chrome's saved sign-in on {request.host}",
            countdown_s=60,
        )
        if approved is not True:
            return "Chrome sign-in was not approved."
        await session.label("Working")
    email, password, submit = form
    for i in range(10):
        current = await asyncio.to_thread(browser.inspect, request)
        if current != form or not allowed():
            return HANDOFF
        if browser.populated(email) and browser.populated(password):
            if not browser.press(submit):
                return HANDOFF
            break
        if i == 0 and not browser.focus(email):
            return HANDOFF
        await asyncio.sleep(0.25)
    else:
        return HANDOFF
    for _ in range(24):
        await asyncio.sleep(0.4)
        if not allowed():
            return HANDOFF
        if await asyncio.to_thread(browser.inspect, request) == "signed_in":
            return None
    return HANDOFF


async def run(session, brain, request):
    if session.state.get("frontmost_app") != "Google Chrome":
        await brain.raw(['open "Google Chrome"'])
        if (
            not brain.timings
            or brain.timings[-1].extra.get("error")
            or brain.timings[-1].extra.get("verdict") != "allow"
            or brain.killswitch.stopped
        ):
            return RunResult("stopped", "Could not activate Chrome")
        await asyncio.sleep(0.5)
    with brain.acting():
        try:
            problem = await attempt(session, request, Chrome())
        except Exception:
            problem = HANDOFF  # never log browser data from an AX exception
    if problem:
        await session.emit("say", text=problem)
        return RunResult("asked", problem)
    if not request.followup:
        message = f"Chrome is on the signed-in page for {request.host}."
        await session.emit("say", text=message)
        return RunResult("done", message)
    # Only a post-login screenshot may reach the planner.
    after = session.clock.now()
    if not await session.ring.wait_for(lambda f: f.t > after, 5):
        return RunResult("stopped", "Waiting for a fresh screen after sign-in")
    brain.cfg.frames_per_turn = 1
    return await brain.run(request.followup)
