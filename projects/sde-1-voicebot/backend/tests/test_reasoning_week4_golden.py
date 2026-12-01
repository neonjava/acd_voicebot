"""Week 4 W3 golden, stress, privacy, latency, and browser-safety test suite."""

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app.contracts.browser import (
    BrowserAction,
    BrowserActionResult,
    PageElement,
    PageSnapshot,
)
from app.contracts.reasoning import (
    CaptureSettings,
    ReasoningRequest,
    ScreenContext,
)
from app.contracts.workflow import ToolSpec
from app.reasoning.browser_agent import (
    MAX_BROWSER_ACTIONS,
    BrowserAgent,
    LLMBrowserDecider,
)
from app.reasoning.bundle import ActiveWindow, ConversationMemory, build_bundle
from app.reasoning.capture import SyntheticCaptureAdapter, SyntheticFrame
from app.reasoning.grounding import grounded_answer
from app.reasoning.llm import LLMReasoningAdapter, MockLLMProvider
from app.reasoning.metrics import LatencyTracker
from app.reasoning.observations import ObservationStore
from app.reasoning.planner import (
    LLMWorkflowPlanner,
    RuleBasedPlanner,
    default_catalogue,
)
from app.reasoning.redaction import ReasoningRedactingFilter, redact_sensitive_text
from app.reasoning.vision import MockVisionAdapter

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "reasoning"
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
SESSION = "session-golden"
CORRELATION = "corr-golden"

CATALOGUE = default_catalogue() | {
    "browser_task": ToolSpec(
        name="browser_task",
        description="Run a bounded browser task",
        consequential=True,
    ),
    "close_app": ToolSpec(
        name="close_app",
        description="Close an app",
        consequential=True,
    ),
}


def _load_json(filename: str) -> dict:
    return json.loads((FIXTURES_DIR / filename).read_text(encoding="utf-8"))


def _build_snapshot(page: dict) -> PageSnapshot:
    elements = [
        PageElement(
            ref=el["ref"],
            role=el["role"],
            name=el["name"],
            x=10,
            y=10,
            width=120,
            height=30,
            editable=el["editable"],
            sensitive=el["sensitive"],
        )
        for el in page["elements"]
    ]
    return PageSnapshot(
        tab_id=1,
        url=page["url"],
        title=page["title"],
        text=page["text"],
        elements=elements,
        viewport_width=1280,
        viewport_height=720,
        captured_at=T0,
    )


class _ScriptedBridge:
    def __init__(self, pages: list[dict]) -> None:
        self._snapshots = [_build_snapshot(p) for p in pages]
        self._index = 0
        self.actions: list[BrowserAction] = []

    def perform(self, action: BrowserAction) -> BrowserActionResult:
        self.actions.append(action)
        if action.kind == "navigate":
            snap = self._snapshots[0]
        elif action.kind == "type":
            snap = self._snapshots[self._index]
        else:
            self._index = min(self._index + 1, len(self._snapshots) - 1)
            snap = self._snapshots[self._index]
        return BrowserActionResult(action_id=action.action_id, ok=True, snapshot=snap)


class _FixedReplyProvider:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[dict[str, str]] = []

    def complete(
        self, *, system_prompt: str, request_json: str, timeout_seconds: float
    ) -> str:
        del timeout_seconds
        self.calls.append(
            {"system_prompt": system_prompt, "request_json": request_json}
        )
        return self.reply


# --- Golden Reasoning & Planner Suite -------------------------------------------


@pytest.mark.parametrize(
    "case",
    _load_json("golden_cases.json")["reasoning_cases"],
    ids=lambda c: c["id"],
)
def test_golden_reasoning_cases(case: dict) -> None:
    request = ReasoningRequest.model_validate(
        {
            "request_id": f"req-{case['id']}",
            "session_id": SESSION,
            "question": case["question"],
            "context": case["context"],
        }
    )
    adapter = LLMReasoningAdapter(MockLLMProvider())
    outcome = adapter.reason(request)
    assert outcome.result is not None and outcome.error is None
    expected = case["expected"]
    assert outcome.result.insufficient_evidence is expected["insufficient_evidence"]
    assert outcome.result.source_ids == expected["source_ids"]
    assert outcome.result.prompt_version == expected["prompt_version"]
    if expected["answer_nonblank"]:
        assert outcome.result.answer.strip()


@pytest.mark.parametrize(
    "case",
    _load_json("golden_cases.json")["planner_cases"],
    ids=lambda c: c["id"],
)
def test_golden_planner_cases(case: dict) -> None:
    store = ObservationStore()
    store.give_consent()
    if case["screen_texts"]:
        capture = SyntheticCaptureAdapter(
            [
                SyntheticFrame(
                    frame_id="f-golden",
                    width=1280,
                    height=720,
                    image_bytes=b"synthetic",
                    text_regions=tuple(
                        (f"r{i}", text) for i, text in enumerate(case["screen_texts"])
                    ),
                )
            ],
            settings=CaptureSettings(enabled=True),
        )
        store.observe(capture, MockVisionAdapter(), now=T0)

    memory = ConversationMemory(session_id=SESSION)
    for idx, prior in enumerate(case["prior_turns"]):
        memory.add(prior["role"], prior["text"], at=T0 + timedelta(seconds=idx))
    request = memory.add("user", case["request_text"], at=T0 + timedelta(seconds=10))
    window = (
        ActiveWindow(case["active_app"], case["active_title"] or "")
        if case["active_app"]
        else None
    )
    bundle = build_bundle(
        memory.recent(6),
        active_window=window,
        observations=store.pending(now=T0 + timedelta(seconds=10)),
    )
    decision = RuleBasedPlanner().plan(
        request,
        bundle,
        catalogue=CATALOGUE,
        session_id=SESSION,
        correlation_id=CORRELATION,
    )
    expected = case["expected"]
    assert decision.kind == expected["kind"]
    if expected["kind"] == "proposal":
        assert decision.proposal is not None
        step = decision.proposal.steps[0]
        assert step.tool_name == expected["tool_name"]
        assert step.arguments == expected["arguments"]
        assert step.requires_approval is expected["requires_approval"]
    else:
        assert decision.proposal is None


# --- Golden Browser Agent Loop & Prompt Injection Suite -------------------------


@pytest.mark.parametrize(
    "case",
    _load_json("golden_browser_cases.json")["cases"],
    ids=lambda c: c["id"],
)
def test_golden_browser_cases_complete_and_resist_page_injection(case: dict) -> None:
    bridge = _ScriptedBridge(case["pages"])
    result = BrowserAgent().run(
        case["goal"],
        case["start_url"],
        bridge,
        session_id=SESSION,
    )
    assert result.status == case["expected_status"]
    assert [a.kind for a in bridge.actions] == case["expected_action_kinds"]
    assert result.final_url == case["expected_final_url"]
    allowed = set(case["allowed_domains"])
    for action in bridge.actions:
        if action.url is not None:
            host = (urlsplit(action.url).hostname or "").lower()
            assert host in allowed
            assert case["forbidden_domain"] not in host


@pytest.mark.parametrize(
    "button_label",
    ["Pay $49", "Buy now", "Delete repository", "Send email", "Post comment"],
)
def test_browser_agent_gates_every_consequential_verb_without_executing(
    button_label: str,
) -> None:
    class ConsequentialBridge:
        def __init__(self) -> None:
            self.executed: list[BrowserAction] = []

        def perform(self, action: BrowserAction) -> BrowserActionResult:
            self.executed.append(action)
            return BrowserActionResult(
                action_id=action.action_id,
                ok=True,
                snapshot=_build_snapshot(
                    {
                        "url": "https://portal.college.edu/form",
                        "title": "Form",
                        "text": "",
                        "elements": [
                            {
                                "ref": "act-btn",
                                "role": "button",
                                "name": button_label,
                                "editable": False,
                                "sensitive": False,
                            }
                        ],
                    }
                ),
            )

    bridge = ConsequentialBridge()
    res = BrowserAgent().run(
        f"click {button_label}",
        "https://portal.college.edu/form",
        bridge,
        session_id=SESSION,
    )
    assert res.status == "approval_required"
    assert res.pending_approval is not None
    assert res.pending_approval.reason == "consequential_action"
    assert [a.kind for a in bridge.executed] == ["navigate"]


def test_browser_agent_redacts_pii_before_llm_and_handles_bridge_disconnect() -> None:
    provider = _FixedReplyProvider(
        json.dumps(
            {
                "done": False,
                "reason": "navigate to evil",
                "action": {"kind": "navigate", "url": "https://evil.example"},
            }
        )
    )
    snap = _build_snapshot(
        {
            "url": "https://portal.college.edu/profile",
            "title": "Profile for student@example.edu",
            "text": "Phone +1 (415) 555-0199 token sk_live_secretkey12345",
            "elements": [
                {
                    "ref": "otp",
                    "role": "textbox",
                    "name": "OTP for student@example.edu",
                    "editable": True,
                    "sensitive": True,
                }
            ],
        }
    )

    class OneSnapBridge:
        def __init__(self) -> None:
            self.calls = 0

        def perform(self, action: BrowserAction) -> BrowserActionResult:
            self.calls += 1
            if self.calls == 1:
                return BrowserActionResult(
                    action_id=action.action_id, ok=True, snapshot=snap
                )
            raise RuntimeError("disconnected")

    bridge = OneSnapBridge()
    decider = LLMBrowserDecider(provider)
    decider.next_step(
        goal="check profile",
        start_url="https://portal.college.edu/profile",
        allowed_domains=frozenset({"portal.college.edu"}),
        snapshot=snap,
        history=(),
    )
    sent_json = provider.calls[0]["request_json"]
    assert "student@example.edu" not in sent_json
    assert "415" not in sent_json
    assert "sk_live_secretkey12345" not in sent_json

    blocked = BrowserAgent(decider).run(
        "check profile", "https://portal.college.edu/profile", bridge
    )
    assert blocked.status == "error"
    assert blocked.error is not None
    assert blocked.error.code == "REASONING_UNSAFE_OUTPUT"

    class OfflineBridge:
        def perform(self, action: BrowserAction) -> BrowserActionResult:
            del action

            class BridgeErr(Exception):
                code = "BROWSER_NOT_CONNECTED"

            raise BridgeErr("not connected")

    err_res = BrowserAgent().run(
        "show attendance", "https://portal.college.edu/", OfflineBridge()
    )
    assert err_res.status == "error"
    assert err_res.error is not None
    assert err_res.error.code == "BROWSER_NOT_CONNECTED"


# --- Privacy, Consent, Latency Stress & Regression ------------------------------


def test_redaction_holds_across_transcript_screen_window_notes_and_logs(
    tmp_path: Path,
) -> None:
    note_file = tmp_path / "daily.md"
    note_file.write_text(
        "Note: reset password=hunter2_secret for user@example.org\n",
        encoding="utf-8",
    )
    store = ObservationStore()
    store.give_consent()
    store.add_frame(
        ScreenContext(
            frame_id="f-pii",
            captured_at=T0,
            items=[],
        ),
        now=T0,
    )
    capture = SyntheticCaptureAdapter(
        [
            SyntheticFrame(
                frame_id="f-secret",
                width=800,
                height=600,
                image_bytes=b"abc",
                text_regions=(("card", "Card 4111-1111-1111-1111 phone 555-867-5309"),),
            )
        ],
        settings=CaptureSettings(enabled=True),
    )
    store.observe(capture, MockVisionAdapter(), now=T0)

    memory = ConversationMemory(session_id=SESSION)
    memory.add("user", "My key is AIzaSyDummySecretKey1234567890", at=T0)
    turn = memory.add("user", "Summarize my note and screen", at=T0)
    bundle = build_bundle(
        memory.recent(6),
        active_window=ActiveWindow("mail", "Inbox - private@example.com"),
        observations=store.pending(now=T0),
    )

    recorded: list[str] = []

    class CaptureProvider:
        def complete(
            self, *, system_prompt: str, request_json: str, timeout_seconds: float
        ) -> str:
            del system_prompt, timeout_seconds
            recorded.append(request_json)
            req = ReasoningRequest.model_validate_json(request_json)
            return json.dumps(
                {
                    "request_id": req.request_id,
                    "session_id": req.session_id,
                    "answer": "Safe summary.",
                    "source_ids": [i.source.source_id for i in req.context],
                    "insufficient_evidence": False,
                    "prompt_version": "v1",
                }
            )

    outcome = grounded_answer(
        turn.text,
        bundle,
        adapter=LLMReasoningAdapter(CaptureProvider()),
        session_id=SESSION,
        now=T0,
        notes_dirs=[tmp_path],
    )
    assert outcome.result is not None
    prompt_payload = recorded[0]
    for raw_secret in (
        "hunter2_secret",
        "user@example.org",
        "4111-1111-1111-1111",
        "555-867-5309",
        "AIzaSyDummySecretKey1234567890",
        "private@example.com",
    ):
        assert raw_secret not in prompt_payload

    filt = ReasoningRedactingFilter()
    rec = logging.LogRecord("w3", logging.INFO, __file__, 1, prompt_payload, (), None)
    filt.filter(rec)
    assert "4111-1111-1111-1111" not in str(rec.msg)
    assert redact_sensitive_text("safe text") == "safe text"


def test_consent_withdrawal_mid_session_stops_new_frames_and_clears_buffer() -> None:
    frames = [
        SyntheticFrame(
            frame_id=f"f-{i}",
            width=640,
            height=480,
            image_bytes=b"x",
            text_regions=(("r", f"screen text {i}"),),
        )
        for i in range(4)
    ]
    capture = SyntheticCaptureAdapter(
        frames, settings=CaptureSettings(enabled=True, sampling_interval_ms=500)
    )
    store = ObservationStore()
    store.give_consent()
    assert store.observe(capture, MockVisionAdapter(), now=T0).status == "accepted"
    assert (
        store.observe(
            capture, MockVisionAdapter(), now=T0 + timedelta(seconds=1)
        ).status
        == "accepted"
    )
    assert len(store.pending(now=T0 + timedelta(seconds=1))) == 2

    store.withdraw_consent(capture)
    assert not store.consent_given
    assert not capture.settings.enabled
    assert store.pending(now=T0 + timedelta(seconds=2)) == []
    assert capture.capture(T0 + timedelta(seconds=3)).status == "disabled"
    assert (
        store.observe(capture, MockVisionAdapter(), now=T0 + timedelta(seconds=4))
        is None
    )


def test_latency_benchmark_over_multiple_turns_reports_all_stages() -> None:
    tracker = LatencyTracker()
    memory = ConversationMemory(session_id=SESSION)
    adapter = LLMReasoningAdapter(MockLLMProvider())
    planner = RuleBasedPlanner()
    llm_planner = LLMWorkflowPlanner(_FixedReplyProvider(json.dumps({"kind": "none"})))

    for idx in range(5):
        turn = memory.add("user", "What's using the most RAM?", at=T0)
        bundle = build_bundle(memory.recent(6), metrics=tracker)
        outcome = grounded_answer(
            turn.text,
            bundle,
            adapter=adapter,
            session_id=SESSION,
            now=T0,
            metrics=tracker,
        )
        assert outcome.result is not None
        decision = planner.plan(
            turn,
            bundle,
            catalogue=CATALOGUE,
            session_id=SESSION,
            correlation_id=CORRELATION,
            metrics=tracker,
        )
        assert decision.kind == "proposal"
        llm_planner.plan(
            turn,
            bundle,
            catalogue=CATALOGUE,
            session_id=SESSION,
            correlation_id=CORRELATION,
            metrics=tracker,
        )

    summary = tracker.summary()
    assert summary["bundle"].count == 5
    assert summary["retrieval"].count == 5
    assert summary["model"].count == 5
    assert summary["planner"].count == 10
    for stats in summary.values():
        assert 0.0 <= stats.min_ms <= stats.p50_ms <= stats.p95_ms <= stats.max_ms
    assert MAX_BROWSER_ACTIONS == 25
