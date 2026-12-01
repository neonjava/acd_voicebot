"""The browser bridge over a real WebSocket served by uvicorn on 127.0.0.1.

The other bridge tests use an in-memory socket. This one starts the real app
server, so it fails if uvicorn cannot serve WebSockets (no `websockets` library)
or if the wire format the extension speaks (hello, action, result) drifts.
"""

import asyncio
import json
import socket
import threading
import time

import pytest
import uvicorn
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from app.config import settings
from app.contracts.browser import BrowserAction
from app.main import app
from app.sessions.bridge import BrowserBridgeError, browser_bridge

TOKEN = "live-bridge-token-456"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr(settings, "launch_token", TOKEN)
    browser_bridge.reset_for_tests()
    port = _free_port()
    srv = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    holder: dict = {}

    def run() -> None:
        loop = asyncio.new_event_loop()
        holder["loop"] = loop
        loop.run_until_complete(srv.serve())

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not srv.started:
        assert thread.is_alive() and time.monotonic() < deadline, "server did not start"
        time.sleep(0.02)
    yield f"ws://127.0.0.1:{port}/api/bridge", holder["loop"]
    srv.should_exit = True
    thread.join(timeout=10)
    browser_bridge.reset_for_tests()


def _wait_connected(expected: bool) -> None:
    deadline = time.monotonic() + 5
    while browser_bridge.is_connected is not expected:
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_extension_round_trip_over_a_real_socket(server) -> None:
    url, loop = server
    with connect(url) as ws:
        ws.send(json.dumps({"type": "hello", "token": TOKEN, "version": "1.0.0"}))
        _wait_connected(True)
        action = BrowserAction(action_id="a1", session_id="s1", kind="read_page")
        pending = asyncio.run_coroutine_threadsafe(
            browser_bridge.perform(action, timeout_seconds=5), loop
        )
        sent = json.loads(ws.recv(timeout=5))
        assert sent == {"type": "action", "action": action.model_dump(mode="json")}
        ws.send(
            json.dumps(
                {
                    "type": "result",
                    "result": {"action_id": "a1", "ok": True, "error_code": None},
                }
            )
        )
        result = pending.result(timeout=5)
        assert result.action_id == "a1" and result.ok
    _wait_connected(False)
    gone = asyncio.run_coroutine_threadsafe(browser_bridge.perform(action), loop)
    with pytest.raises(BrowserBridgeError) as exc:
        gone.result(timeout=5)
    assert exc.value.code == "BROWSER_NOT_CONNECTED"


def test_wrong_token_is_closed_by_the_real_server(server) -> None:
    url, _loop = server
    with connect(url) as ws:
        ws.send(json.dumps({"type": "hello", "token": "wrong", "version": "1.0.0"}))
        with pytest.raises(ConnectionClosed) as exc:
            ws.recv(timeout=5)
    assert exc.value.rcvd is not None and exc.value.rcvd.code == 1008
    assert not browser_bridge.is_connected
