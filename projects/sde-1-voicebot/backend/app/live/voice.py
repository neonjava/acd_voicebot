"""Always-on voice loop: mic -> "Hey Jarvis" -> record -> whisper -> turn -> spoken reply.

After Jarvis answers there is a short follow-up window where you can just keep
talking without the wake word. The mic button in the companion ("talk") starts
recording at once.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from collections import deque
from typing import Any

import numpy as np

from app.live import speech

log = logging.getLogger("jarvis.voice")
SR = 16000
WAKE_DEBUG = os.getenv("JARVIS_WAKE_DEBUG") == "1"


def _log_probe(probe: dict, noise: float) -> None:
    log.info(
        "sound: level %.0f (noise %.0f), best wake score %.2f",
        probe["level"],
        noise,
        probe["peak"],
    )
    if WAKE_DEBUG:
        audio = np.concatenate(probe["audio"])

        def run() -> None:
            try:
                log.info("sound was: %r", speech.transcribe(audio, SR))
            except Exception as exc:  # diagnostics only
                log.info("sound transcription failed: %s", exc)

        threading.Thread(target=run, daemon=True).start()


BLOCK = 1280  # 80 ms, what openWakeWord expects
WAKE_THRESHOLD = float(os.getenv("JARVIS_WAKE_THRESHOLD", "0.5"))
FOLLOW_UP_S = float(os.getenv("JARVIS_FOLLOW_UP_SECONDS", "6"))


class VoiceLoop:
    def __init__(self) -> None:
        self._q: queue.Queue[np.ndarray] = queue.Queue(maxsize=400)
        self._thread: threading.Thread | None = None
        self._stream = None
        self._stop = threading.Event()
        self._talk = threading.Event()
        self.session_id: str | None = None
        self._service: Any = None
        self.error: str | None = None
        self._noise = 200.0

    # ------------------------------------------------------------ control
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, service: Any, session_id: str) -> None:
        self._service, self.session_id = service, session_id
        if self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="jarvis-voice", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._talk.clear()

    def talk(self) -> None:
        speech.stop_speaking()
        self._talk.set()

    # ------------------------------------------------------------ helpers
    def _status(self, state: str) -> None:
        svc, sid = self._service, self.session_id
        if not svc or not sid:
            return
        try:
            svc.live_capture_state(sid, state)
        except Exception:
            log.debug("capture status update failed", exc_info=True)

    def _blocks(self, timeout: float = 0.5):
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return None

    def _drain(self) -> None:
        while not self._q.empty():
            try:
                self._q.get_nowait()
            except queue.Empty:
                break

    @staticmethod
    def _rms(block: np.ndarray) -> float:
        return float(np.sqrt(np.mean(block.astype(np.float32) ** 2)))

    def _record(
        self, *, onset_timeout: float, pre: list[np.ndarray] | None = None
    ) -> np.ndarray | None:
        """Record one utterance; None if nobody spoke before ``onset_timeout``."""
        frames: list[np.ndarray] = list(pre or [])
        started = False
        silence = 0.0
        t0 = time.monotonic()
        while not self._stop.is_set():
            block = self._blocks()
            if block is None:
                continue
            level = self._rms(block)
            loud = level > max(self._noise * 2.8, 350)
            if not started:
                frames.append(block)
                frames = frames[-6:]  # keep ~0.5 s before onset
                if loud:
                    started = True
                    self._status("capturing")
                elif time.monotonic() - t0 > onset_timeout:
                    return None
                continue
            frames.append(block)
            silence = 0.0 if loud else silence + BLOCK / SR
            dur = len(frames) * BLOCK / SR
            if (silence > 0.9 and dur > 0.6) or dur > 15:
                break
        return np.concatenate(frames) if frames else None

    def _handle(self, audio: np.ndarray) -> bool:
        """Transcribe and run one turn. True if something was said."""
        from app.contracts.sessions import TurnRequest

        self._status("paused")  # the UI shows this as "thinking"
        try:
            text = speech.transcribe(audio, SR)
        except Exception as exc:
            log.warning("transcription failed: %s", exc)
            text = ""
        if not text:
            self._status("listening")
            return False
        log.info("heard: %s", text)
        try:
            self._service.create_turn(self.session_id, TurnRequest(text=text[:2000]))
        except Exception:
            log.exception("turn failed")
        # wait for the spoken reply to finish before listening again
        time.sleep(0.3)
        while speech.speaking.is_set() and not self._talk.is_set():
            time.sleep(0.05)
        time.sleep(0.25)
        self._drain()
        return True

    # ------------------------------------------------------------ main loop
    def _run(self) -> None:
        try:
            import sounddevice as sd
            from openwakeword.model import Model
        except Exception as exc:
            self.error = f"voice extras missing: {exc}"
            log.error(self.error)
            return
        try:
            wake = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
        except Exception as exc:
            self.error = f"wake word model failed: {exc}"
            log.error(self.error)
            return

        def callback(indata, _frames, _time, _status):
            try:
                self._q.put_nowait(indata[:, 0].copy())
            except queue.Full:
                pass

        try:
            device = os.getenv("JARVIS_MIC_DEVICE") or None
            self._stream = sd.InputStream(
                samplerate=SR,
                channels=1,
                dtype="int16",
                blocksize=BLOCK,
                callback=callback,
                device=device,
            )
            self._stream.start()
        except Exception as exc:
            self.error = f"microphone unavailable: {exc}"
            log.error(self.error)
            self._status("stopped")
            return

        self.error = None
        try:
            log.info(
                "listening on microphone: %s", sd.query_devices(device, "input")["name"]
            )
        except Exception:
            pass
        self._status("listening")
        threading.Thread(target=speech._load_whisper, daemon=True).start()  # warm up
        quiet = deque(maxlen=50)
        recent: deque = deque(maxlen=6)  # ~0.5 s before a sound starts
        probe: dict | None = None
        follow_until = 0.0
        try:
            while not self._stop.is_set():
                if self._talk.is_set():
                    self._talk.clear()
                    speech.chime("wake")
                    self._drain()
                    audio = self._record(onset_timeout=5)
                    if audio is not None and self._handle(audio):
                        follow_until = time.monotonic() + FOLLOW_UP_S
                    else:
                        self._status("listening")
                    wake.reset()
                    continue
                block = self._blocks()
                if block is None:
                    continue
                if speech.speaking.is_set():
                    continue  # don't wake on our own voice
                level = self._rms(block)
                if time.monotonic() < follow_until:
                    if level > max(self._noise * 2.8, 350):
                        audio = self._record(onset_timeout=0.1, pre=[block])
                        if audio is not None and self._handle(audio):
                            follow_until = time.monotonic() + FOLLOW_UP_S
                        else:
                            follow_until = 0
                            self._status("listening")
                        wake.reset()
                    continue
                quiet.append(level)
                if len(quiet) >= 10:
                    self._noise = max(80.0, float(np.percentile(quiet, 30)))
                scores = wake.predict(block)
                score = max(scores.values(), default=0)
                # Diagnostics: after a speech-loud sound, log the best wake score over the next 2 s (and, with
                # JARVIS_WAKE_DEBUG=1, what Whisper heard) to tell a deaf mic from a missed wake word.
                recent.append(block)
                if probe is None and level > max(self._noise * 4, 300):
                    probe = {
                        "end": time.monotonic() + 2.0,
                        "level": level,
                        "peak": score,
                        "audio": list(recent),
                    }
                elif probe is not None:
                    probe["peak"] = max(probe["peak"], score)
                    probe["level"] = max(probe["level"], level)
                    probe["audio"].append(block)
                    if time.monotonic() >= probe["end"]:
                        _log_probe(probe, self._noise)
                        probe = None
                if score >= WAKE_THRESHOLD:
                    log.info("wake word")
                    speech.stop_speaking()
                    speech.chime("wake")
                    self._drain()
                    audio = self._record(onset_timeout=4)
                    if audio is not None and self._handle(audio):
                        follow_until = time.monotonic() + FOLLOW_UP_S
                    else:
                        self._status("listening")
                    wake.reset()
        finally:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._status("stopped")
