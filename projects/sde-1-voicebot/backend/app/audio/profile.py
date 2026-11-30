"""Profile the W1 pipeline (wake + VAD + W2 handoff) on synthetic audio.

    uv run python -m app.audio.profile --seconds 60

Plays a repeating synthetic pattern (silence, wake marker, speech, silence)
through ``CaptureSession`` with the mock device and reports per-chunk latency
(p50/p95/max) and Python memory (tracemalloc current and peak). No microphone,
file or network is used.
"""

import argparse
import array
import gc
import statistics
import time
import tracemalloc
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from app.audio.chunker import chunk_pcm
from app.audio.config import AudioConfig
from app.audio.device import MockAudioDevice
from app.audio.session import CaptureSession
from app.audio.source import make_fake_pcm
from app.audio.wake import make_wake_pcm
from app.contracts.audio import AudioChunk

PATTERN: tuple[tuple[str, int], ...] = (
    ("silence", 1000),
    ("wake", 100),
    ("speech", 1500),
    ("silence", 2500),
)


def segment_pcm(kind: str, duration_ms: int) -> bytes:
    """Synthetic PCM for one segment kind: silence, wake (marker) or speech."""
    if kind == "wake":
        return make_wake_pcm(duration_ms=duration_ms)
    if kind == "speech":
        return make_fake_pcm(duration_ms=duration_ms)
    return bytes(duration_ms * 32)


class PatternMic(MockAudioDevice):
    """Mock microphone playing a pattern by time position, not by read count.

    Each read returns the next ``duration_ms`` of the (looping) pattern, so how
    the caller slices its reads never shifts the pattern.
    """

    def __init__(
        self, pattern: Sequence[tuple[str, int]] = PATTERN, *, loop: bool = True
    ) -> None:
        super().__init__()
        self.pattern = tuple(pattern)
        self.loop = loop
        self.position_ms = 0

    def _kind_at(self, ms: int) -> str:
        total = sum(d for _k, d in self.pattern)
        if self.loop:
            ms %= total
        elif ms >= total:
            return "silence"
        for kind, dur in self.pattern:
            if ms < dur:
                return kind
            ms -= dur
        return "silence"

    def read_chunks(
        self, *, session_id: str, duration_ms: int, chunk_ms: int = 20
    ) -> list[AudioChunk]:
        super().read_chunks(session_id=session_id, duration_ms=1, chunk_ms=1)
        pcm = b"".join(
            segment_pcm(self._kind_at(self.position_ms + offset), chunk_ms)
            for offset in range(0, duration_ms, chunk_ms)
        )
        self.position_ms += duration_ms
        return chunk_pcm(pcm, session_id=session_id, chunk_ms=chunk_ms)


@dataclass(frozen=True)
class ProfileReport:
    audio_seconds: float
    chunks: int
    p50_ms: float
    p95_ms: float
    max_ms: float
    mem_current_kib: float
    mem_peak_kib: float
    utterances: int
    late_chunks: int
    dropped_chunks: int

    def lines(self) -> list[str]:
        return [
            f"audio: {self.audio_seconds:.0f} s synthetic, {self.chunks} chunks "
            f"of 20 ms (dropped: {self.dropped_chunks})",
            f"per-chunk latency: p50 {self.p50_ms:.3f} ms, p95 {self.p95_ms:.3f} ms, "
            f"max {self.max_ms:.3f} ms",
            f"memory (tracemalloc): current {self.mem_current_kib:.0f} KiB, "
            f"peak {self.mem_peak_kib:.0f} KiB",
            f"utterances handed off: {self.utterances}, "
            f"late chunks: {self.late_chunks}",
        ]


def run_profile(*, seconds: int) -> ProfileReport:
    if type(seconds) is not int or seconds <= 0:
        raise ValueError("seconds must be a positive integer")
    cfg = AudioConfig()
    mic = PatternMic()
    cap = CaptureSession(
        session_id="profile",
        device=mic,
        device_id=MockAudioDevice.DEVICE_ID,
        config=cfg,
        clock=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    # Latency samples go into a fixed array so the profiler itself does not
    # grow memory; memory is the pipeline's own (tracemalloc).
    max_chunks = seconds * 1000 // cfg.chunk_ms + len(PATTERN) * 200
    latencies = array.array("d", bytes(8 * max_chunks))
    count = 0
    utterances = 0
    tracemalloc.start()
    try:
        cap.start()
        played = 0
        while played < seconds * 1000:
            ms = 500
            for chunk in cap.read(duration_ms=ms):
                t0 = time.perf_counter()
                step = cap.pipeline.process_chunk(chunk, timestamp=cap._clock())
                latencies[count] = (time.perf_counter() - t0) * 1000
                count += 1
                if step.utterance_chunks:
                    utterances += 1
            played += ms
        gc.collect()  # measure live memory, not garbage waiting for collection
        current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        cap.stop()
    latencies = latencies[:count]
    ordered = sorted(latencies)
    return ProfileReport(
        audio_seconds=played / 1000,
        chunks=count,
        p50_ms=statistics.median(ordered),
        p95_ms=ordered[int(0.95 * (len(ordered) - 1))],
        max_ms=ordered[-1],
        mem_current_kib=current / 1024,
        mem_peak_kib=peak / 1024,
        utterances=utterances,
        late_chunks=cap.pipeline.late_chunks,
        dropped_chunks=cap.buffer.dropped_chunks,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seconds", type=int, default=60)
    args = parser.parse_args()
    for line in run_profile(seconds=args.seconds).lines():
        print(line)


if __name__ == "__main__":
    main()
