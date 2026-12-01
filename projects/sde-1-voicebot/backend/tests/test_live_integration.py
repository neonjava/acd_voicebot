"""The live layer on top of the team's Week 4 code: safety, contracts and imports.

Everything here is pure logic: no model, screen, microphone, browser or real
process is touched.
"""

import concurrent.futures
import subprocess
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.agent.browser_policy import BrowserTaskPolicy
from app.contracts.browser import PageElement, PageSnapshot
from app.live import extbrowser
from app.live.brain import Brain
from app.main import app
from app.sessions.bridge import BrowserBridgeError, browser_bridge

BACKEND = Path(__file__).resolve().parents[1]


def _brain() -> Brain:
    b = Brain.__new__(Brain)  # no browser worker: these tests never browse
    b.pending, b.last_app, b._tab = {}, {}, None
    b._sid, b._tid = "s1", "t1"
    return b


def _snap(*elements: PageElement) -> PageSnapshot:
    return PageSnapshot(
        tab_id=1,
        url="https://shop.example.com/cart",
        title="Cart",
        elements=list(elements),
        viewport_width=1280,
        viewport_height=800,
        captured_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )


def _el(ref: str, name: str, **kw) -> PageElement:
    return PageElement(
        ref=ref, role="button", name=name, x=0, y=0, width=10, height=10, **kw
    )


# --- the W4 browser policy guards the live browser loop -------------------------


@pytest.fixture
def policy() -> BrowserTaskPolicy:
    return BrowserTaskPolicy(
        goal="check my cart", start_url="https://shop.example.com/"
    )


def test_ordinary_step_on_the_task_site_goes_ahead(policy) -> None:
    snap = _snap(_el("e1", "Show details"))
    assert _brain()._policy_stop(policy, {"action": "click", "ref": "e1"}, snap) is None


@pytest.mark.parametrize(
    ("act", "why"),
    [
        ({"action": "click", "ref": "e2"}, "pay, send, post or delete"),
        ({"action": "type", "ref": "e3", "text": "hunter2"}, "sensitive field"),
        ({"action": "navigate", "url": "https://evil.example/"}, "leaves the site"),
    ],
)
def test_risky_step_stops_and_asks_first(policy, act, why) -> None:
    b = _brain()
    snap = _snap(_el("e2", "Pay now"), _el("e3", "Password", sensitive=True))
    resp = b._policy_stop(policy, act, snap)
    assert resp is not None and resp.kind == "clarify" and why in resp.clarify
    assert "s1" in b.pending  # a "yes" would run that one step, nothing more


def test_unknown_element_and_step_limit_stop_the_task() -> None:
    b = _brain()
    snap = _snap(_el("e1", "Next"))
    tight = BrowserTaskPolicy(
        goal="page through", start_url="https://shop.example.com/", max_actions=1
    )
    assert (
        b._policy_stop(tight, {"action": "click", "ref": "e9"}, snap).kind == "answer"
    )
    assert b._policy_stop(tight, {"action": "click", "ref": "e1"}, snap) is None
    stop = b._policy_stop(tight, {"action": "click", "ref": "e1"}, snap)
    assert stop is not None and "too many steps" in stop.answer
    assert b.pending == {}


# --- closing apps uses the W4 protected list -------------------------------------


@pytest.mark.parametrize("target", ["explorer", "gnome-shell", "systemd"])
def test_close_refuses_protected_processes(target) -> None:
    resp = _brain()._close(target)
    assert resp.kind == "answer" and "protected" in resp.answer


def test_close_never_targets_jarvis_itself_or_a_protected_match(monkeypatch) -> None:
    import os

    class Proc:
        def __init__(self, pid, name):
            self.pid, self.info, self.terminated = (
                pid,
                {"pid": pid, "name": name},
                False,
            )

        def terminate(self):
            self.terminated = True

    procs = [
        Proc(os.getpid(), "spotify"),  # Jarvis's own process can't be closed
        Proc(4242, "spotify"),
        Proc(4243, "Spotify Helper"),
    ]
    fake = types.SimpleNamespace(process_iter=lambda attrs: procs, Error=Exception)
    monkeypatch.setitem(sys.modules, "psutil", fake)
    b = _brain()
    resp = b._close("spotify")
    assert resp.kind == "clarify"  # always asks first
    b.pending["s1"].run()
    assert [p.terminated for p in procs] == [False, True, True]


# --- extension errors keep the contract's names ----------------------------------


@pytest.fixture
def fake_connected(monkeypatch):
    monkeypatch.setattr(browser_bridge, "_active_socket", object())
    monkeypatch.setattr(browser_bridge, "loop", object())

    def schedule(fut):
        def run(coro, _loop):
            coro.close()
            return fut

        monkeypatch.setattr(extbrowser.asyncio, "run_coroutine_threadsafe", run)

    return schedule


def test_bridge_error_code_passes_through(fake_connected) -> None:
    fut = concurrent.futures.Future()
    fut.set_exception(BrowserBridgeError("BROWSER_DISCONNECTED", "gone"))
    fake_connected(fut)
    with pytest.raises(extbrowser.ExtensionError) as exc:
        extbrowser.perform("s1", "read_page", timeout=0.01)
    assert exc.value.code == "BROWSER_DISCONNECTED"


def test_no_answer_is_browser_action_timeout(fake_connected) -> None:
    fake_connected(concurrent.futures.Future())  # never completes
    with pytest.raises(extbrowser.ExtensionError) as exc:
        extbrowser.perform("s1", "read_page", timeout=0.01)
    assert exc.value.code == "BROWSER_ACTION_TIMEOUT"


def test_not_connected_without_the_server_loop(monkeypatch) -> None:
    monkeypatch.setattr(browser_bridge, "_active_socket", object())
    monkeypatch.setattr(browser_bridge, "loop", None)
    with pytest.raises(extbrowser.ExtensionError) as exc:
        extbrowser.perform("s1", "read_page")
    assert exc.value.code == "BROWSER_NOT_CONNECTED"


# --- health reports the real mode, contracts accept live fields ------------------


@pytest.mark.parametrize(("env", "mode"), [("", "mock"), ("1", "live")])
def test_health_reports_mock_or_live(monkeypatch, env, mode) -> None:
    monkeypatch.setenv("JARVIS_LIVE", env)
    assert TestClient(app).get("/api/health").json()["mode"] == mode


def test_page_element_link_fields_are_optional() -> None:
    old = PageElement(ref="e1", role="link", name="Docs", x=0, y=0, width=1, height=1)
    assert old.href is None and old.in_view is True
    new = PageElement(
        ref="e1",
        role="link",
        name="Docs",
        x=0,
        y=0,
        width=1,
        height=1,
        href="https://example.com/docs",
        in_view=False,
    )
    assert new.href.endswith("/docs") and new.in_view is False


# --- the live layer loads without the optional extras ----------------------------


def test_brain_imports_without_numpy_or_psutil() -> None:
    probe = (
        "import sys; sys.modules['numpy'] = None; sys.modules['psutil'] = None\n"
        "import app.live.brain, app.live.speech\n"
        "print('ok')"
    )
    out = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=BACKEND,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert out.returncode == 0 and out.stdout.strip() == "ok", out.stderr
