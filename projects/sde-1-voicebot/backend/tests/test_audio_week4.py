"""W1 Week 4 core tests: CaptureSession status, stop/cancel release, no disk (#84)."""

import builtins
import io
import os
import tempfile
from datetime import datetime, timezone

import pytest

from app.audio.chunker import chunk_pcm
from app.audio.config import AudioConfig
from app.audio.device import AudioDeviceError, MockAudioDevice
from app.audio.session import CaptureSession
from app.audio.source import make_fake_pcm
from app.audio.wake import make_wake_pcm
from app.contracts.audio import AudioChunk, CaptureStatus

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
DEVICE = MockAudioDevice.DEVICE_ID
CFG = AudioConfig(silence_timeout_ms=200, speech_end_silence_ms=100)


class ScriptedMic(MockAudioDevice):
    """Mock microphone that plays a script of wake / speech / silence segments."""

    def __init__(self, script: list[tuple[str, int]] | None = None, **kw) -> None:
        super().__init__(**kw)
        self.script = list(script or [])
        self.closed = 0

    def close(self) -> None:
        self.closed += 1
        super().close()

    def read_chunks(
        self, *, session_id: str, duration_ms: int, chunk_ms: int = 20
    ) -> list[AudioChunk]:
        super().read_chunks(session_id=session_id, duration_ms=1, chunk_ms=1)
        kind = self.script.pop(0)[0] if self.script else "silence"
        if kind == "wake":
            pcm = make_wake_pcm(duration_ms=duration_ms)
        elif kind == "speech":
            pcm = make_fake_pcm(duration_ms=duration_ms)
        else:
            pcm = bytes(duration_ms * 32)
        return chunk_pcm(pcm, session_id=session_id, chunk_ms=chunk_ms)


def session(mic: MockAudioDevice, seen: list[CaptureStatus], cfg=CFG, **kw):
    return CaptureSession(
        session_id="s1",
        device=mic,
        device_id=DEVICE,
        config=cfg,
        on_status=seen.append,
        clock=lambda: T0,
        sleep_fn=lambda _s: None,
        **kw,
    )


def states(seen: list[CaptureStatus]) -> list[str]:
    return [s.state for s in seen]


# --- status order ---------------------------------------------------------------


def test_status_goes_idle_listening_capturing_listening_reported_once_each() -> None:
    script = [("silence", 100), ("wake", 40), ("speech", 200), ("silence", 600)]
    mic = ScriptedMic(script)
    seen: list[CaptureStatus] = []
    cap = session(mic, seen)
    assert cap.status.state == "idle" and seen == []
    cap.start()
    for _kind, ms in script:
        cap.pump(duration_ms=ms)
    assert states(seen) == ["listening", "capturing", "listening"]
    assert all(s.session_id == "s1" and s.source == "mock" for s in seen)
    assert all(s.wake_required and s.wake_word == "hey_jarvis" for s in seen)


def test_with_the_wake_word_off_it_captures_straight_away() -> None:
    seen: list[CaptureStatus] = []
    cap = session(
        ScriptedMic([("speech", 100)]), seen, cfg=AudioConfig(wake_required=False)
    )
    cap.start()
    cap.pump(duration_ms=100)
    assert states(seen) == ["capturing"]


def test_pause_and_resume_are_reported_and_block_reading() -> None:
    seen: list[CaptureStatus] = []
    cap = session(ScriptedMic(), seen)
    cap.start()
    cap.pause()
    with pytest.raises(ValueError):
        cap.pump(duration_ms=20)
    cap.resume()
    assert states(seen) == ["listening", "paused", "listening"]


def test_start_only_once() -> None:
    cap = session(ScriptedMic(), [])
    cap.start()
    with pytest.raises(ValueError):
        cap.start()


# --- stop and cancel always release -----------------------------------------------


@pytest.mark.parametrize("end", ["stop", "cancel"])
def test_stop_and_cancel_end_in_stopped_and_release_everything(end: str) -> None:
    mic = ScriptedMic([("wake", 40), ("speech", 200)])
    seen: list[CaptureStatus] = []
    cap = session(mic, seen)
    cap.start()
    cap.pump(duration_ms=40)
    cap.pump(duration_ms=200)
    getattr(cap, end)()
    assert cap.state == "stopped" and seen[-1].state == "stopped"
    assert len(cap.buffer) == 0
    assert mic.closed >= 1
    getattr(cap, end)()  # again: still stopped, reported once
    assert states(seen).count("stopped") == 1


def test_device_lost_mid_session_ends_stopped_and_released() -> None:
    mic = ScriptedMic([("wake", 40)])
    seen: list[CaptureStatus] = []
    cap = session(mic, seen, cfg=AudioConfig(reconnect_max_attempts=1))
    cap.start()
    cap.pump(duration_ms=40)
    mic.disconnect()  # never recovers
    with pytest.raises(AudioDeviceError) as exc:
        cap.pump(duration_ms=40)
    assert exc.value.code == "AUDIO_DEVICE_LOST"
    assert cap.state == "stopped" and cap.last_error_code == "AUDIO_DEVICE_LOST"
    assert len(cap.buffer) == 0 and mic.closed >= 1
    assert states(seen)[-1] == "stopped"
    cap.stop()  # stop after an error is still safe
    assert states(seen).count("stopped") == 1


@pytest.mark.parametrize(
    "mic, code",
    [
        (ScriptedMic(available=False), "AUDIO_DEVICE_UNAVAILABLE"),
        (ScriptedMic(allow_permission=False), "AUDIO_PERMISSION_DENIED"),
    ],
)
def test_start_failure_ends_stopped(mic: ScriptedMic, code: str) -> None:
    seen: list[CaptureStatus] = []
    cap = session(mic, seen)
    with pytest.raises(AudioDeviceError) as exc:
        cap.start()
    assert exc.value.code == code
    assert states(seen) == ["stopped"] and cap.last_error_code == code


# --- nothing is written to disk -----------------------------------------------------


def test_no_audio_is_written_to_disk_by_default(monkeypatch, tmp_path) -> None:
    writes: list[str] = []
    real_open, real_os_open = builtins.open, os.open

    def guarded_open(file, mode="r", *args, **kwargs):
        if any(m in str(mode) for m in "wax+"):
            writes.append(f"open({file!r}, {mode!r})")
        return real_open(file, mode, *args, **kwargs)

    def guarded_os_open(path, flags, *args, **kwargs):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND):
            writes.append(f"os.open({path!r})")
        return real_os_open(path, flags, *args, **kwargs)

    def no_temp(*_a, **_k):
        writes.append("tempfile")
        raise AssertionError("capture must not create temp files")

    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(io, "open", guarded_open)
    monkeypatch.setattr(os, "open", guarded_os_open)
    for name in ("NamedTemporaryFile", "TemporaryFile", "mkstemp", "mkdtemp"):
        monkeypatch.setattr(tempfile, name, no_temp)
    monkeypatch.chdir(tmp_path)

    mic = ScriptedMic([("wake", 40), ("speech", 400), ("silence", 600)])
    cap = session(mic, [])
    cap.start()
    cap.pump(duration_ms=40)
    cap.pump(duration_ms=400)
    cap.pump(duration_ms=600)
    cap.stop()

    assert writes == []
    assert list(tmp_path.iterdir()) == []


def test_a_long_read_never_overflows_the_buffer() -> None:
    mic = ScriptedMic([("speech", 400)])
    cap = session(mic, [], buffer_chunks=4)
    cap.start()
    chunks = cap.read(duration_ms=400)
    assert cap.buffer.dropped_chunks == 0
    assert [c.sequence_id for c in chunks] == list(range(20))


def test_event_history_stays_bounded_over_many_utterances() -> None:
    from app.audio.pipeline import MAX_EVENT_HISTORY

    cycle = [("wake", 40), ("speech", 200), ("silence", 600)]
    mic = ScriptedMic(cycle * 120)
    cap = session(mic, [])
    cap.start()
    for _kind, ms in cycle * 120:
        cap.pump(duration_ms=ms)
    assert len(cap.pipeline.events) == MAX_EVENT_HISTORY
