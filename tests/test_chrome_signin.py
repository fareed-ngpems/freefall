"""Saved sign-in uses only on-device metadata and native actions."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.server import chrome_signin as login

SITE = login.Request("stage.example.com", "/login", "/chat/", "")


@pytest.fixture
def sites(monkeypatch, tmp_path):
    path = tmp_path / "sites.json"
    monkeypatch.setattr(login, "SITES", path)
    path.write_text(json.dumps({"Example": {"host": SITE.host, "login": SITE.login, "success": SITE.success}}))


def test_only_explicit_requests(sites):
    assert login.match("Log in to Example.") == SITE
    assert login.match("Sign into stage.example.com") == SITE
    r = login.match("Open Chrome, go to Example, log in and ask a random question.")
    assert r.followup == "ask a random question."
    for phrase in ("Don't log in to Example", "Tell me how to sign in to Example", "Login to example.com", "log in"):
        assert login.match(phrase) is None


def test_exact_origin_and_path():
    assert login.page("https://stage.example.com/login?returnTo=/", SITE) == "login"
    assert login.page("https://stage.example.com/chat/new", SITE) == "signed_in"
    for prefix in ("http://stage.example.com", "https://stage.example.com.evil", "https://user@stage.example.com"):
        assert login.page(prefix + "/login", SITE) is None
    assert login.page("https://stage.example.com/login/other", SITE) is None


def test_form_metadata_only():
    email = dict(AXRole="AXTextField", AXDescription="Email")
    password = dict(AXRole="AXTextField", AXSubrole="AXSecureTextField")
    submit = dict(AXRole="AXButton", AXTitle="Sign in")
    tree = dict(AXChildren=[email, password, submit])

    def get(node, key):
        assert key not in ("AXValue", "AXSelectedText")
        return node.get(key)

    assert login.find_form(get, tree) == (email, password, submit)
    tree["AXChildren"].append(submit)
    assert login.find_form(get, tree) is None
    assert (
        login.find_form(get, {"AXChildren": [dict(AXRole="AXWebArea", AXChildren=[email, password, submit])]}) is None
    )


class Browser:
    filled = False
    submitted = False
    pressed = 0
    changed = False

    def inspect(self, request):
        if self.changed:
            return None
        return "signed_in" if self.submitted else ("email", "secure", "submit")

    def focus(self, field):
        assert field == "email"
        self.filled = True
        return True

    def populated(self, field):
        return self.filled

    def press(self, button):
        assert button == "submit"
        self.pressed += 1
        self.submitted = True
        return True


@pytest.fixture
def session():
    return SimpleNamespace(
        owner=True,
        consent=True,
        mode="drive",
        stopping=False,
        live=None,
        state={},
        guard_tripped=lambda: False,
        target_app=None,
        private_capture=False,
        confirmations=False,
        label=AsyncMock(),
        request=AsyncMock(return_value=False),
    )


def test_saved_signin(session):
    b = Browser()
    assert asyncio.run(login.attempt(session, SITE, b)) is None
    assert b.pressed == 1 and b.filled


@pytest.mark.parametrize(
    "key,value",
    [
        ("owner", False),
        ("mode", "guide"),
        ("mode", "background"),
        ("mode", "dry-run"),
        ("consent", False),
        ("target_app", "Other"),
        ("live", True),
        ("stopping", True),
        ("confirmations", True),
    ],
)
def test_no_action_without_consent(session, key, value):
    setattr(session, key, value)
    b = Browser()
    assert asyncio.run(login.attempt(session, SITE, b))
    assert not b.filled and not b.pressed


def test_window_change_while_awaiting_approval(session):
    b = Browser()
    session.confirmations = True

    async def approve(*args, **kw):
        b.changed = True
        return True

    session.request = approve
    assert asyncio.run(login.attempt(session, SITE, b)) == login.HANDOFF
    assert not b.pressed


def test_no_saved_login(session, monkeypatch):
    b = Browser()
    b.populated = lambda field: field == "email"
    monkeypatch.setattr(login.asyncio, "sleep", AsyncMock())
    assert asyncio.run(login.attempt(session, SITE, b)) == login.HANDOFF
    assert not b.pressed


def test_no_repeat_on_failed_login(session, monkeypatch):
    b = Browser()
    b.inspect = lambda site: ("email", "secure", "submit")
    monkeypatch.setattr(login.asyncio, "sleep", AsyncMock())
    assert asyncio.run(login.attempt(session, SITE, b)) == login.HANDOFF
    assert b.pressed == 1


def test_direct_request_skips_planner(monkeypatch, sites):
    from brain_host import as_brain_host
    from test_server import client, send, until
    from freefall.providers.fake import FakeProvider

    as_brain_host(monkeypatch, "macos")
    planner = FakeProvider(script=['done "unexpected"'])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
    monkeypatch.setattr(login, "Chrome", Browser)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

    async def run():
        async with client("drive", platform="macos", drive_consent=True, confirmations=False) as (ws, s):
            s.cfg.provider = "openrouter:test"
            s.state["frontmost_app"] = "Google Chrome"
            monkeypatch.setattr("freefall.server.session.sys", SimpleNamespace(platform="darwin"))
            await send(ws, "input.text.append", text="Log in to Example")
            msg = await until(ws, "say")
            assert "signed-in" in msg["text"]
            await until(ws, "task.updated", state="done")

    asyncio.run(run())
    assert not planner.calls


def test_native_inspection_is_bound_to_top_level_chrome_window():
    browser = object.__new__(login.Chrome)
    browser.window = browser.root = None
    app = SimpleNamespace(bundleIdentifier=lambda: "com.google.Chrome", processIdentifier=lambda: 42)
    browser.workspace = SimpleNamespace(frontmostApplication=lambda: app)
    url = "https://stage.example.com/login"
    email = dict(AXRole="AXTextField", AXTitle="Email", AXNumberOfCharacters=5)
    password = dict(AXRole="AXTextField", AXSubrole="AXSecureTextField", AXNumberOfCharacters=8)
    submit = dict(AXRole="AXButton", AXDescription="Sign in", AXEnabled=True)
    web = dict(AXRole="AXWebArea", AXURL=url, AXChildren=[email, password, submit])
    window = dict(AXDocument=url, AXChildren=[web])
    pressed = []
    browser.ax = SimpleNamespace(
        AXUIElementCreateApplication=lambda pid: dict(AXFocusedWindow=window),
        AXUIElementSetMessagingTimeout=lambda *_: None,
        AXUIElementPerformAction=lambda node, action: pressed.append((node, action)) or 0,
    )

    def get(node, key):
        assert key not in ("AXValue", "AXSelectedText")
        return node.get(key)

    browser.get = get
    assert browser.inspect(SITE) == (email, password, submit)
    assert browser.populated(password)
    assert browser.press(submit)
    assert pressed == [(submit, "AXPress")]
    window["AXDocument"] = "https://other.example.com/login"
    assert browser.inspect(SITE) is None
    window["AXDocument"] = url
    web["AXURL"] = "https://other.example.com/login"
    web["AXChildren"] = [dict(AXRole="AXWebArea", AXURL=url, AXChildren=[email, password, submit])]
    assert browser.inspect(SITE) is None
    web["AXURL"] = window["AXDocument"] = "https://stage.example.com/chat/new"
    assert browser.inspect(SITE) == "signed_in"


def test_followup_waits_for_new_frame(monkeypatch, session):
    from contextlib import nullcontext

    session.state["frontmost_app"] = "Google Chrome"
    session.clock = SimpleNamespace(now=lambda: 25)
    session.ring = SimpleNamespace(wait_for=AsyncMock(return_value=None))
    brain = SimpleNamespace(acting=nullcontext, run=AsyncMock(), cfg=SimpleNamespace(frames_per_turn=2))
    monkeypatch.setattr(login, "Chrome", Browser)
    monkeypatch.setattr(login.asyncio, "sleep", AsyncMock())
    request = login.Request(SITE.host, SITE.login, SITE.success, "show my dashboard")
    assert asyncio.run(login.run(session, brain, request)).status == "stopped"
    brain.run.assert_not_awaited()
    predicate = session.ring.wait_for.call_args.args[0]
    assert not predicate(SimpleNamespace(t=25)) and predicate(SimpleNamespace(t=26))
    session.ring.wait_for.return_value = SimpleNamespace(t=26)
    asyncio.run(login.run(session, brain, request))
    brain.run.assert_awaited_once_with(request.followup)
    assert brain.cfg.frames_per_turn == 1
