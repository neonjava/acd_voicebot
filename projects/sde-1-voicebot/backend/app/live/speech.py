"""Speech in and out: faster-whisper transcription and Piper voice replies."""

from __future__ import annotations

import io
import os
import re
import subprocess
import sys
import tempfile
import threading
import wave
from pathlib import Path
from typing import TYPE_CHECKING

from app.live import data_root

if TYPE_CHECKING:
    import numpy as np

# Whisper and Piper files. jarvis.sh / jarvis.ps1 point this at the drive that holds them.
MODELS = Path(os.getenv("JARVIS_MODELS_DIR") or data_root() / "models")
WHISPER_MODEL = os.getenv("JARVIS_WHISPER_MODEL", "small.en")
PIPER_VOICE = os.getenv("JARVIS_PIPER_VOICE", "en_US-lessac-medium")

_whisper = None
_whisper_lock = threading.Lock()
_voice = None
_voice_lock = threading.Lock()
_play_lock = threading.Lock()
_player: subprocess.Popen | None = None
speaking = threading.Event()
IS_WIN = sys.platform == "win32"


def _play_win(wav: bytes, *, block: bool) -> None:
    """Windows: play from memory with winsound (stdlib); ``stop_speaking`` cuts it off."""
    import winsound

    if not block:
        # SND_ASYNC can't play from memory, so a blocking play runs on a helper thread.
        threading.Thread(
            target=_play_win, args=(wav,), kwargs={"block": True}, daemon=True
        ).start()
        return
    winsound.PlaySound(wav, winsound.SND_MEMORY | winsound.SND_NODEFAULT)


def _load_whisper():
    global _whisper
    with _whisper_lock:
        if _whisper is None:
            os.environ.setdefault("HF_HOME", str(MODELS / "hf"))
            from faster_whisper import WhisperModel

            _whisper = WhisperModel(
                WHISPER_MODEL, device="cpu", compute_type="int8", cpu_threads=8
            )
        return _whisper


def transcribe(pcm16: np.ndarray, sample_rate: int = 16000) -> str:
    """Mono int16 PCM -> text ('' when nothing intelligible was said)."""
    import numpy as np  # lazy: comes with the stt/audio extras

    model = _load_whisper()
    audio = pcm16.astype(np.float32) / 32768.0
    segments, _info = model.transcribe(
        audio,
        language="en",
        beam_size=3,
        vad_filter=True,
        condition_on_previous_text=False,
        initial_prompt="Hey Jarvis. RAM, CPU, YouTube, VS Code, Chrome, notes, fix this error.",
    )
    text = " ".join(s.text.strip() for s in segments if s.no_speech_prob < 0.7).strip()
    # Whisper hallucinates these on silence/noise.
    if re.fullmatch(
        r"[\s.,!?]*|(thank you|thanks for watching|you)[.!]?", text, re.IGNORECASE
    ):
        return ""
    return text


def _load_voice():
    global _voice
    with _voice_lock:
        if _voice is None:
            from piper.voice import PiperVoice

            onnx = MODELS / "piper" / f"{PIPER_VOICE}.onnx"
            _voice = PiperVoice.load(str(onnx), config_path=str(onnx) + ".json")
        return _voice


def synthesize(text: str) -> bytes:
    voice = _load_voice()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav_file:
        voice.synthesize_wav(text, wav_file)
    return buf.getvalue()


def speakable(text: str, limit: int = 300) -> str:
    """Strip markdown/code so the voice reads naturally; keep it short."""
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"^\s*[-*+]\s+|^\s*#+\s*|\*\*|__|[*_]", "", text, flags=re.M)
    text = re.sub(r"https?://\S+", "a link", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    return cut[: end + 1] if end > 60 else cut.rsplit(" ", 1)[0] + "…"


def stop_speaking() -> None:
    global _player
    if IS_WIN:
        import winsound

        winsound.PlaySound(None, 0)  # stops any sound this process is playing
        return
    if _player and _player.poll() is None:
        _player.terminate()


def speak(text: str, *, block: bool = False) -> None:
    """Say ``text`` through PipeWire. A new reply interrupts the previous one."""
    text = speakable(text)
    if not text:
        return
    if os.getenv("JARVIS_MUTE") == "1":
        return

    def run() -> None:
        global _player
        try:
            wav = synthesize(text)
        except Exception:
            return
        with _play_lock:
            stop_speaking()
            if IS_WIN:
                speaking.set()
                try:
                    _play_win(wav, block=True)
                finally:
                    speaking.clear()
                return
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as fh:
                fh.write(wav)
                path = fh.name
            speaking.set()
            try:
                _player = subprocess.Popen(["pw-play", path])
                _player.wait()
            except FileNotFoundError:
                subprocess.run(["paplay", path], check=False)
            finally:
                speaking.clear()
                os.unlink(path)

    if block:
        run()
    else:
        threading.Thread(target=run, name="jarvis-speak", daemon=True).start()


def chime(kind: str = "wake") -> None:
    """A short soft tone so you know Jarvis heard the wake word."""
    if os.getenv("JARVIS_MUTE") == "1":
        return
    import numpy as np  # lazy: comes with the stt/audio extras

    sr = 22050
    freqs = (660, 880) if kind == "wake" else (880, 660)
    parts = []
    for f in freqs:
        t = np.arange(int(sr * 0.07)) / sr
        env = np.minimum(1, np.minimum(t, t[::-1]) * 60)
        parts.append(0.25 * env * np.sin(2 * np.pi * f * t))
    pcm = (np.concatenate(parts) * 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())
    if IS_WIN:
        _play_win(buf.getvalue(), block=False)
        return
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as fh:
        fh.write(buf.getvalue())
    subprocess.Popen(["sh", "-c", f'pw-play "{fh.name}"; rm -f "{fh.name}"'])
