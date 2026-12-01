"""Real browser control through Playwright, driving the installed Google Chrome.

Playwright's sync API must stay on one thread, so every call runs on a single
worker thread. The window is a normal visible Chrome with its own Jarvis
profile (log in to YouTube there once if you want your own feed).
"""

from __future__ import annotations

import json
import queue
import re
import shutil
import threading
from concurrent.futures import Future
from typing import Any, Callable

from app.live import data_dir

SITES = {
    "youtube": "https://www.youtube.com/",
    "google": "https://www.google.com/",
    "github": "https://github.com/",
    "gmail": "https://mail.google.com/",
    "chatgpt": "https://chatgpt.com/",
    "wikipedia": "https://www.wikipedia.org/",
    "reddit": "https://www.reddit.com/",
    "stackoverflow": "https://stackoverflow.com/",
    "stack overflow": "https://stackoverflow.com/",
    "linkedin": "https://www.linkedin.com/",
    "twitter": "https://x.com/",
    "x": "https://x.com/",
    "instagram": "https://www.instagram.com/",
    "amazon": "https://www.amazon.in/",
    "flipkart": "https://www.flipkart.com/",
    "netflix": "https://www.netflix.com/",
    "spotify": "https://open.spotify.com/",
    "maps": "https://maps.google.com/",
    "google maps": "https://maps.google.com/",
    "whatsapp": "https://web.whatsapp.com/",
    "clickup": "https://app.clickup.com/",
}

# Interactive elements the agent loop may address; refs are written into the DOM.
_SNAPSHOT_JS = r"""
() => {
  const sel = 'a[href], button, input, textarea, select, [role=button], [role=link], [role=tab], [role=menuitem], [contenteditable=true]';
  const out = [];
  let n = 0;
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4 || r.bottom < 0 || r.top > innerHeight || r.right < 0 || r.left > innerWidth) continue;
    const st = getComputedStyle(el);
    if (st.visibility === 'hidden' || st.display === 'none') continue;
    const ref = 'e' + (++n);
    el.setAttribute('data-jarvis-ref', ref);
    const type = (el.getAttribute('type') || '').toLowerCase();
    const name = (el.getAttribute('aria-label') || el.innerText || el.value || el.getAttribute('placeholder') || el.getAttribute('title') || '').trim().replace(/\s+/g, ' ').slice(0, 80);
    out.push({ref, tag: el.tagName.toLowerCase(), type, name,
      sensitive: type === 'password' || /card|cvv|otp|one-time/i.test(el.getAttribute('autocomplete') || el.name || '')});
    if (out.length >= 80) break;
  }
  return {url: location.href, title: document.title, text: document.body ? document.body.innerText.slice(0, 2500) : '', elements: out};
}
"""


def _browser_binary() -> str | None:
    import os

    env = os.getenv("JARVIS_BROWSER")
    win = []
    for base in (
        os.getenv("ProgramFiles"),
        os.getenv("ProgramFiles(x86)"),
        os.getenv("LOCALAPPDATA"),
    ):
        if base:
            win += [
                os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
            ]
    for cand in [
        env,
        *win,
        "/opt/google/chrome/chrome",
        "/usr/lib64/chromium-browser/chromium-browser",
        "/usr/lib/chromium/chromium",
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
    ]:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


# Real videos in page order: no Shorts, Mixes/playlists or ads. -> [[id, title], ...]
class BrowserUnavailable(RuntimeError):
    pass


class Browser:
    def __init__(self) -> None:
        self._jobs: queue.Queue[tuple[Callable[[Any], Any], Future]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ctx = None

    # -- worker thread ------------------------------------------------------
    def _run(self) -> None:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            while True:
                fn, fut = self._jobs.get()
                if fut.set_running_or_notify_cancel():
                    try:
                        fut.set_result(fn(self._page(pw)))
                    except Exception as exc:  # surfaced to the caller
                        fut.set_exception(exc)

    def _page(self, pw):
        if self._ctx is not None:
            try:
                pages = [p for p in self._ctx.pages if not p.is_closed()]
                if pages:
                    return pages[-1]
                return self._ctx.new_page()
            except Exception:
                self._ctx = None  # window was closed by the user
        kwargs: dict[str, Any] = {
            "headless": False,
            "chromium_sandbox": True,
            "no_viewport": True,
            "args": ["--start-maximized", "--autoplay-policy=no-user-gesture-required"],
            "ignore_default_args": ["--enable-automation"],
        }
        exe = _browser_binary()
        if not exe:
            raise BrowserUnavailable("No Chrome or Chromium found.")
        kwargs["executable_path"] = exe
        self._ctx = pw.chromium.launch_persistent_context(
            str(data_dir() / "chrome-profile"), **kwargs
        )
        pages = self._ctx.pages
        return pages[0] if pages else self._ctx.new_page()

    def call(self, fn: Callable[[Any], Any], timeout: float = 60.0) -> Any:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._run, name="jarvis-browser", daemon=True
            )
            self._thread.start()
        fut: Future = Future()
        self._jobs.put((fn, fut))
        return fut.result(timeout=timeout)

    # -- actions --------------------------------------------------------------
    def navigate(self, url: str) -> str:
        def go(page):
            page.bring_to_front()
            page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            return page.title()

        return self.call(go)

    def has_page(self) -> bool:
        return self._ctx is not None

    def current_url(self) -> str:
        return self.call(lambda page: page.url, timeout=10)

    def snapshot(self) -> dict:
        return self.call(lambda page: page.evaluate(_SNAPSHOT_JS))

    def act(self, action: dict) -> None:
        kind = action.get("action")

        def go(page):
            if kind == "navigate":
                page.goto(action["url"], wait_until="domcontentloaded", timeout=30_000)
            elif kind in {"click", "type"}:
                el = page.locator(f'[data-jarvis-ref="{action["ref"]}"]').first
                if kind == "click":
                    el.click(timeout=10_000)
                else:
                    el.fill(str(action.get("text", ""))[:2000], timeout=10_000)
                    if action.get("submit"):
                        el.press("Enter")
            elif kind == "scroll":
                page.mouse.wheel(0, int(action.get("dy", 700)))
            elif kind == "back":
                page.go_back()
            page.wait_for_timeout(1200)

        self.call(go)


def site_url(name: str) -> str | None:
    key = name.lower().strip(" .!?")
    key = re.sub(r"^(the|my)\s+", "", key)
    key = re.sub(r"\s+(website|site|page|web)$", "", key)
    if key in SITES:
        return SITES[key]
    if re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+(/\S*)?", key):
        return f"https://{key}"
    return None


def parse_agent_step(raw: str) -> dict:
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("action") not in {
        "click",
        "type",
        "navigate",
        "scroll",
        "back",
        "done",
        "ask",
    }:
        raise ValueError("bad step")
    return data
