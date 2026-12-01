"""Your own browser (Brave/Chrome) through the Jarvis extension and the /api/bridge socket.

The bridge is asyncio; Jarvis's brain runs in a worker thread, so every call is
scheduled onto the server's event loop and waited for here.
"""

from __future__ import annotations

import asyncio
import uuid

from app.contracts.browser import BrowserAction, BrowserActionResult, PageSnapshot
from app.sessions.bridge import BrowserBridgeError, browser_bridge


class ExtensionError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def connected() -> bool:
    return browser_bridge.is_connected and browser_bridge.loop is not None


def perform(
    session_id: str, kind: str, *, timeout: float = 25.0, **fields
) -> BrowserActionResult:
    if not connected():
        raise ExtensionError("BROWSER_NOT_CONNECTED")
    action = BrowserAction(
        action_id=f"act-{uuid.uuid4().hex[:10]}",
        session_id=session_id,
        kind=kind,
        **fields,
    )
    fut = asyncio.run_coroutine_threadsafe(
        browser_bridge.perform(action, timeout_seconds=timeout), browser_bridge.loop
    )
    try:
        result = fut.result(timeout=timeout + 2)
    except BrowserBridgeError as exc:
        raise ExtensionError(exc.code) from exc
    except TimeoutError as exc:
        raise ExtensionError("BROWSER_ACTION_TIMEOUT") from exc
    if not result.ok:
        raise ExtensionError(result.error_code or "BROWSER_ACTION_FAILED")
    return result


def snapshot(session_id: str) -> PageSnapshot | None:
    return perform(session_id, "read_page").snapshot


def watch_links(snap: PageSnapshot) -> list[tuple[str, str]]:
    """YouTube videos in page order: (url, title). Skips Shorts, Mixes and playlists.

    Song results link with ``&list=RD<id>&start_radio=1`` too, so Mixes are
    recognised by their label ("Mix • …", "Playlist"), not by the URL.
    """
    order: list[str] = []
    titles: dict[str, str] = {}
    mixes: set[str] = set()
    for el in snap.elements:
        href = el.href or ""
        if "/watch?v=" not in href:
            continue
        vid = href.split("v=", 1)[1].split("&", 1)[0]
        name = el.name.strip()
        if (
            name.lower().startswith("mix")
            or "playlist" in name.lower()
            or "• mix" in name.lower()
        ):
            mixes.add(vid)
        if vid not in titles:
            order.append(vid)
            titles[vid] = ""
        good = (
            name
            and not name.replace(":", "").replace(" ", "").isdigit()
            and "now playing" not in name.lower()
        )
        if good and len(name) > len(titles[vid]):
            titles[vid] = name
    return [
        (f"https://www.youtube.com/watch?v={v}", titles[v])
        for v in order
        if v not in mixes
    ]
