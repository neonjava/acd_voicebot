"""Live Jarvis runtime: real models, real mic, real browser.

Turned on with ``JARVIS_LIVE=1`` (the ``jarvis.sh`` launcher sets it). When it is
off, the backend behaves exactly like the team's mock-mode code.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

_lock = threading.Lock()
_brain = None
_voice = None


def enabled() -> bool:
    return os.getenv("JARVIS_LIVE", "").strip().lower() in {"1", "true", "yes", "on"}


def data_root() -> Path:
    """Where per-user state lives (``JARVIS_DATA_DIR``); not created here."""
    return Path(os.getenv("JARVIS_DATA_DIR", Path.home() / ".local/share/jarvis"))


def data_dir() -> Path:
    """Small per-user state (browser profile, logs). Lives on the home drive."""
    path = data_root()
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_brain():
    global _brain
    with _lock:
        if _brain is None:
            from app.live.brain import Brain

            _brain = Brain()
        return _brain


def get_voice():
    global _voice
    with _lock:
        if _voice is None:
            from app.live.voice import VoiceLoop

            _voice = VoiceLoop()
        return _voice
