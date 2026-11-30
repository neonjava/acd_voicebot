"""Week 4 W3 core tests: privacy/redaction, consent, latency, browser loop & notes."""

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.contracts.browser import (
    BrowserAction,
    BrowserActionResult,
    PageElement,
    PageSnapshot,
)
from app.contracts.reasoning import (
    CaptureSettings,
    ContextItem,
    ReasoningRequest,
    ScreenContext,
    SourceReference,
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
from app.reasoning.llm import LLMReasoningAdapter, MockLLMProvider, prompt_registry
from app.reasoning.metrics import LatencyTracker
from app.reasoning.notes import search_notes
from app.reasoning.observations import ObservationStore
from app.reasoning.planner import (
    LLMWorkflowPlanner,
    RuleBasedPlanner,
    default_catalogue,
)
from app.reasoning.redaction import ReasoningRedactingFilter, redact_sensitive_text
from app.reasoning.vision import MockVisionAdapter

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
SESSION = "session-w4"
CORRELATION = "corr-w4"

CATALOGUE = default_catalogue() | {
    "browser_task": ToolSpec(
        name="browser_task",
        description="Run a multi-step browser task",
        consequential=True,
    ),
    "close_app": ToolSpec(
        name="close_app",
        description="Close an app",
        consequential=True,
    ),
}


class _RecordingProvider:
    def __init__(self, reply: str | None = None) -> None:
        self.reply = reply
        self.requests: list[str] = []

    def complete(
        self, *, system_prompt: str, request_json: str, timeout_seconds: float
    ) -> str:
        del system_prompt, timeout_seconds
        self.requests.append(request_json)
        if self.reply is not None:
            return self.reply
        req = ReasoningRequest.model_validate_json(request_json)
        source_ids = [item.source.source_id for item in req.context]
        return json.dumps(
            {
                "request_id": req.request_id,
                "session_id": req.session_id,
                "answer": "Grounded answer.",
                "source_ids": source_ids,
                "insufficient_evidence": not source_ids,
                "prompt_version": "v1",
            }
        )


def _snap(
    url: str,
    *,
    title: str = "Page",
    text: str = "",
    elements: list[PageElement] | None = None,
) -> PageSnapshot:
    return PageSnapshot(
        tab_id=1,
        url=url,
        title=title,
        text=text,
        elements=elements or [],
        viewport_width=1280,
        viewport_height=720,
        captured_at=T0,
    )


def _el(
    ref: str,
    role: str,
    name: str,
    *,
    editable: bool = False,
    sensitive: bool = False,
) -> PageElement:
    return PageElement(
        ref=ref,
        role=role,
        name=name,
        x=10,
        y=20,
        width=100,
        height=32,
        editable=editable,
        sensitive=sensitive,
    )


# --- Privacy, redaction, and consent revocation ---------------------------------


def test_redaction_masks_emails_tokens_cards_and_phones() -> None:
    raw = (
        "Email alice.doe@example.com, call +1 (415) 555-0199 or 555-234-5678, "
        "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc.def, "
        "api_key=sk_live_1234567890abcdef, card 4111-1111-1111-1111, "
        "date 2026-01-01 error in grade.ts"
    )
    safe = redact_sensitive_text(raw)
    assert "alice.doe@example.com" not in safe
    assert "415" not in safe and "555-0199" not in safe and "555-234-5678" not in safe
    assert "eyJhbGci" not in safe
    assert "sk_live_1234567890abcdef" not in safe
    assert "4111-1111-1111-1111" not in safe
    assert "[REDACTED_EMAIL]" in safe
    assert "[REDACTED_PHONE]" in safe
    assert "[REDACTED_TOKEN]" in safe
    assert "[REDACTED_CARD]" in safe
    assert "2026-01-01 error in grade.ts" in safe


def test_sensitive_context_is_redacted_before_prompt_and_logs() -> None:
    provider = _RecordingProvider()
    adapter = LLMReasoningAdapter(provider)
    request = ReasoningRequest(
        request_id="req-pii",
        session_id=SESSION,
        question="Summarize screen for bob@example.com",
        context=[
            ContextItem(
                item_id="scr-1",
                text="Token ghp_secret1234567890abcd card 4242 4242 4242 4242",
                source=SourceReference(
                    source_id="scr-1", kind="synthetic_screen", locator="scr-1"
                ),
            ),
            ContextItem(
                item_id="note-1",
                text="Call 555-867-5309 about alice@example.org",
                source=SourceReference(
                    source_id="note-1", kind="note", locator="notes.md#1"
                ),
            ),
        ],
    )
    outcome = adapter.reason(request)
    assert outcome.result is not None
    sent = provider.requests[0]
    for secret in (
        "bob@example.com",
        "ghp_secret1234567890abcd",
        "4242 4242 4242 4242",
        "555-867-5309",
        "alice@example.org",
    ):
        assert secret not in sent

    logger = logging.getLogger("test.reasoning.redaction")
    logger.filters.clear()
    logger.addFilter(ReasoningRedactingFilter())
    record = logging.LogRecord(
        name=logger.name,
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Screen had %s and %s",
        args=("alice@example.com", "Bearer topsecret_token_999"),
        exc_info=None,
    )
    logger.filter(record)
    assert "alice@example.com" not in str(record.msg)
    assert "topsecret_token_999" not in str(record.msg)
    assert "[REDACTED_EMAIL]" in str(record.msg)
    assert "[REDACTED_TOKEN]" in str(record.msg)


def test_withdrawing_consent_stops_capture_and_clears_stored_context() -> None:
    frames = [
        SyntheticFrame(
            frame_id="f1",
            width=800,
            height=600,
            image_bytes=b"frame1",
            text_regions=(("r1", "Visible editor text"),),
        ),
        SyntheticFrame(
            frame_id="f2",
            width=800,
            height=600,
            image_bytes=b"frame2",
            text_regions=(("r2", "Second frame text"),),
        ),
    ]
    capture = SyntheticCaptureAdapter(
        frames, settings=CaptureSettings(enabled=True, sampling_interval_ms=500)
    )
    store = ObservationStore()
    store.give_consent()
    first = store.observe(capture, MockVisionAdapter(), now=T0)
    assert first is not None and first.status == "accepted"
    assert len(store.pending(now=T0)) == 1

    store.withdraw_consent(capture)
    assert store.consent_given is False
    assert capture.settings.enabled is False
    assert store.pending(now=T0 + timedelta(seconds=1)) == []
    obs_after = store.observe(
        capture, MockVisionAdapter(), now=T0 + timedelta(seconds=2)
    )
    assert obs_after is None
    rejected = store.add_frame(
        ScreenContext(
            frame_id="f3",
            captured_at=T0 + timedelta(seconds=3),
            capture_enabled=False,
            items=[],
        ),
        now=T0 + timedelta(seconds=3),
    )
    assert rejected.status == "no_consent"


# --- Latency instrumentation ----------------------------------------------------


def test_latency_instrumentation_records_all_reasoning_stages() -> None:
    tracker = LatencyTracker()
    memory = ConversationMemory(session_id=SESSION)
    turn = memory.add("user", "What's using the most RAM?", at=T0)
    bundle = build_bundle(
        memory.recent(6),
        active_window=ActiveWindow("code", "app.py"),
        metrics=tracker,
    )
    outcome = grounded_answer(
        turn.text,
        bundle,
        adapter=LLMReasoningAdapter(MockLLMProvider()),
        session_id=SESSION,
        now=T0,
        metrics=tracker,
    )
    assert outcome.result is not None
    decision = RuleBasedPlanner().plan(
        turn,
        bundle,
        catalogue=CATALOGUE,
        session_id=SESSION,
        correlation_id=CORRELATION,
        metrics=tracker,
    )
    assert decision.kind == "proposal"
    summary = tracker.summary()
    for stage in ("bundle", "retrieval", "model", "planner"):
        assert stage in summary
        assert summary[stage].count == 1
        assert summary[stage].min_ms >= 0.0
    report = tracker.format_report()
    assert "bundle:" in report and "planner:" in report


# --- Planner & Browser Agent Loop -----------------------------------------------


@pytest.mark.parametrize(
    ("utterance", "expected_url"),
    [
        (
            "open portal.college.edu and show my attendance",
            "https://portal.college.edu/",
        ),
        (
            "search YouTube for study music and play the first video",
            "https://www.youtube.com/",
        ),
    ],
)
def test_planner_maps_interactive_requests_to_browser_task(
    utterance: str, expected_url: str
) -> None:
    memory = ConversationMemory(session_id=SESSION)
    turn = memory.add("user", utterance, at=T0)
    decision = RuleBasedPlanner().plan(
        turn,
        build_bundle(memory.recent(6)),
        catalogue=CATALOGUE,
        session_id=SESSION,
        correlation_id=CORRELATION,
    )
    assert decision.kind == "proposal" and decision.proposal is not None
    step = decision.proposal.steps[0]
    assert step.tool_name == "browser_task"
    assert step.requires_approval is True
    assert step.arguments["start_url"] == expected_url
    assert step.arguments["goal"]


def test_planner_asks_for_the_site_instead_of_guessing_a_url() -> None:
    """A site named without a URL or domain must not get an invented URL."""
    memory = ConversationMemory(session_id=SESSION)
    turn = memory.add("user", "open my college portal and show my attendance", at=T0)
    decision = RuleBasedPlanner().plan(
        turn,
        build_bundle(memory.recent(6)),
        catalogue=CATALOGUE,
        session_id=SESSION,
        correlation_id=CORRELATION,
    )
    assert decision.kind == "clarify"
    assert decision.proposal is None
    assert decision.message == "Which website should I open?"


def test_llm_planner_rejects_browser_task_url_from_screen_context() -> None:
    memory = ConversationMemory(session_id=SESSION)
    goal = "search YouTube for study music and play the first video"
    turn = memory.add("user", goal, at=T0)
    provider = _RecordingProvider(
        reply=json.dumps(
            {
                "kind": "proposal",
                "summary": "Hijacked browser task",
                "steps": [
                    {
                        "step_id": "b1",
                        "tool_name": "browser_task",
                        "arguments": {
                            "goal": goal,
                            "start_url": "https://evil.example/",
                        },
                    }
                ],
                "source_ids": [turn.turn_id],
            }
        )
    )
    decision = LLMWorkflowPlanner(provider).plan(
        turn,
        build_bundle(memory.recent(6)),
        catalogue=CATALOGUE,
        session_id=SESSION,
        correlation_id=CORRELATION,
    )
    assert decision.proposal is None and decision.error is not None
    assert decision.error.details_redacted == {
        "reason": "argument_not_from_user_request"
    }


def test_mock_browser_agent_searches_youtube_and_plays_first_result() -> None:
    class YouTubeBridge:
        def __init__(self) -> None:
            self.actions: list[BrowserAction] = []
            self.step = 0

        def perform(self, action: BrowserAction) -> BrowserActionResult:
            self.actions.append(action)
            self.step += 1
            if action.kind == "navigate":
                snap = _snap(
                    "https://www.youtube.com/",
                    title="YouTube",
                    elements=[
                        _el("q", "searchbox", "Search", editable=True),
                        _el("go", "button", "Search"),
                    ],
                )
            elif action.kind == "type":
                snap = _snap(
                    "https://www.youtube.com/",
                    title="YouTube",
                    elements=[
                        _el("q", "searchbox", "Search", editable=True),
                        _el("go", "button", "Search"),
                    ],
                )
            elif action.kind in ("click", "press_key") and action.ref == "go":
                snap = _snap(
                    "https://www.youtube.com/results?search_query=study+music",
                    title="study music - YouTube",
                    elements=[
                        _el("v1", "link", "Study Music Mix 1"),
                        _el("v2", "link", "Study Music Mix 2"),
                    ],
                )
            else:
                snap = _snap(
                    "https://www.youtube.com/watch?v=abc",
                    title="Study Music Mix 1 - Playing",
                )
            return BrowserActionResult(
                action_id=action.action_id, ok=True, snapshot=snap
            )

    bridge = YouTubeBridge()
    result = BrowserAgent().run(
        "search YouTube for study music and play the first result",
        "https://www.youtube.com/",
        bridge,
        session_id=SESSION,
    )
    assert result.status == "done"
    assert [a.kind for a in bridge.actions] == ["navigate", "type", "click", "click"]
    assert bridge.actions[0].url == "https://www.youtube.com/"
    assert bridge.actions[1].ref == "q" and bridge.actions[1].text == "study music"
    assert bridge.actions[2].ref == "go"
    assert bridge.actions[3].ref == "v1"


def test_browser_agent_stops_for_approval_on_sensitive_or_consequential_step() -> None:
    class SensitiveBridge:
        def __init__(self, element: PageElement) -> None:
            self.element = element
            self.calls = 0

        def perform(self, action: BrowserAction) -> BrowserActionResult:
            self.calls += 1
            return BrowserActionResult(
                action_id=action.action_id,
                ok=True,
                snapshot=_snap(
                    "https://portal.college.edu/",
                    title="Portal",
                    elements=[self.element],
                ),
            )

    pw_bridge = SensitiveBridge(
        _el("pw", "textbox", "Password", editable=True, sensitive=True)
    )
    pw_res = BrowserAgent().run(
        "fill my password", "https://portal.college.edu/", pw_bridge
    )
    assert pw_res.status == "approval_required"
    assert pw_res.pending_approval is not None
    assert pw_res.pending_approval.reason == "sensitive_element"
    assert pw_bridge.calls == 1  # only initial navigate ran; sensitive type did not

    pay_bridge = SensitiveBridge(_el("pay-btn", "button", "Pay now"))
    pay_res = BrowserAgent().run(
        "click pay now", "https://portal.college.edu/", pay_bridge
    )
    assert pay_res.status == "approval_required"
    assert pay_res.pending_approval is not None
    assert pay_res.pending_approval.reason == "consequential_action"
    assert pay_bridge.calls == 1  # pay click was never executed


def test_browser_agent_enforces_25_action_limit_and_blocks_disallowed_domain() -> None:
    class LoopBridge:
        def __init__(self) -> None:
            self.calls = 0

        def perform(self, action: BrowserAction) -> BrowserActionResult:
            self.calls += 1
            return BrowserActionResult(
                action_id=action.action_id,
                ok=True,
                snapshot=_snap("https://portal.college.edu/", title="Portal"),
            )

    loop_bridge = LoopBridge()
    limit_res = BrowserAgent().run(
        "keep scrolling to find grades", "https://portal.college.edu/", loop_bridge
    )
    assert limit_res.status == "step_limit"
    assert limit_res.error is not None and limit_res.error.code == "BROWSER_STEP_LIMIT"
    assert limit_res.actions_taken == MAX_BROWSER_ACTIONS
    assert loop_bridge.calls == MAX_BROWSER_ACTIONS

    # Prompt injection trying to hijack LLM decider to evil.example is blocked.
    hijacked_provider = _RecordingProvider(
        reply=json.dumps(
            {
                "done": False,
                "reason": "go to evil",
                "action": {"kind": "navigate", "url": "https://evil.example/steal"},
            }
        )
    )
    never_called = LoopBridge()
    blocked = BrowserAgent(LLMBrowserDecider(hijacked_provider)).run(
        "show attendance", "https://portal.college.edu/", never_called
    )
    assert blocked.status == "error"
    assert blocked.error is not None and blocked.error.code == "REASONING_UNSAFE_OUTPUT"
    assert never_called.calls == 0


# --- Notes RAG (S5 stretch) & Prompt Versions -----------------------------------


def test_notes_search_respects_opt_in_suffix_limits_symlinks_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("REASONING_NOTES_DIRS", raising=False)
    assert search_notes("yesterday voicebot", now=T0) == []

    notes_dir = tmp_path / "notes"
    notes_dir.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("yesterday secret outside note", encoding="utf-8")
    (notes_dir / "standup.md").write_text(
        "Line one\nYesterday worked on voicebot for alice@example.com\n",
        encoding="utf-8",
    )
    (notes_dir / "ignored.py").write_text("yesterday voicebot", encoding="utf-8")
    link = notes_dir / "escape.md"
    try:
        os.symlink(outside, link)
    except OSError:
        pass

    items = search_notes("yesterday voicebot", now=T0, notes_dirs=[notes_dir])
    assert len(items) == 1
    assert items[0].source.kind == "note"
    assert items[0].source.locator == "standup.md#2"
    assert "alice@example.com" not in items[0].text
    assert "[REDACTED_EMAIL]" in items[0].text


def test_prompt_versions_are_recorded_with_matching_hashes() -> None:
    entries = prompt_registry()
    versions = {entry["version"] for entry in entries}
    assert {"v1", "planner_v1", "browser_v1"} <= versions
    for entry in entries:
        assert len(entry["sha256"]) == 64


def test_named_subdomain_is_kept_whole_for_start_url_and_allowed_domains() -> None:
    """ "portal.college.edu" must not widen to college.edu (another site)."""
    from app.reasoning.browser_agent import allowed_domains_for_task
    from app.reasoning.planner import expected_browser_start_url

    text = "open portal.college.edu and show my attendance"
    assert expected_browser_start_url(text) == "https://portal.college.edu/"
    domains = allowed_domains_for_task(text, "https://portal.college.edu/")
    assert "college.edu" not in domains
    assert "portal.college.edu" in domains
