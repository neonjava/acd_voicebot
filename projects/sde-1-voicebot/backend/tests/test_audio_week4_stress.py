"""W1 Week 4 stress, failure and regression tests for the live capture loop (#84).

All audio is synthetic and in memory. The long session runs 10 minutes of audio
in fast-forward; device tests use the mock device's disconnect/recover hooks.
"""

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.audio.chunker import chunk_pcm
from app.audio.config import AudioConfig
from app.audio.device import AudioDeviceError, MockAudioDevice
from app.audio.pipeline import MAX_EVENT_HISTORY
from app.audio.profile import PatternMic
from app.audio.session import CaptureSession
from app.audio.source import make_fake_pcm
from app.audio.wake import make_wake_pcm
from app.contracts.audio import AudioChunk, CaptureStatus

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
FIXTURES = Path(__file__).parent / "fixtures" / "audio"
CYCLE = [("silence", 1000), ("wake", 100), ("speech", 1500), ("silence", 2500)]


class ScriptedMic(MockAudioDevice):
    def __init__(self, script=None, *, loop: bool = False, **kw) -> None:
        super().__init__(**kw)
        self.script = list(script or [])
        self.loop = loop
        self.index = 0
        self.closed = 0

    def close(self) -> None:
        self.closed += 1
        super().close()

    def read_chunks(
        self, *, session_id: str, duration_ms: int, chunk_ms: int = 20
    ) -> list[AudioChunk]:
        super().read_chunks(session_id=session_id, duration_ms=1, chunk_ms=1)
        if self.loop:
            kind = self.script[self.index % len(self.script)][0]
        else:
            kind = self.script[self.index][0] if self.index < len(self.script) else "x"
        self.index += 1
        if kind == "wake":
            pcm = make_wake_pcm(duration_ms=duration_ms)
        elif kind == "speech":
            pcm = make_fake_pcm(duration_ms=duration_ms)
        else:
            pcm = bytes(duration_ms * 32)
        return chunk_pcm(pcm, session_id=session_id, chunk_ms=chunk_ms)


def make(mic, cfg=None, seen=None, **kw) -> CaptureSession:
    return CaptureSession(
        session_id="stress",
        device=mic,
        device_id=MockAudioDevice.DEVICE_ID,
        config=cfg or AudioConfig(),
        on_status=(seen.append if seen is not None else None),
        clock=lambda: T0,
        sleep_fn=lambda _s: None,
        **kw,
    )


# --- long session ----------------------------------------------------------------


def test_ten_minute_session_keeps_order_and_every_store_bounded() -> None:
    mic = PatternMic(CYCLE)  # plays the cycle by time position, looping
    states: dict[str, int] = {}
    last_state = {"value": ""}

    def count(status: CaptureStatus) -> None:
        states[status.state] = states.get(status.state, 0) + 1
        last_state["value"] = status.state

    cap = CaptureSession(
        session_id="stress",
        device=mic,
        device_id=MockAudioDevice.DEVICE_ID,
        config=AudioConfig(),
        on_status=count,
        clock=lambda: T0,
    )
    order = {"last_seq": -1, "last_end": 0, "errors": 0}
    process = cap.pipeline.process_chunk

    def checked(chunk: AudioChunk, *, timestamp: datetime):
        if chunk.sequence_id != order["last_seq"] + 1 or (
            chunk.start_ms != order["last_end"]
        ):
            order["errors"] += 1
        order["last_seq"] = chunk.sequence_id
        order["last_end"] = chunk.start_ms + chunk.duration_ms
        return process(chunk, timestamp=timestamp)

    cap.pipeline.process_chunk = checked  # observe every chunk the loop feeds
    cap.start()
    utterances = 0
    biggest = {"events": 0, "vad_window": 0, "vad_cache": 0, "buffer": 0}
    for _second in range(600):
        step = cap.pump(duration_ms=1000)
        utterances += sum(1 for e in step.speech_events if e.kind == "speech_end")
        sizes = {
            "events": len(cap.pipeline.events),
            "vad_window": len(cap.pipeline._vad_window),
            "vad_cache": len(getattr(cap.pipeline.vad, "_energy_cache", {})),
            "buffer": len(cap.buffer),
        }
        biggest = {k: max(biggest[k], sizes[k]) for k in biggest}
    cap.stop()

    assert order["errors"] == 0
    assert cap.buffer.dropped_chunks == 0 and cap.pipeline.late_chunks == 0
    cycle_ms = sum(ms for _k, ms in CYCLE)
    assert utterances in (600_000 // cycle_ms, 600_000 // cycle_ms + 1)
    assert states["capturing"] == utterances and last_state["value"] == "stopped"
    # Everything that could grow with session length stays capped.
    assert biggest["events"] == MAX_EVENT_HISTORY
    assert biggest["vad_cache"] <= 2049
    assert biggest["vad_window"] <= 3 * 1500 // 20  # about one utterance
    assert biggest["buffer"] == 0  # drained on every read


MEMORY_PROBE = """
import gc, json, tracemalloc
from datetime import datetime, timezone
from app.audio.config import AudioConfig
from app.audio.device import MockAudioDevice
from app.audio.profile import PatternMic
from app.audio.session import CaptureSession
cap = CaptureSession(
    session_id="m",
    device=PatternMic(),
    device_id=MockAudioDevice.DEVICE_ID,
    config=AudioConfig(),
    clock=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc),
)
cap.start()
tracemalloc.start()
kib = []
for second in range(600):
    cap.pump(duration_ms=1000)
    if second % 60 == 59:
        gc.collect()
        kib.append(tracemalloc.get_traced_memory()[0] / 1024)
print(json.dumps(kib))
"""


def test_ten_minute_session_memory_is_flat_in_a_clean_process() -> None:
    out = subprocess.run(
        [sys.executable, "-c", MEMORY_PROBE],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=180,
        check=True,
    )
    kib = json.loads(out.stdout.strip().splitlines()[-1])
    assert len(kib) == 10
    # The history and caches fill in the first minutes; after that memory
    # must not keep rising: minutes 7-10 stay within 25% of minutes 3-6.
    assert max(kib[6:]) <= max(kib[2:6]) * 1.25, kib
    assert max(kib) < 2048, kib  # well under 2 MiB


# --- device failures -------------------------------------------------------------


def test_repeated_disconnects_recover_without_reusing_sequence_ids() -> None:
    mic = ScriptedMic([("speech", 200)] * 200)
    cap = make(mic, AudioConfig(wake_required=False, reconnect_max_attempts=3))
    cap.start()
    seen_ids: list[int] = []
    for i in range(50):
        if i % 5 == 4:
            mic.disconnect(failures_before_recover=1)  # comes back on retry
        seen_ids.extend(c.sequence_id for c in cap.read(duration_ms=200))
    assert seen_ids == sorted(set(seen_ids))  # strictly increasing, no reuse
    assert cap.controller.reconnect_count == 10
    assert cap.state == "capturing"
    cap.stop()
    assert len(cap.buffer) == 0 and mic.closed >= 1


@pytest.mark.parametrize("rounds", [1, 25])
def test_device_that_never_returns_stops_cleanly_every_time(rounds: int) -> None:
    for _ in range(rounds):
        mic = ScriptedMic([("wake", 40), ("speech", 200)])
        seen: list[CaptureStatus] = []
        cap = make(mic, AudioConfig(reconnect_max_attempts=2), seen=seen)
        cap.start()
        cap.pump(duration_ms=40)
        mic.disconnect()
        with pytest.raises(AudioDeviceError) as exc:
            cap.pump(duration_ms=200)
        assert exc.value.code == "AUDIO_DEVICE_LOST"
        assert cap.state == "stopped" and len(cap.buffer) == 0
        assert mic.closed >= 1
        assert [s.state for s in seen].count("stopped") == 1
        with pytest.raises(ValueError):
            cap.pump(duration_ms=20)  # a stopped session reads nothing


def test_no_device_available_never_starts_and_holds_nothing() -> None:
    for _ in range(20):
        mic = ScriptedMic(available=False)
        cap = make(mic)
        with pytest.raises(AudioDeviceError) as exc:
            cap.start()
        assert exc.value.code == "AUDIO_DEVICE_UNAVAILABLE"
        assert cap.state == "stopped" and len(cap.buffer) == 0


def test_cancel_during_capture_drops_the_open_utterance() -> None:
    mic = ScriptedMic([("wake", 40), ("speech", 400)])
    cap = make(mic, AudioConfig(silence_timeout_ms=200))
    cap.start()
    cap.pump(duration_ms=40)
    cap.pump(duration_ms=400)  # speech still open
    cap.cancel()
    assert cap.pipeline.cancelled
    assert cap.pipeline.flush(timestamp=T0).utterance_chunks == []


# --- regression fixtures (run in CI) ---------------------------------------------


CASES = json.loads((FIXTURES / "capture_regressions.json").read_text("utf-8"))["cases"]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_capture_regression_fixture(case: dict) -> None:
    seen: list[CaptureStatus] = []
    mic = ScriptedMic([tuple(seg) for seg in case["script"]])
    cap = make(mic, AudioConfig(**case["config"]), seen=seen)
    cap.start()
    for _kind, ms in case["script"]:
        cap.pump(duration_ms=ms)
    assert [s.state for s in seen] == case["expected_states"]
    assert [e.kind for e in cap.pipeline.events] == case["expected_event_kinds"]
    cap.stop()
