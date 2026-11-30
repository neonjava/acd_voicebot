"""W2 -> W3 Week 4 handoff: FakeTranscriber -> W3 redaction and grounding."""

import json
from datetime import datetime, timezone

from app.audio.chunker import chunk_pcm
from app.audio.source import make_fake_pcm
from app.contracts.reasoning import ReasoningRequest
from app.contracts.transcription import TranscriptSegment
from app.reasoning.bundle import ConversationMemory, build_bundle
from app.reasoning.context import context_item_from_transcript
from app.reasoning.grounding import grounded_answer
from app.reasoning.llm import LLMReasoningAdapter
from app.reasoning.metrics import LatencyTracker
from app.reasoning.redaction import redact_context_items
from app.transcription.mock import FakeTranscriber

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def test_w2_to_w3_real_transcriber_handoff_with_redaction_and_latency() -> None:
    chunks = chunk_pcm(make_fake_pcm(duration_ms=1000), session_id="session-w2-w3")
    events = FakeTranscriber().transcribe(
        chunks,
        session_id="session-w2-w3",
        correlation_id="corr-w2-w3",
        timestamp=T0,
    )
    final_segments = [
        ev.payload
        for ev in events
        if isinstance(ev.payload, TranscriptSegment) and ev.payload.is_final
    ]
    assert len(final_segments) == 1
    ctx_item = context_item_from_transcript(final_segments[0])
    assert ctx_item.source.kind == "transcript"

    pii_segment = final_segments[0].model_copy(
        update={"text": "Call +1 (415) 555-0199 or email user@example.com"}
    )
    pii_item = context_item_from_transcript(pii_segment)
    redacted = redact_context_items([pii_item])
    assert "user@example.com" not in redacted[0].text
    assert "415" not in redacted[0].text

    sent_payloads: list[str] = []

    class RecordingProvider:
        def complete(
            self, *, system_prompt: str, request_json: str, timeout_seconds: float
        ) -> str:
            del system_prompt, timeout_seconds
            sent_payloads.append(request_json)
            req = ReasoningRequest.model_validate_json(request_json)
            return json.dumps(
                {
                    "request_id": req.request_id,
                    "session_id": req.session_id,
                    "answer": "Transcript grounded.",
                    "source_ids": [item.source.source_id for item in req.context],
                    "insufficient_evidence": False,
                    "prompt_version": "v1",
                }
            )

    tracker = LatencyTracker()
    adapter = LLMReasoningAdapter(RecordingProvider())
    direct_outcome = adapter.reason(
        ReasoningRequest(
            request_id="req-direct",
            session_id="session-w2-w3",
            question="What did the speaker say?",
            context=[pii_item],
        ),
        metrics=tracker,
    )
    assert direct_outcome.result is not None
    assert direct_outcome.result.source_ids == [pii_item.source.source_id]
    assert "user@example.com" not in sent_payloads[0]
    assert "415" not in sent_payloads[0]

    memory = ConversationMemory(session_id="session-w2-w3")
    turn = memory.add("user", ctx_item.text, at=T0)
    bundle = build_bundle(memory.recent(6), metrics=tracker)
    outcome = grounded_answer(
        "What did the transcript say?",
        bundle,
        adapter=adapter,
        session_id="session-w2-w3",
        now=T0,
        metrics=tracker,
    )
    assert outcome.result is not None
    assert outcome.result.source_ids == [turn.turn_id]
    assert set(tracker.stages()) >= {"bundle", "retrieval", "model"}
