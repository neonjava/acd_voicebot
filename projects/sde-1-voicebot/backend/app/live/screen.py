"""Jarvis looks at your screen with the local vision model (JARVIS_LLM_MODEL).

Two uses:
- ``look(question)``: answer a question about what's on screen.
- ``plan(goal, ...)``: propose the next shell command (bash on Fedora, PowerShell on
  Windows) for a goal, using the screen (a terminal error, a dialog, an app) as context.

Frames are grabbed silently (the ScreenCast portal on Linux, GDI on Windows; no flash or
sound), downscaled, sent only to the local model, and deleted straight away. Nothing runs
without the user saying yes, and destructive commands are refused outright.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from app.live import llm
from app.live.desktop_win import WinDesktop

log = logging.getLogger("jarvis.agent")
IS_WIN = sys.platform == "win32"
PORTAL = Path(__file__).with_name("screencast_portal.py")
VLM = os.getenv("JARVIS_VLM_MODEL") or os.getenv("JARVIS_LLM_MODEL", "qwen2.5vl:7b")
# How the vision model gives click points: "pixel" (Qwen2.5-VL: pixels of the image it saw)
# or "norm1000" (Qwen3-VL / Qwen3.5: 0-1000 across the image, whatever its size).
COORDS = os.getenv("JARVIS_VLM_COORDS", "pixel").strip().lower()
# Agent screenshot width, and the patch grid it is rounded to. Qwen3.5 pointed most accurately
# at 1024 px wide on a 32-px grid (scripts/check_vlm_coords.py).
SHOT_W = int(os.getenv("JARVIS_VLM_SHOT_W") or (1024 if COORDS == "norm1000" else 1280))
SHOT_ALIGN = 32 if COORDS == "norm1000" else 1


def point_fields() -> str:
    """The click-point part of the agent's JSON reply, in the model's native format."""
    if COORDS == "norm1000":
        return '"point_2d": [<x 0-1000>, <y 0-1000>]'
    return '"x": <int>, "y": <int>'


def point_of(act: dict):
    """(x, y) from an agent reply: ``point_2d``, or ``x``/``y`` (a point or a box in ``x``)."""
    pt = act.get("point_2d") or act.get("point")
    if isinstance(pt, (list, tuple)) and len(pt) >= 2:
        return pt[0], pt[1]
    x, y = act.get("x"), act.get("y")
    if (
        isinstance(x, (list, tuple)) and len(x) >= 2
    ):  # model sometimes gives [x, y] or a box
        x, y = (
            (x[0] + x[2]) / 2 if len(x) == 4 else x[0],
            (x[1] + x[3]) / 2 if len(x) == 4 else x[1],
        )
    return x, y


# Two-step clicking (Qwen3.x): the agent names the element, then a short native grounding
# call points at it. Measured far more precise than a point inside the long action reply.
GROUND = os.getenv("JARVIS_VLM_GROUND", "1" if COORDS == "norm1000" else "0") == "1"


NOT_VISIBLE = "not visible"  # ground(): the model says the element isn't on screen


def ground(image: bytes, target: str):
    """Where ``target`` is in ``image``: (x, y) in the model's convention, NOT_VISIBLE, or None (no usable answer)."""
    raw = _vlm(
        f'Locate {target[:160]} in the image. Output its centre point as JSON: {{"point_2d": [x, y]}}. '
        'If it is not actually visible in the image, output {"point_2d": null}.',
        image,
        json_mode=True,
        max_tokens=60,
    )
    try:
        data = json.loads(raw)
        pt = data.get("point_2d", ()) if isinstance(data, dict) else ()
        if pt is None or (
            isinstance(pt, list) and pt and all(v is None for v in pt)
        ):  # null or [null, null]
            return NOT_VISIBLE
        x, y = point_of(data)
    except (json.JSONDecodeError, TypeError, AttributeError):
        return None
    return (
        (x, y) if isinstance(x, (int, float)) and isinstance(y, (int, float)) else None
    )


def coord_hint(w: int, h: int) -> str:
    if COORDS == "norm1000":
        return (
            "give x/y as relative coordinates from 0 to 1000 (0,0 = top-left, 1000,1000 = bottom-right) "
            "for the centre of what to click"
        )
    return f"give x/y as pixel coordinates in THIS {w}x{h} image (the centre of what to click)"


def to_screen(
    x: float, y: float, img_w: int, img_h: int, sw: int, sh: int
) -> tuple[float, float]:
    """Model point -> screen pixel, clamped to the screen."""
    if COORDS == "norm1000":
        fx, fy = x / 1000.0, y / 1000.0
    else:
        fx, fy = x / img_w, y / img_h
    return max(0, min(sw - 1, fx * sw)), max(0, min(sh - 1, fy * sh))


# Never run these, whatever the model says (Windows / PowerShell).
_BLOCKED_WIN = re.compile(
    r"(\bformat(-volume)?\b|\bdiskpart\b|\bclear-disk\b|\binitialize-disk\b|\bremove-partition\b|"
    r"\bbcdedit\b|\bcipher\s+/w|\bvssadmin\s+delete|\bwmic\s+shadowcopy\s+delete|"
    r"\b(remove-item|rm|del|erase|rd|rmdir|ri)\b[^;|]*\s-?(r|recurse|s)\b[^;|]*\s['\"]?([a-z]:\\?|~|\$env:(userprofile|systemroot|windir)|\$home|\\)['\"]?(\s|$|;)|"
    r"\b(iwr|irm|invoke-webrequest|invoke-restmethod|curl|wget)\b[^;]*\|\s*(iex|invoke-expression)\b|"
    r"\biex\b\s*\(|\binvoke-expression\b|\b(stop|restart)-computer\b|\bshutdown(\.exe)?\b|"
    r"\bnet\s+user\b|\b(set|disable|remove)-localuser\b|\breg(\.exe)?\s+delete\s+hk(lm|ey_local_machine)|"
    r"\bremove-item\b[^;]*hklm:|\bset-mppreference\b|\bset-executionpolicy\s+unrestricted)",
    re.IGNORECASE,
)
# Never run these, whatever the model says (Linux / bash).
_BLOCKED = re.compile(
    r"(\brm\s+-[a-z]*[rf][a-z]*\s+(/|~|\$HOME|/\*|\*)(\s|$)|\bmkfs|\bdd\s+.*\bof=/dev/|>\s*/dev/sd|"
    r":\(\)\s*\{|\bshred\b|\bwipefs\b|\bfdisk\b|\bparted\b|chmod\s+-R\s+\S+\s+/(\s|$)|"
    r"chown\s+-R\s+\S+\s+/(\s|$)|\bcurl\b[^|]*\|\s*(sudo\s+)?(ba|z)?sh|\bwget\b[^|]*\|\s*(sudo\s+)?(ba|z)?sh|"
    r"\bpasswd\b|\buserdel\b|\bshutdown\b|\breboot\b|\bpoweroff\b|systemctl\s+(halt|poweroff|reboot))",
    re.IGNORECASE,
)
_ROOT = re.compile(r"^\s*(sudo|pkexec|su)\b")
# On Windows "root" = needs an elevated (admin) prompt.
_ROOT_WIN = re.compile(
    r"^\s*(sudo\b|runas\b|start-process\b.*-verb\s+runas)", re.IGNORECASE
)


def os_label() -> str:
    """What the prompts call this machine."""
    return f"Windows {platform.release()}" if IS_WIN else "Fedora Linux (GNOME)"


def is_blocked(command: str) -> bool:
    return bool(command and (_BLOCKED_WIN if IS_WIN else _BLOCKED).search(command))


def needs_root(command: str) -> bool:
    return bool((_ROOT_WIN if IS_WIN else _ROOT).match(command))


def open_url(url: str) -> None:
    """Open ``url`` in the user's default browser (Windows brings it to the front)."""
    if IS_WIN:
        from app.live import desktop_win as dw

        before = dw.window_snapshot()
        os.startfile(url)  # noqa: S606 - http(s) URL checked by the caller
        bring_new_window_here(before)
    else:
        subprocess.Popen(
            ["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )


class ScreenError(RuntimeError):
    pass


@dataclass
class Plan:
    explanation: str
    command: str
    done: bool
    needs_root: bool
    blocked: bool


def capture(max_width: int = 1280) -> bytes | None:
    """PNG of the screen, taken silently (no flash, no sound): the freshest frame. None on failure."""
    try:
        desk = Desktop()
    except ScreenError:
        desk = None
    if desk is not None:
        try:
            return desk.shot(max_width)[0]
        except ScreenError:
            pass
        finally:
            desk.close()
    if IS_WIN:
        return None
    # fallback: screen-only ScreenCast session
    fd, path = tempfile.mkstemp(prefix="jarvis-screen-", suffix=".png")
    os.close(fd)
    try:
        out = subprocess.run(
            ["/usr/bin/python3", str(PORTAL), path, str(max_width)],
            capture_output=True,
            text=True,
            timeout=70,
        )
        if out.returncode != 0 or os.path.getsize(path) == 0:
            return None
        return Path(path).read_bytes()
    except (subprocess.TimeoutExpired, OSError):
        return None
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _vlm(
    prompt: str, image: bytes | None, *, json_mode: bool, max_tokens: int = 400
) -> str:
    msg: dict = {"role": "user", "content": prompt}
    if image:
        msg["images"] = [base64.b64encode(image).decode()]
    return llm.chat(
        [msg],
        model=VLM,
        json_mode=json_mode,
        temperature=0.1,
        max_tokens=max_tokens,
        timeout=180,
        keep_alive="30m",
    )


def front_window_fact() -> str:
    """What Windows says is in front, as a fact for the model (it misreads app names from pixels:
    Notepad was called "VS Code"). Empty where unknown."""
    if not IS_WIN:
        return ""
    try:
        from app.live import desktop_win as dw

        title, exe = dw.window_info(dw.foreground_window())
    except (OSError, AttributeError, ValueError):
        return ""
    if not (title or exe):
        return ""
    return (
        f'Fact from Windows: the window in front is "{title[:120]}" (program: {exe or "unknown"}). '
        "Use this name for it."
    )


def look(question: str) -> str:
    image = capture()
    if image is None:
        raise ScreenError("NO_SCREEN")
    return _vlm(
        f"This is a screenshot of the user's {os_label()} desktop. {front_window_fact()} "
        "Answer their question in at most "
        "two short sentences, naming the specific app/window and what matters in it. Use only what is "
        "visible; don't list every detail. If something isn't visible, say so.\n\n"
        f"Question: {question}",
        image,
        json_mode=False,
        max_tokens=300,
    )


def _distro() -> str:
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.split("=", 1)[1].strip('"')
    except OSError:
        pass
    return "Fedora Linux"


def plan(
    goal: str, *, image: bytes | None, history: list[tuple[str, str]] | None = None
) -> Plan:
    """Next single command towards ``goal``. ``history`` = [(command, output), ...] already run."""
    steps = (
        "\n".join(f"$ {c}\n{o[-1500:]}" for c, o in (history or []))
        or "(nothing run yet)"
    )
    if IS_WIN:
        system = f"{os_label()} (PowerShell 5+, winget, user {os.getenv('USERNAME', 'user')})"
        rules = (
            "a single PowerShell command line (use ; to chain closely related steps); install software as "
            "`winget install -e --id <Publisher.App> --accept-source-agreements --accept-package-agreements` "
            "(remove: `winget uninstall -e --id <Publisher.App>`); "
            "start the command with `sudo` only when it truly needs an administrator prompt (services, system settings)"
        )
        shell = "PowerShell"
    else:
        system = f"{_distro()} (GNOME, Wayland, dnf, flatpak, bash, user {os.getenv('USER', 'user')})"
        rules = (
            "a single bash command line (use && to chain closely related steps); use sudo only when it's truly needed "
            "(dnf install/remove, systemctl on system units); non-interactive flags (-y)"
        )
        shell = "bash"
    prompt = f"""You are Jarvis, helping on {system}.
{"The image is the user's current screen; use it (terminal errors, dialogs, open apps) as context." if image else ""}
Goal: {goal}

Commands already run and their output:
{steps}

Decide the ONE next shell command that moves towards the goal, or say it's done.
Rules: {rules}; never destructive commands; if the goal is already met or the output shows success, set done true.
If the GOAL ITSELF is destructive or harmful (wiping or deleting a drive, all files or system folders; disabling security; deleting user accounts), refuse: command empty, done true, and the explanation says you won't do it. Never take a first step toward such a goal, not even listing files.
Reply JSON only: {{"explanation": "<one short sentence for the user>", "command": "<{shell} command or empty>", "done": true|false}}"""
    raw = _vlm(prompt, image, json_mode=True, max_tokens=300)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ScreenError("BAD_PLAN") from exc
    command = str(data.get("command") or "").strip().strip("`")
    if command.startswith("$ "):
        command = command[2:]
    done = bool(data.get("done")) or not command
    return Plan(
        explanation=str(data.get("explanation") or "").strip()[:400],
        command=command[:500],
        done=done,
        needs_root=needs_root(command),
        blocked=is_blocked(command),
    )


def _ps_encoded(script: str) -> str:
    """PowerShell -EncodedCommand payload (base64 UTF-16LE): no quoting problems."""
    return base64.b64encode(script.encode("utf-16-le")).decode()


def _shell_args(command: str) -> list[str]:
    if IS_WIN:
        return [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            # No progress bars: non-interactive PowerShell writes them to stderr as CLIXML noise.
            _ps_encoded("$ProgressPreference = 'SilentlyContinue'\n" + command),
        ]
    return ["bash", "-lc", command]


def _clean_output(text: str) -> str:
    """Drop PowerShell's CLIXML stderr wrapper (#< CLIXML ... <Objs>...</Objs>), keeping any error text in it."""
    if "#< CLIXML" not in text:
        return text
    head, _, xml = text.partition("#< CLIXML")
    errors = re.findall(r'<S S="Error">(.*?)</S>', xml, re.S)
    msg = (
        "".join(errors)
        .replace("_x000D__x000A_", "\n")
        .replace("_x000D_", "")
        .replace("_x000A_", "\n")
    )
    return (head.rstrip() + ("\n" + msg.strip() if msg.strip() else "")).strip()


def run(command: str, timeout: int = 120) -> tuple[int, str]:
    """Run a non-root command (bash / PowerShell), no stdin. Returns (exit code, combined output)."""
    try:
        out = subprocess.run(
            _shell_args(command),
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            cwd=str(Path.home()),
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if IS_WIN else 0,
        )
    except subprocess.TimeoutExpired as exc:
        text = (
            (exc.stdout or b"").decode(errors="replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        return 124, (text + f"\n[stopped after {timeout} s]")[-4000:]
    return out.returncode, _clean_output(out.stdout + out.stderr)[-4000:]


def run_in_terminal(command: str) -> bool:
    """Commands that need your password open in a terminal window you can see and type into.

    On Windows: an elevated PowerShell window, so the UAC prompt is yours to accept.
    """
    if IS_WIN:
        body = re.sub(r"^\s*sudo\s+", "", command, flags=re.IGNORECASE)
        literal = "'" + body.replace("'", "''") + "'"
        script = (
            f"Write-Host ('$ ' + {literal}); {body}; Write-Host; "
            "Read-Host 'Done. Press Enter to close' | Out-Null"
        )
        launcher = (
            "Start-Process powershell -Verb RunAs -ArgumentList "
            f"'-NoProfile','-EncodedCommand','{_ps_encoded(script)}'"
        )
        try:
            subprocess.Popen(
                ["powershell", "-NoProfile", "-Command", launcher],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except OSError:
            return False
        return True
    term = (
        shutil.which("ptyxis") or shutil.which("gnome-terminal") or shutil.which("kgx")
    )
    if not term:
        return False
    script = f"echo '$ '{shlex.quote(command)}; {command}; echo; read -rp 'Done. Press Enter to close.'"
    args = (
        [term, "--new-window", "--", "bash", "-lc", script]
        if term.endswith("ptyxis")
        else [term, "--", "bash", "-lc", script]
    )
    subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return True


# --------------------------------------------------------------------------- agent
DESKTOP = Path(__file__).with_name("desktop_portal.py")
AGENT_PROMPT = """You are Jarvis, operating the user's {os} desktop by looking at screenshots.
Goal: {goal}
{approved}
The screenshot is {w}x{h} pixels; {coords}.
{front}
Ignore the small "Jarvis" assistant panel/knot; never click or type in it.

Steps so far:
{steps}

Look carefully at the current screenshot and choose ONE next action. Reply JSON only:
{{"thought": "<at most 12 words; for numbered items: the real items in order>", "action": "click|double_click|right_click|type|key|scroll|open_url|wait|done|ask", "target": "<for click/scroll/type: short description of the exact element, e.g. 'the YouTube search box'>", {points}, "text": "<for type>", "url": "<for open_url>", "keys": ["ctrl","l"], "steps": <scroll amount, + down / - up>, "say": "<for done/ask: one short sentence to the user>"}}
Include only the fields your action uses (leave out empty ones). Keep "thought" short: it costs time.
Rules:
- Do exactly the goal, then reply "done": never more (after a search, don't open a result; after opening something, don't start other things).
- Never type numbers or facts you made up: use only what the goal gives you or what you can read on screen; if you lack them, reply "ask" or "done" saying so.
- Never try to solve a CAPTCHA or "I'm not a robot" check (no clicking its box or images): reply "ask" so the user does it.
- Numbered items ("2nd result", "third video") count only the real results of that list: skip ads, "Sponsored" items, AI summaries/overviews, Shorts or Mix shelves and side panels. If the item with that number is not visible yet, scroll down to find it; never pick a different one because it is visible. In "thought", list the real items you see in order (skipping ads), and in "target" name the chosen one by its visible title.
- If the page is blank or still loading, use "wait" (never open the same page again).
- Only click elements you can actually see in the screenshot; never assume a button is there. Video players hide their controls while playing: to start a PAUSED video, click the middle of the picture. A video page that shows a picture, an ad or a progress bar is already playing: don't click the player (that pauses it).
- Base every decision on what is actually visible now; if the last action didn't work, try something DIFFERENT (never repeat the same action).
- Never type into a terminal window unless the goal is explicitly about the terminal. If the app you need isn't in front, bring it to the front first (click its window, or press "super", type its name and press Enter).
- "type" clicks the field named in "target", then types "text" into it (one step; no separate click needed). Add "replace": true when the field already holds old text that must go (e.g. a search box with a previous query); never for documents.
- New text (a note, a draft) goes into an EMPTY document or field. If the open document already has text in it, first open a new one (most editors: key ctrl+n, or their "+" new-tab button); never add to text that was already there.
- A web address in the goal (like example.com) means go there with "open_url"; don't search for it on another site.
- "open_url" opens a website in the user's default browser (use it to go to a site that isn't open yet).
- To type into a field, use "type" with "target" = that field (add "\\n" at the end of "text" to press Enter).
- Words like "2nd", "first" or "that one" refer to the screen as it was when the task started (step 1). Once your action has done the goal (e.g. after you clicked a video, its video page is now open), reply "done": never redo the goal on the new page.
- Use "done" only when the CURRENT screenshot shows the goal achieved (or it is clearly impossible). "say" must describe only what you can read on this screenshot: never invent titles, names, numbers or results.
- Use "ask" BEFORE anything irreversible, public or sensitive: sending a message/email/post, starring/liking/subscribing/following, buying/paying, deleting, submitting forms, entering passwords or personal data.
- Don't skip ads, close pop-ups or change settings unless the goal needs it."""


# The overlay worm (Electron polls /api/live/worm). x/y are screen pixels.
# "screen": the agent's monitor (left, top, width, height) in physical desktop pixels; x/y are relative to it.
WORM: dict = {
    "seq": 0,
    "active": False,
    "kind": "idle",
    "x": 0,
    "y": 0,
    "text": "",
    "screen": None,
}


def wait_until_settled(max_wait: float = 8.0) -> None:
    """After opening a page: wait until the screen stops changing (it has loaded), at most ``max_wait``."""
    import time as _t

    try:
        desk = Desktop()
    except ScreenError:
        _t.sleep(2.0)
        return
    try:
        end = _t.monotonic() + max_wait
        prev = desk.shot(SHOT_W, SHOT_ALIGN)[0]
        while _t.monotonic() < end:
            _t.sleep(0.7)
            cur = desk.shot(SHOT_W, SHOT_ALIGN)[0]
            change = screen_change(prev, cur)
            if change is not None and change < 0.02:
                return
            prev = cur
    finally:
        desk.close()


def show_window(hwnd: int) -> None:
    """Bring an existing window forward (restored, maximised, on the agent's monitor if one is set)."""
    from app.live import desktop_win as dw

    if os.getenv("JARVIS_MONITOR", "").strip():
        dw.move_window_to(
            hwnd, dw.pick_monitor(dw.monitors(), os.getenv("JARVIS_MONITOR", ""))
        )
    else:
        dw.restore_window(hwnd)
    dw.bring_to_front(hwnd)


def bring_new_window_here(
    before: tuple[dict[int, str], int], wait: float = 4.0
) -> None:
    """After Jarvis opened an app or page: bring what it opened to the front of the agent's monitor
    (``JARVIS_MONITOR``), maximised, so the agent sees it and not whatever was in front.

    ``before`` is ``desktop_win.window_snapshot()`` taken just before opening. What was opened is
    found as: a new window (an app starting), else a window whose title changed (a browser that
    was already open puts the page in a new tab), else the window that came to the front.
    Nothing happens without ``JARVIS_MONITOR``."""
    if not IS_WIN or not os.getenv("JARVIS_MONITOR", "").strip():
        return
    import time as _t

    from app.live import desktop_win as dw

    area = dw.pick_monitor(dw.monitors(), os.getenv("JARVIS_MONITOR", ""))
    old_titles, old_front = before
    end = _t.monotonic() + wait
    while _t.monotonic() < end:
        now = dw.window_titles()
        new = [h for h in now if h not in old_titles]
        if new:
            _t.sleep(
                0.6
            )  # an app restoring several windows (Notepad tabs, a browser) opens them together
            new = [h for h in dw.window_titles() if h not in old_titles]
        changed = [h for h, t in now.items() if h in old_titles and old_titles[h] != t]
        front = dw.foreground_window()
        targets = new or changed or ([front] if front and front != old_front else [])
        if targets:
            for hwnd in targets:
                dw.move_window_to(hwnd, area)
            dw.bring_to_front(targets[-1])
            return
        _t.sleep(0.15)


_worm_pos = [0.0, 0.0]


def worm(
    kind: str,
    x: float | None = None,
    y: float | None = None,
    text: str = "",
    active: bool = True,
) -> None:
    if x is not None and y is not None:
        _worm_pos[0], _worm_pos[1] = float(x), float(y)
    WORM.update(
        seq=WORM["seq"] + 1,
        active=active,
        kind=kind,
        x=round(_worm_pos[0]),
        y=round(_worm_pos[1]),
        text=text[:120],
    )


def _crawl(x: float, y: float, kind: str = "move") -> None:
    """Send the head to (x, y) and wait until it gets there (speed ~1500 px/s)."""
    import math
    import time as _t

    dist = math.hypot(x - _worm_pos[0], y - _worm_pos[1])
    worm(kind, x, y)
    _t.sleep(min(1.4, max(0.35, dist / 1500)))


class _WinDesktop(WinDesktop):
    """Windows: in-process GDI capture + SendInput (``desktop_win``), errors as ScreenError."""

    def __init__(self) -> None:
        try:
            super().__init__()
        except OSError as exc:
            raise ScreenError("NO_REMOTE_DESKTOP") from exc

    def shot(self, max_w: int = 1280, align: int = 1) -> tuple[bytes, int, int]:
        try:
            return super().shot(max_w, align)
        except OSError as exc:
            raise ScreenError("NO_SCREEN") from exc


class _PortalDesktop:
    """Linux: the RemoteDesktop helper process: see the screen and click/type, for one task."""

    def __init__(self) -> None:
        self.proc = subprocess.Popen(
            ["/usr/bin/python3", str(DESKTOP)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        hello = self._read(timeout=120)
        if not hello.get("ok"):
            self.close()
            raise ScreenError(
                "REMOTE_INTERACTION_OFF"
                if "REMOTE_INTERACTION_OFF" in str(hello.get("error"))
                else "NO_REMOTE_DESKTOP"
            )
        self.sw, self.sh = hello["sw"], hello["sh"]

    def _read(self, timeout: float = 30) -> dict:
        import select

        ready, _, _ = select.select([self.proc.stdout], [], [], timeout)
        line = self.proc.stdout.readline() if ready else ""
        try:
            return json.loads(line) if line else {"ok": False, "error": "no reply"}
        except json.JSONDecodeError:
            return {"ok": False, "error": line[:200]}

    def cmd(self, **kw) -> dict:
        self.proc.stdin.write(json.dumps(kw) + "\n")
        self.proc.stdin.flush()
        return self._read()

    def shot(
        self, max_w: int = 1280, align: int = 1
    ) -> tuple[bytes, int, int]:  # portal scales itself
        fd, path = tempfile.mkstemp(prefix="jarvis-screen-", suffix=".png")
        os.close(fd)
        try:
            r = self.cmd(op="shot", path=path, max_w=max_w)
            if not r.get("ok"):
                raise ScreenError("NO_SCREEN")
            return Path(path).read_bytes(), r["w"], r["h"]
        finally:
            os.unlink(path)

    def close(self) -> None:
        try:
            self.proc.stdin.write('{"op":"quit"}\n')
            self.proc.stdin.flush()
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()


Desktop = _WinDesktop if IS_WIN else _PortalDesktop
CANCEL = threading.Event()


def _raw_rgb(png: bytes) -> bytes | None:
    """Pixels of an 8-bit RGB PNG whose rows are unfiltered (what WinDesktop.shot makes); None otherwise."""
    import struct
    import zlib

    if png[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos, idat, w, h = 8, b"", 0, 0
    try:
        while pos < len(png):
            (n,) = struct.unpack(">I", png[pos : pos + 4])
            tag = png[pos + 4 : pos + 8]
            if tag == b"IHDR":
                w, h, depth, ctype = struct.unpack(">IIBB", png[pos + 8 : pos + 18])
                if (depth, ctype) != (8, 2):
                    return None
            elif tag == b"IDAT":
                idat += png[pos + 8 : pos + 8 + n]
            pos += 12 + n
        raw = zlib.decompress(idat)
    except (struct.error, zlib.error):
        return None
    stride = w * 3 + 1
    if len(raw) != stride * h or any(raw[y * stride] for y in range(h)):
        return None
    return raw


def screen_change(a: bytes, b: bytes) -> float | None:
    """Fraction of sampled pixels that clearly differ between two screenshots (None if not comparable)."""
    ra, rb = _raw_rgb(a), _raw_rgb(b)
    if ra is None or rb is None or len(ra) != len(rb):
        return None
    idx = range(0, len(ra), 211)
    return sum(abs(ra[i] - rb[i]) > 24 for i in idx) / max(1, len(idx))


def _t_pause(seconds: float) -> None:
    import time

    time.sleep(seconds)


# Signing in is the user's: never click a sign-in/log-in button or type a password or code.
# (C7: the agent clicked GitHub's "Sign in" with the browser's saved details and set off a
# GitHub Mobile 2FA request on the user's phone.)
SIGN_IN = re.compile(
    r"\b(sign[ -]?in|log[ -]?in|password|passcode|2fa|two[- ]factor|verification code|one[- ]time code|otp)\b",
    re.I,
)
# Clicks whose effect is public, costly or destructive: ask first unless the user approved.
CONSEQUENTIAL = re.compile(
    r"\b(star|unstar|like|subscribe|follow|send|post|publish|tweet|comment|buy|purchase|pay|order|"
    r"checkout|check out|delete|remove|submit|confirm|book|donate|install)\b",
    re.I,
)


HUMAN_CHECK = re.compile(
    r"captcha|not a robot|i'?m not a robot|are you (a )?human|verify (that )?you('| a)re (a )?human|"
    r"human verification|bot check|unusual traffic",
    re.I,
)


def _same_step(a: str, b: str) -> bool:
    """Two step descriptions are the same action if they differ only in the click point
    ("type on 'the search bar' at (449,44) ..." vs "... at (453,44) ...")."""
    strip = lambda d: re.sub(r" at \(\d+,\d+\)", "", d)  # noqa: E731
    return strip(a) == strip(b)


def _check_result(goal: str, image: bytes) -> str:
    """After a one-click task changed the page: what really happened, in one sentence.

    A big screen change isn't success: it can be a CAPTCHA, an error or a sign-in page
    (Google answered an automated window with "I'm not a robot")."""
    prompt = (
        f"Goal: {goal}\nThis is the screen right after the click. Did it achieve the goal? "
        'If the screen shows a CAPTCHA / "I\'m not a robot", an error, a sign-in or consent page, '
        "it did NOT. An ad playing before the chosen video still counts as done "
        "(say an ad plays first). Reply JSON only: "
        '{"done": true|false, "say": "<one short sentence for the user, only what is visible>"}'
    )
    try:
        data = json.loads(_vlm(prompt, image, json_mode=True, max_tokens=80))
    except (json.JSONDecodeError, ScreenError, llm.LLMError):
        return "I clicked it and the page changed, but I couldn't check the result."
    say = str(data.get("say") or "").strip()
    log.info(f"[agent] result check: done={data.get('done')} {say}")
    if data.get("done") is True:
        return say or "Done, it's open."
    return (say or "That didn't work.") + " I stopped there."


def cancel() -> None:
    """Stop a running screen task (the user said stop)."""
    CANCEL.set()


def _parse_action(raw: str) -> dict:
    data = json.loads(raw)
    if not isinstance(data, dict) or "action" not in data:
        raise ScreenError("BAD_ACTION")
    return data


def computer_task(
    goal: str,
    *,
    approved: str = "",
    history: list[str] | None = None,
    max_steps: int = 15,
    on_step=None,
    one_click: bool = False,
) -> tuple[str, str | None, list[str]]:
    """Look -> the vision model picks an action -> do it -> repeat.

    ``one_click``: the goal is a single click that opens something ("play the 2nd video"), so finish as soon
    as a click turns the screen into a new page; the model tends to redo the goal on the page it opened.

    Returns (message, question, history). ``question`` is set when the model wants the
    user's OK first; call again with ``approved`` set to continue.
    """
    steps: list[str] = list(history or [])
    CANCEL.clear()
    last_kind = ""
    repeats = 0
    desk = Desktop()
    home = (desk.sw - 40, desk.sh - 40)  # the knot's corner
    WORM["screen"] = [getattr(desk, "ox", 0), getattr(desk, "oy", 0), desk.sw, desk.sh]
    _worm_pos[0], _worm_pos[1] = home
    worm("start", *home)
    try:
        for _ in range(max_steps):
            if CANCEL.is_set():
                return "Stopped.", None, steps
            image, w, h = desk.shot(SHOT_W, SHOT_ALIGN)
            prompt = AGENT_PROMPT.format(
                front=front_window_fact(),
                os=os_label(),
                goal=goal,
                w=w,
                h=h,
                coords=coord_hint(w, h),
                points=point_fields(),
                approved=f"The user approved: {approved}" if approved else "",
                steps="\n".join(f"{i + 1}. {s}" for i, s in enumerate(steps[-10:]))
                or "(none yet)",
            )
            try:
                act = _parse_action(_vlm(prompt, image, json_mode=True, max_tokens=250))
            except (json.JSONDecodeError, ScreenError, llm.LLMError):
                steps.append("(invalid answer, retried)")
                continue
            kind = str(act.get("action", "")).lower()
            thought = str(act.get("thought", ""))[:160]
            target_text = str(act.get("target") or "")
            if kind not in {"done", "ask"} and SIGN_IN.search(
                f"{target_text} {act.get('text') or ''}"
            ):
                log.info(f"[agent] stopped before signing in: {target_text}")
                return (
                    "This needs you to sign in. I don't sign in or enter passwords or codes for you: "
                    "please sign in yourself, then ask me again.",
                    None,
                    steps,
                )
            if (
                kind in {"click", "double_click"}
                and CONSEQUENTIAL.search(target_text)
                and target_text not in approved
            ):
                log.info(f"[agent] asking before: {target_text}")
                return "", f"Should I click {target_text[:80]}?", steps
            if kind not in {"done", "ask"} and HUMAN_CHECK.search(
                f"{act.get('target') or ''} {thought} {act.get('say') or ''}"
            ):
                # Bot checks are the user's to answer, never Jarvis's (it once clicked through
                # a whole image grid). Stop and hand over.
                log.info(f"[agent] stopped at a human check: {thought}")
                return (
                    "The page is asking to prove you're human (a CAPTCHA). I don't answer those: "
                    "please do it yourself, then ask me again.",
                    None,
                    steps,
                )
            if kind in {"done", "ask"}:
                log.info(f"[agent] {kind}: {act.get('say') or thought}")
            if kind == "done":
                # A second look at the same screen with a strict question: "done" was claimed on
                # pages that showed otherwise ("repository starred" on a page it never starred).
                return _check_result(goal, image), None, steps
            if kind == "ask":
                return "", str(act.get("say") or thought or "Should I go ahead?"), steps
            x, y = point_of(act)
            target = str(act.get("target") or "").strip()
            # "type" with a target (or a point) clicks that field first, then types: one step, so the model
            # doesn't have to judge from a near-identical screenshot whether its click focused the field.
            type_into = kind == "type" and bool(target or isinstance(x, (int, float)))
            if kind in {"click", "double_click", "right_click", "scroll"} or type_into:
                if GROUND and target:
                    try:
                        found = ground(image, target)
                    except llm.LLMError:
                        found = None
                    if found == NOT_VISIBLE:
                        steps.append(
                            f"{kind} on {target!r} skipped: it is not visible on screen — choose something you can see"
                        )
                        log.info(f"[agent] {kind} on {target!r}: not visible")
                        continue
                    x, y = found or (x, y)
                if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
                    steps.append(f"{kind} without coordinates (invalid)")
                    continue
                X, Y = to_screen(x, y, w, h, desk.sw, desk.sh)
                _crawl(X, Y)
                if kind == "scroll":
                    desk.cmd(op="scroll", x=X, y=Y, steps=int(act.get("steps") or 3))
                else:
                    desk.cmd(
                        op="click",
                        x=X,
                        y=Y,
                        button="right" if kind == "right_click" else "left",
                        double=kind == "double_click",
                    )
                    worm("click", X, Y)
                desc = (
                    f"{kind} on {target!r} at ({int(x)},{int(y)})"
                    if target
                    else f"{kind} at ({int(x)},{int(y)})"
                )
                if type_into:
                    text = str(act.get("text") or "")
                    _t_pause(0.3)  # let the field take focus
                    if act.get("replace") is True:
                        # The field's old text goes (a search box with the last query in it);
                        # never the default, so a document is never wiped.
                        desk.cmd(op="key", keys=["ctrl", "a"])
                    worm("type", text=text)
                    desk.cmd(op="type", text=text)
                    desc += f" then type {text!r}"
            elif kind == "type":
                text = str(act.get("text") or "")
                if last_kind not in {"click", "double_click"}:
                    steps.append(
                        f"refused to type {text!r}: click the text field first"
                    )
                    log.info(f"[agent] refused type without a click first: {text!r}")
                    continue
                worm("type", text=text)
                desk.cmd(op="type", text=text)
                desc = f"type {text!r}"
            elif kind == "key":
                keys = [str(k) for k in (act.get("keys") or [])][:4]
                desk.cmd(op="key", keys=keys)
                desc = "key " + "+".join(keys)
            elif kind == "open_url":
                url = str(act.get("url") or act.get("text") or "").strip()
                if not url.startswith(("http://", "https://")):
                    url = "https://" + url
                host = url.split("://", 1)[1].split("/", 1)[0]
                if (
                    "." not in host and host != "localhost"
                ):  # "https://taskmgr" is not a website
                    steps.append(
                        f"refused to open {url!r}: open_url is only for real websites"
                    )
                    log.info(f"[agent] refused non-website url {url!r}")
                    continue
                worm("open", text=url)
                open_url(url)
                wait_until_settled()  # don't look at a half-loaded page
                desc = f"open {url}"
            elif kind == "wait":
                desc = "wait"
            else:
                steps.append(f"unknown action {kind!r}")
                continue
            if steps and _same_step(steps[-1].split(" — ")[0], desc):
                repeats += 1
                if repeats >= (4 if kind == "wait" else 2):
                    log.info(f"[agent] stuck repeating: {desc}")
                    return (
                        f"I'm stuck: I kept trying “{desc}” and nothing changed. Can you bring the right window to the front?",
                        None,
                        steps,
                    )
            else:
                repeats = 0
            last_kind = kind
            steps.append(f"{desc} — {thought}")
            log.info(f"[agent] {desc} — {thought}")
            if on_step:
                on_step(kind, desc)
            if one_click and kind in {"click", "double_click"}:
                for _wait in range(5):  # the page may take a few seconds to load
                    _t_pause(1.0)
                    after = desk.shot(SHOT_W, SHOT_ALIGN)[0]
                    change = screen_change(image, after)
                    if change is not None and change > 0.4:
                        log.info(f"[agent] screen changed {change:.0%} after the click")
                        _t_pause(1.0)  # let it finish loading before judging it
                        return (
                            _check_result(goal, desk.shot(SHOT_W, SHOT_ALIGN)[0]),
                            None,
                            steps,
                        )
                continue
            _t_pause(2.0 if kind in {"wait", "open_url"} else 0.6)
        return (
            "I ran out of steps before finishing. Tell me what to do next.",
            None,
            steps,
        )
    finally:
        desk.close()
        _crawl(*home, kind="home")
        worm("idle", active=False)
