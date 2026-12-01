"""Live capture loop with a reported ``CaptureStatus`` (W1, Week 4).

``CaptureSession`` runs device → capture controller → speech pipeline and tells
the UI what the microphone is doing:

- ``idle``: created, not started;
- ``listening``: waiting for the wake word ("hey jarvis");
- ``capturing``: recording an utterance after the wake word (or always, when
  the wake word is off);
- ``paused`` / ``stopped``: capture is off.

Every change is reported once through ``on_status`` (W5 turns it into an
``audio.capture`` event). Stop and cancel always end in ``stopped`` and release
the device and the buffer, also after a device error. Audio stays in memory:
nothing is ever written to disk.
"""

from collections.abc import Callable
from datetime import datetime, timezone

from app.audio.buffer import BoundedAudioBuffer
from app.audio.config import AudioConfig
from app.audio.device import AudioDevice, AudioDeviceError
from app.audio.lifecycle import AudioCaptureController
from app.audio.lifecycle import CaptureState as ControllerState
from app.audio.pipeline import PipelineStepResult, SpeechPipeline
from app.contracts.audio import AudioChunk, CaptureState, CaptureStatus

StatusListener = Callable[[CaptureStatus], None]
Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class CaptureSession:
    """Owns one capture controller and one speech pipeline for a session."""

    def __init__(
        self,
        *,
        session_id: str,
        device: AudioDevice,
        device_id: str,
        config: AudioConfig | None = None,
        pipeline: SpeechPipeline | None = None,
        buffer_chunks: int = 64,
        on_status: StatusListener | None = None,
        correlation_id: str = "capture",
        clock: Clock = _utc_now,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        if not isinstance(device_id, str) or not device_id.strip():
            raise ValueError("device_id must be a nonempty string")
        self.config = config if config is not None else AudioConfig()
        self.session_id = session_id
        self.device_id = device_id
        self.buffer = BoundedAudioBuffer(capacity_chunks=buffer_chunks)
        self.controller = AudioCaptureController.from_config(
            self.config,
            session_id=session_id,
            correlation_id=correlation_id,
            device=device,
            buffer=self.buffer,
            sleep_fn=sleep_fn,
        )
        self.pipeline = (
            pipeline
            if pipeline is not None
            else SpeechPipeline(
                session_id=session_id,
                correlation_id=correlation_id,
                config=self.config,
            )
        )
        self._on_status = on_status
        self._clock = clock
        self._state: CaptureState = "idle"
        self.last_error_code: str | None = None

    # ------------------------------------------------------------------ status
    @property
    def state(self) -> CaptureState:
        return self._state

    @property
    def status(self) -> CaptureStatus:
        return CaptureStatus(
            session_id=self.session_id,
            state=self._state,
            source=self.config.audio_source,
            wake_required=self.config.wake_required,
            wake_word=self.config.wake_word,
        )

    def _set(self, state: CaptureState) -> None:
        if state == self._state:
            return
        self._state = state
        if self._on_status is not None:
            self._on_status(self.status)

    def _live_state(self) -> CaptureState:
        if not self.config.wake_required or self.pipeline.listening:
            return "capturing"
        return "listening"

    # --------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self._state != "idle":
            raise ValueError("a capture session can only start once, from idle")
        try:
            self.controller.start(self.device_id)
        except AudioDeviceError as exc:
            self._fail(exc)
            raise
        self._set(self._live_state())

    def read(self, *, duration_ms: int) -> list[AudioChunk]:
        """Read ``duration_ms`` of audio into memory, in buffer-sized slices.

        A slice never exceeds the buffer, so a long read cannot overflow it and
        drop audio. A device error ends the session (``stopped``) and is raised.
        """
        if self._state not in ("listening", "capturing"):
            raise ValueError("capture must be listening or capturing to read audio")
        if type(duration_ms) is not int or duration_ms <= 0:
            raise ValueError("duration_ms must be a positive integer")
        chunk_ms = self.config.chunk_ms
        slice_ms = self.buffer.capacity_chunks * chunk_ms
        chunks: list[AudioChunk] = []
        remaining = duration_ms
        while remaining > 0:
            part = min(remaining, slice_ms)
            try:
                self.controller.produce(duration_ms=part, chunk_ms=chunk_ms)
            except AudioDeviceError as exc:
                self._fail(exc)
                raise
            chunks.extend(self.buffer.drain())
            remaining -= part
        return chunks

    def pump(self, *, duration_ms: int) -> PipelineStepResult:
        """Read ``duration_ms`` of audio and run it through the pipeline."""
        out = PipelineStepResult()
        for chunk in self.read(duration_ms=duration_ms):
            step = self.pipeline.process_chunk(chunk, timestamp=self._clock())
            out.speech_events.extend(step.speech_events)
            out.utterance_chunks.extend(step.utterance_chunks)
            out.transcript_events.extend(step.transcript_events)
            self._set(self._live_state())
        return out

    def pause(self) -> None:
        if self._state not in ("listening", "capturing"):
            raise ValueError("capture can only pause while listening or capturing")
        self.controller.pause()
        self._set("paused")

    def resume(self) -> None:
        if self._state != "paused":
            raise ValueError("capture can only resume while paused")
        self.controller.resume()
        self._set(self._live_state())

    def stop(self) -> None:
        """End capture; safe to call in any state and more than once."""
        self._release(cancel=False)

    def cancel(self) -> None:
        """Stop immediately and drop any audio not yet handed off."""
        self._release(cancel=True)

    # ----------------------------------------------------------------- helpers
    def _fail(self, exc: AudioDeviceError) -> None:
        self.last_error_code = exc.code
        self._release(cancel=True)

    def _release(self, *, cancel: bool) -> None:
        if cancel:
            self.controller.cancel()
            self.pipeline.cancel()
        elif self.controller.state is not ControllerState.stopped:
            self.controller.stop()
        self.buffer.release()
        self._set("stopped")


__all__ = ["CaptureSession", "StatusListener"]
