"""``close_app``: close a running app by name (W4, Week 4, scenario S4).

Consequential: the executor always asks for approval first. Real mode uses
psutil (the ``system`` extra, imported lazily) and refuses system and
protected processes. Mock mode only records the request. Tests inject the
process list, so no real process is ever touched.
"""

import os
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from app.agent.errors import SafeToolError

MAX_APP_NAME = 100
_APP_NAME = re.compile(r"^[\w][\w .+-]{0,99}$")

# Never closed, whatever the user says: the desktop, the session and the
# security of the machine depend on them. Names are compared case-insensitively
# and without an ".exe" suffix.
PROTECTED_PROCESSES: frozenset[str] = frozenset(
    {
        # Linux
        "systemd",
        "init",
        "kthreadd",
        "gnome-shell",
        "gnome-session-binary",
        "mutter",
        "kwin_wayland",
        "kwin_x11",
        "plasmashell",
        "xorg",
        "xwayland",
        "pipewire",
        "wireplumber",
        "pulseaudio",
        "dbus-daemon",
        "dbus-broker",
        "polkitd",
        "gdm",
        "sddm",
        "sshd",
        "networkmanager",
        "xdg-desktop-portal",
        # Windows
        "system",
        "smss",
        "csrss",
        "wininit",
        "winlogon",
        "services",
        "lsass",
        "svchost",
        "dwm",
        "explorer",
        "fontdrvhost",
        "msmpeng",
        # macOS
        "kernel_task",
        "launchd",
        "windowserver",
        "loginwindow",
        "finder",
        "dock",
    }
)


def _norm(name: str) -> str:
    name = name.strip().lower()
    return name[:-4] if name.endswith(".exe") else name


def validate_app_name(app: object) -> str:
    """The cleaned app name, or a ValueError for anything that is not a name."""
    if not isinstance(app, str):
        raise ValueError("app must be a string")
    cleaned = app.strip()
    if not cleaned or len(cleaned) > MAX_APP_NAME or not _APP_NAME.fullmatch(cleaned):
        raise ValueError(
            "app must be a plain app name (letters, digits, space, . _ + -)"
        )
    return cleaned


@dataclass(frozen=True)
class RunningProcess:
    pid: int
    name: str


class ProcessCloser(Protocol):
    def close(self, app: str) -> str: ...


@dataclass
class RecordingProcessCloser:
    """Mock mode: remembers the request, closes nothing."""

    requests: list[str] = field(default_factory=list)

    def close(self, app: str) -> str:
        cleaned = validate_app_name(app)
        _refuse_protected(cleaned, protected=PROTECTED_PROCESSES)
        self.requests.append(cleaned)
        return f"(mock) Would close {cleaned}."


def _refuse_protected(app: str, *, protected: frozenset[str]) -> None:
    if _norm(app) in protected:
        raise SafeToolError(
            "CLOSE_APP_PROTECTED", f"{app} is a protected system process."
        )


ProcessLister = Callable[[], Iterable[RunningProcess]]
Terminator = Callable[[int], None]


def _psutil_processes() -> list[RunningProcess]:
    import psutil  # lazy: the `system` extra

    found = []
    for proc in psutil.process_iter(["pid", "name"]):
        name = proc.info.get("name")
        if name:
            found.append(RunningProcess(pid=int(proc.info["pid"]), name=str(name)))
    return found


def _psutil_terminate(pid: int) -> None:
    import psutil  # lazy: the `system` extra

    psutil.Process(pid).terminate()


@dataclass
class PsutilProcessCloser:
    """Real mode: terminates every process whose name matches ``app``.

    ``list_processes`` and ``terminate`` are injectable so tests never touch a
    real process. The backend's own process and its parent are never closed.
    """

    list_processes: ProcessLister = _psutil_processes
    terminate: Terminator = _psutil_terminate
    protected: frozenset[str] = PROTECTED_PROCESSES
    own_pids: Sequence[int] = field(default_factory=lambda: (os.getpid(), os.getppid()))

    def close(self, app: str) -> str:
        cleaned = validate_app_name(app)
        _refuse_protected(cleaned, protected=self.protected)
        try:
            processes = list(self.list_processes())
        except ImportError as exc:
            raise SafeToolError(
                "DEPENDENCY_UNAVAILABLE",
                "Closing apps needs the 'system' extra (psutil).",
            ) from exc
        wanted = _norm(cleaned)
        matches = [
            p
            for p in processes
            if _norm(p.name) == wanted and p.pid not in set(self.own_pids)
        ]
        if not matches:
            raise SafeToolError("CLOSE_APP_NOT_RUNNING", f"{cleaned} is not running.")
        if any(_norm(p.name) in self.protected for p in matches):
            raise SafeToolError(
                "CLOSE_APP_PROTECTED", f"{cleaned} is a protected system process."
            )
        closed = 0
        for proc in matches:
            try:
                self.terminate(proc.pid)
                closed += 1
            except Exception:  # noqa: BLE001 - gone already, or not ours to close
                continue
        if closed == 0:
            raise SafeToolError("CLOSE_APP_FAILED", f"{cleaned} could not be closed.")
        return f"Closed {cleaned} ({closed} process{'es' if closed > 1 else ''})."


__all__ = [
    "PROTECTED_PROCESSES",
    "ProcessCloser",
    "PsutilProcessCloser",
    "RecordingProcessCloser",
    "RunningProcess",
    "validate_app_name",
]
