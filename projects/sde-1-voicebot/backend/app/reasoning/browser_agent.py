"""Week 4 browser agent loop: snapshot -> choose BrowserAction -> safety gate -> act.

Given an approved ``browser_task`` goal and ``start_url``, the agent observes
``PageSnapshot``s through a bridge (W5's WebSocket ``BrowserBridge`` or a test
fake bridge) and executes one ``BrowserAction`` at a time, at most 25 actions.

Page text and element names are **untrusted data**:
- They never alter the user's goal or allowed domains.
- Navigation outside allowed domains is rejected before execution.
- Actions targeting ``sensitive`` elements (password, card, OTP) or steps that
  pay, buy, delete, send, or post are handed back for user approval instead of
  being executed.
"""

import asyncio
import inspect
import json
import re
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

from pydantic import ValidationError

from app.contracts.browser import (
    BrowserAction,
    BrowserActionResult,
    PageElement,
    PageSnapshot,
)
from app.contracts.common import ErrorEnvelope
from app.reasoning.llm import LLMProvider, ProviderTransientError
from app.reasoning.metrics import LatencyTracker
from app.reasoning.redaction import redact_sensitive_text

MAX_BROWSER_ACTIONS = 25
MAX_RAW_OUTPUT_CHARS = 20_000
PROMPT_PATH = Path(__file__).parent / "prompts" / "browser_v1.txt"

_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_HOSTNAME_RE = re.compile(rf"{_LABEL}(?:\.{_LABEL})*\.?")
_EXPLICIT_URL_RE = re.compile(r"https://[^\s'\"<>]+", re.IGNORECASE)
_DOMAIN_TOKEN_RE = re.compile(
    r"\b((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:com|org|net|edu|gov|io|dev|in|co))\b",
    re.IGNORECASE,
)

_CONSEQUENTIAL_STEP_RE = re.compile(
    r"\b(?:pay|paying|payment|buy|buying|purchase|checkout|place\s+order|"
    r"delete|deleting|remove|removing|send|sending|post|posting|publish|"
    r"transfer|submit\s+(?:order|payment|form|application|post|message))\b",
    re.IGNORECASE,
)

_SEARCH_GOAL_RE = re.compile(
    r"\bsearch(?:\s+(?:on\s+)?(?:youtube|github|[\w.-]+))?\s+(?:up\s+|for\s+)?"
    r"(?P<query>.+?)(?:\s+and\s+(?:play|open|click|select|watch|show)\b.*)?$",
    re.IGNORECASE,
)
_ORDINAL_WORDS: dict[str, int] = {
    "first": 0,
    "1st": 0,
    "second": 1,
    "2nd": 1,
    "third": 2,
    "3rd": 2,
    "fourth": 3,
    "4th": 3,
    "fifth": 4,
    "5th": 4,
}
_ORDINAL_RE = re.compile(
    r"\b(first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th)\b", re.IGNORECASE
)
_SITE_HOST_HINTS: dict[str, str] = {
    "youtube": "youtube.com",
    "github": "github.com",
}
_STOP_WORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "my",
        "on",
        "in",
        "to",
        "of",
        "a",
        "an",
        "open",
        "show",
        "go",
        "please",
        "result",
        "video",
        "first",
        "second",
        "third",
        "page",
    }
)


class BrowserBridgeProtocol(Protocol):
    """Bridge interface implemented by W5's BrowserBridge or test fakes."""

    def perform(self, action: BrowserAction) -> BrowserActionResult | Any: ...


@dataclass(frozen=True)
class BrowserStepRecord:
    """Safe event record for one executed browser action (no snapshot text)."""

    action: BrowserAction
    ok: bool
    error_code: str | None = None


@dataclass(frozen=True)
class BrowserApprovalPending:
    """Returned when a browser step needs fresh user approval before running."""

    action: BrowserAction
    reason: Literal["sensitive_element", "consequential_action"]
    element_ref: str | None = None


BrowserRunStatus = Literal["done", "approval_required", "step_limit", "error"]


@dataclass(frozen=True)
class BrowserRunResult:
    """Outcome of one bounded ``BrowserAgent.run`` execution."""

    status: BrowserRunStatus
    summary: str
    steps: tuple[BrowserStepRecord, ...] = ()
    pending_approval: BrowserApprovalPending | None = None
    error: ErrorEnvelope | None = None
    final_url: str | None = None
    actions_taken: int = 0


@dataclass(frozen=True)
class BrowserDecision:
    """Single-step decision from either the mock or LLM decider."""

    done: bool
    summary: str = ""
    kind: Literal[
        "read_page", "navigate", "click", "type", "press_key", "scroll", "wait"
    ] = "read_page"
    ref: str | None = None
    url: str | None = None
    text: str | None = None
    key: str | None = None
    scroll_y: int | None = None
    reason: str = ""


class BrowserDeciderProtocol(Protocol):
    def next_step(
        self,
        *,
        goal: str,
        start_url: str,
        allowed_domains: frozenset[str],
        snapshot: PageSnapshot | None,
        history: Sequence[BrowserStepRecord],
    ) -> BrowserDecision: ...


def _extract_valid_https_host(url: str) -> str | None:
    if not url or "\\" in url or any(ch.isspace() for ch in url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if (
        parts.scheme != "https"
        or parts.username is not None
        or parts.password is not None
    ):
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or not _HOSTNAME_RE.fullmatch(host):
        return None
    return host


def _expand_domain(host: str) -> set[str]:
    expanded = {host}
    if host.startswith("www.") and len(host) > 4:
        expanded.add(host[4:])
    return expanded


def allowed_domains_for_task(
    goal: str,
    start_url: str,
    extra_domains: Iterable[str] | None = None,
) -> frozenset[str]:
    """Compute allowed domains strictly from ``start_url``, ``goal``, and caller."""
    start_host = _extract_valid_https_host(start_url)
    if start_host is None:
        raise ValueError("start_url must be a safe https URL")
    domains = _expand_domain(start_host)
    for match in _EXPLICIT_URL_RE.findall(goal):
        host = _extract_valid_https_host(match.rstrip(".,!?)"))
        if host is not None:
            domains.update(_expand_domain(host))
    for match in _DOMAIN_TOKEN_RE.findall(goal):
        domains.update(_expand_domain(match.lower()))
    lowered = goal.casefold()
    for hint, host in _SITE_HOST_HINTS.items():
        if re.search(rf"\b{re.escape(hint)}\b", lowered):
            domains.update(_expand_domain(host))
    if extra_domains is not None:
        for domain in extra_domains:
            cleaned = domain.strip().lower().rstrip(".")
            if cleaned and _HOSTNAME_RE.fullmatch(cleaned):
                domains.update(_expand_domain(cleaned))
    return frozenset(domains)


def url_in_allowed_domains(url: str, allowed_domains: frozenset[str]) -> bool:
    host = _extract_valid_https_host(url)
    if host is None:
        return False
    return any(
        host == allowed or host.endswith(f".{allowed}") for allowed in allowed_domains
    )


def _find_element(snapshot: PageSnapshot | None, ref: str | None) -> PageElement | None:
    if snapshot is None or ref is None:
        return None
    for element in snapshot.elements:
        if element.ref == ref:
            return element
    return None


def _is_consequential_step(
    *,
    action: BrowserAction,
    element: PageElement | None,
    reason: str,
) -> bool:
    haystack = " ".join(
        part
        for part in (
            element.name if element is not None else "",
            action.text or "",
            reason,
        )
        if part
    )
    return _CONSEQUENTIAL_STEP_RE.search(haystack) is not None


def _safe_error(
    code: str, message: str, *, correlation_id: str, **details: str
) -> ErrorEnvelope:
    return ErrorEnvelope(
        code=code,
        message_safe_for_user=message,
        retryable=False,
        correlation_id=correlation_id,
        details_redacted=dict(details),
    )


def _target_ordinal(goal: str) -> int:
    match = _ORDINAL_RE.search(goal)
    if match is None:
        return 0
    return _ORDINAL_WORDS.get(match.group(1).lower(), 0)


def _search_query(goal: str) -> str | None:
    match = _SEARCH_GOAL_RE.search(goal)
    if match is None:
        return None
    query = match.group("query").strip(" .?!")
    return query or None


def _goal_keywords(goal: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", goal.casefold())
    return {w for w in words if len(w) >= 3 and w not in _STOP_WORDS}


def _find_search_input(elements: Sequence[PageElement]) -> PageElement | None:
    for el in elements:
        if el.editable and not el.sensitive:
            role_low = el.role.casefold()
            name_low = el.name.casefold()
            if "search" in role_low or "search" in name_low:
                return el
    for el in elements:
        if el.editable and not el.sensitive:
            return el
    return None


def _find_search_button(elements: Sequence[PageElement]) -> PageElement | None:
    for el in elements:
        if el.role.casefold() == "button" and "search" in el.name.casefold():
            return el
    return None


def _result_elements(elements: Sequence[PageElement]) -> list[PageElement]:
    results: list[PageElement] = []
    for el in elements:
        role_low = el.role.casefold()
        name_low = el.name.casefold()
        if role_low not in ("link", "button", "listitem"):
            continue
        if not el.name.strip():
            continue
        if any(skip in name_low for skip in ("search", "sign in", "home", "skip")):
            continue
        results.append(el)
    return results


class MockBrowserDecider:
    """Deterministic browser-loop decider for tests and mock demos."""

    def next_step(
        self,
        *,
        goal: str,
        start_url: str,
        allowed_domains: frozenset[str],
        snapshot: PageSnapshot | None,
        history: Sequence[BrowserStepRecord],
    ) -> BrowserDecision:
        del allowed_domains
        if snapshot is None:
            return BrowserDecision(
                done=False,
                kind="navigate",
                url=start_url,
                reason="Open start page",
            )

        clicked_refs = {
            rec.action.ref
            for rec in history
            if rec.action.kind == "click" and rec.action.ref is not None
        }
        typed_refs = {
            rec.action.ref
            for rec in history
            if rec.action.kind == "type" and rec.action.ref is not None
        }

        query = _search_query(goal)
        if query is not None:
            if "/watch" in snapshot.url or (
                any(k in snapshot.title.casefold() for k in ("playing", "watch"))
                and clicked_refs
            ):
                return BrowserDecision(
                    done=True,
                    summary=f"Playing result for '{query}' on {snapshot.url}.",
                )

            results_page = (
                "search_query=" in snapshot.url
                or "/results" in snapshot.url
                or (typed_refs and bool(_result_elements(snapshot.elements)))
            )
            if results_page:
                candidates = _result_elements(snapshot.elements)
                if candidates:
                    idx = min(_target_ordinal(goal), len(candidates) - 1)
                    target = candidates[idx]
                    if target.ref not in clicked_refs:
                        return BrowserDecision(
                            done=False,
                            kind="click",
                            ref=target.ref,
                            reason=f"Play result: {target.name}",
                        )
                    return BrowserDecision(
                        done=True,
                        summary=f"Opened '{target.name}' on {snapshot.url}.",
                    )

            search_box = _find_search_input(snapshot.elements)
            if search_box is not None and search_box.ref not in typed_refs:
                return BrowserDecision(
                    done=False,
                    kind="type",
                    ref=search_box.ref,
                    text=query,
                    reason=f"Type search query '{query}'",
                )

            if typed_refs and not results_page:
                search_btn = _find_search_button(snapshot.elements)
                if search_btn is not None and search_btn.ref not in clicked_refs:
                    return BrowserDecision(
                        done=False,
                        kind="click",
                        ref=search_btn.ref,
                        reason="Click search button",
                    )
                if not any(rec.action.kind == "press_key" for rec in history):
                    return BrowserDecision(
                        done=False,
                        kind="press_key",
                        key="Enter",
                        reason="Submit search with Enter",
                    )

        # Generic element matching for portal / sensitive / consequential tests.
        keywords = _goal_keywords(goal)
        best_el: PageElement | None = None
        best_score = 0
        for el in snapshot.elements:
            if el.ref in clicked_refs or el.ref in typed_refs:
                continue
            el_words = set(re.findall(r"[a-z0-9]+", el.name.casefold()))
            score = len(keywords & el_words)
            if el.sensitive and any(
                w in goal.casefold()
                for w in ("password", "card", "otp", "code", "login", "sign in")
            ):
                score += 1
            if score > best_score:
                best_score = score
                best_el = el

        if best_el is not None:
            if best_el.editable:
                return BrowserDecision(
                    done=False,
                    kind="type",
                    ref=best_el.ref,
                    text="demo-input",
                    reason=f"Type into {best_el.name or best_el.ref}",
                )
            return BrowserDecision(
                done=False,
                kind="click",
                ref=best_el.ref,
                reason=f"Click {best_el.name or best_el.ref}",
            )

        if clicked_refs or typed_refs:
            safe_title = redact_sensitive_text(snapshot.title or snapshot.url)
            return BrowserDecision(
                done=True,
                summary=f"Completed task on {safe_title}.",
            )

        return BrowserDecision(
            done=False,
            kind="scroll",
            scroll_y=300,
            reason="Scroll page looking for target",
        )


class LLMBrowserDecider:
    """Browser-loop decider backed by an ``LLMProvider`` with strict JSON checks."""

    def __init__(
        self,
        provider: LLMProvider,
        *,
        timeout_seconds: float = 10.0,
    ) -> None:
        if type(timeout_seconds) not in (int, float) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self.provider = provider
        self.timeout_seconds = float(timeout_seconds)
        self.system_prompt = PROMPT_PATH.read_text(encoding="utf-8")

    def next_step(
        self,
        *,
        goal: str,
        start_url: str,
        allowed_domains: frozenset[str],
        snapshot: PageSnapshot | None,
        history: Sequence[BrowserStepRecord],
    ) -> BrowserDecision:
        del start_url
        safe_snapshot: dict[str, Any] | None = None
        if snapshot is not None:
            safe_snapshot = {
                "tab_id": snapshot.tab_id,
                "url": snapshot.url,
                "title": redact_sensitive_text(snapshot.title),
                "text": redact_sensitive_text(snapshot.text),
                "elements": [
                    {
                        "ref": el.ref,
                        "role": el.role,
                        "name": redact_sensitive_text(el.name),
                        "editable": el.editable,
                        "sensitive": el.sensitive,
                    }
                    for el in snapshot.elements
                ],
            }
        request_json = json.dumps(
            {
                "goal": redact_sensitive_text(goal),
                "allowed_domains": sorted(allowed_domains),
                "history": [
                    {
                        "kind": rec.action.kind,
                        "ref": rec.action.ref,
                        "ok": rec.ok,
                        "error_code": rec.error_code,
                    }
                    for rec in history
                ],
                "snapshot": safe_snapshot,
            }
        )
        raw = self.provider.complete(
            system_prompt=self.system_prompt,
            request_json=request_json,
            timeout_seconds=self.timeout_seconds,
        )
        if not isinstance(raw, str) or len(raw) > MAX_RAW_OUTPUT_CHARS:
            raise ValueError("REASONING_MALFORMED_OUTPUT")
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise ValueError("REASONING_MALFORMED_OUTPUT") from exc
        if not isinstance(data, dict) or type(data.get("done")) is not bool:
            raise ValueError("REASONING_MALFORMED_OUTPUT")
        if data["done"]:
            summary = data.get("summary")
            if not isinstance(summary, str) or not summary.strip():
                raise ValueError("REASONING_MALFORMED_OUTPUT")
            return BrowserDecision(done=True, summary=summary.strip())

        action_data = data.get("action")
        if not isinstance(action_data, dict):
            raise ValueError("REASONING_MALFORMED_OUTPUT")
        reason = data.get("reason")
        reason_str = reason.strip() if isinstance(reason, str) else ""
        try:
            return BrowserDecision(
                done=False,
                kind=action_data["kind"],
                ref=action_data.get("ref"),
                url=action_data.get("url"),
                text=action_data.get("text"),
                key=action_data.get("key"),
                scroll_y=action_data.get("scroll_y"),
                reason=reason_str,
            )
        except (KeyError, TypeError, ValidationError) as exc:
            raise ValueError("REASONING_MALFORMED_OUTPUT") from exc


class BrowserAgent:
    """Runs the bounded snapshot -> BrowserAction -> safety-gate -> bridge loop."""

    def __init__(
        self,
        decider: BrowserDeciderProtocol | None = None,
        *,
        max_actions: int = MAX_BROWSER_ACTIONS,
        correlation_id: str = "browser-agent",
    ) -> None:
        if type(max_actions) is not int or not 1 <= max_actions <= MAX_BROWSER_ACTIONS:
            raise ValueError(
                f"max_actions must be an integer between 1 and {MAX_BROWSER_ACTIONS}"
            )
        if not isinstance(correlation_id, str) or not correlation_id.strip():
            raise ValueError("correlation_id must be nonblank")
        self.decider: BrowserDeciderProtocol = (
            decider if decider is not None else MockBrowserDecider()
        )
        self.max_actions = max_actions
        self.correlation_id = correlation_id

    def _perform_sync(
        self, bridge: BrowserBridgeProtocol, action: BrowserAction
    ) -> BrowserActionResult:
        result = bridge.perform(action)
        if inspect.isawaitable(result):

            async def _await() -> BrowserActionResult:
                return await result

            return asyncio.run(_await())
        return result

    async def _perform_async(
        self, bridge: BrowserBridgeProtocol, action: BrowserAction
    ) -> BrowserActionResult:
        result = bridge.perform(action)
        if inspect.isawaitable(result):
            return await result
        return result

    def _run_loop_prepare(
        self,
        goal: str,
        start_url: str,
        session_id: str,
        allowed_domains: Iterable[str] | None,
    ) -> frozenset[str]:
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("goal must be nonblank")
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id must be nonblank")
        return allowed_domains_for_task(goal, start_url, allowed_domains)

    def _next_decision(
        self,
        *,
        goal: str,
        start_url: str,
        domains: frozenset[str],
        snapshot: PageSnapshot | None,
        history: list[BrowserStepRecord],
        metrics: LatencyTracker | None,
    ) -> tuple[BrowserDecision | None, BrowserRunResult | None]:
        try:
            if metrics is not None:
                with metrics.measure("browser_step"):
                    decision = self.decider.next_step(
                        goal=goal,
                        start_url=start_url,
                        allowed_domains=domains,
                        snapshot=snapshot,
                        history=tuple(history),
                    )
            else:
                decision = self.decider.next_step(
                    goal=goal,
                    start_url=start_url,
                    allowed_domains=domains,
                    snapshot=snapshot,
                    history=tuple(history),
                )
            return decision, None
        except TimeoutError:
            code, msg = "REASONING_TIMEOUT", "Browser reasoning timed out."
        except ProviderTransientError:
            code, msg = (
                "REASONING_PROVIDER_UNAVAILABLE",
                "Browser reasoning provider is unavailable.",
            )
        except ValueError as exc:
            code = (
                "REASONING_MALFORMED_OUTPUT"
                if "REASONING_MALFORMED_OUTPUT" in str(exc)
                else "REASONING_UNSAFE_OUTPUT"
            )
            msg = "Browser agent produced an invalid step."
        except Exception:  # noqa: BLE001 - never expose raw provider errors
            code, msg = "REASONING_PROVIDER_ERROR", "Browser agent failed safely."
        return None, BrowserRunResult(
            status="error",
            summary=msg,
            steps=tuple(history),
            error=_safe_error(code, msg, correlation_id=self.correlation_id),
            final_url=snapshot.url if snapshot else None,
            actions_taken=len(history),
        )

    def _build_and_gate_action(
        self,
        *,
        decision: BrowserDecision,
        step_index: int,
        session_id: str,
        domains: frozenset[str],
        snapshot: PageSnapshot | None,
        history: list[BrowserStepRecord],
    ) -> tuple[BrowserAction | None, BrowserRunResult | None]:
        if decision.done:
            return None, BrowserRunResult(
                status="done",
                summary=redact_sensitive_text(decision.summary or "Task finished."),
                steps=tuple(history),
                final_url=snapshot.url if snapshot else None,
                actions_taken=len(history),
            )

        try:
            action = BrowserAction(
                action_id=f"act-{step_index}-{uuid.uuid4().hex[:8]}",
                session_id=session_id,
                kind=decision.kind,
                ref=decision.ref,
                url=decision.url,
                text=decision.text,
                key=decision.key,
                scroll_y=decision.scroll_y,
            )
        except ValidationError:
            return None, BrowserRunResult(
                status="error",
                summary="Browser action failed schema validation.",
                steps=tuple(history),
                error=_safe_error(
                    "REASONING_MALFORMED_OUTPUT",
                    "Browser action failed validation.",
                    correlation_id=self.correlation_id,
                ),
                final_url=snapshot.url if snapshot else None,
                actions_taken=len(history),
            )

        if action.kind == "navigate" and action.url is not None:
            if not url_in_allowed_domains(action.url, domains):
                return None, BrowserRunResult(
                    status="error",
                    summary="Blocked navigation outside allowed domains.",
                    steps=tuple(history),
                    error=_safe_error(
                        "REASONING_UNSAFE_OUTPUT",
                        "Navigation outside allowed domains was blocked.",
                        correlation_id=self.correlation_id,
                        reason="domain_not_allowed",
                    ),
                    final_url=snapshot.url if snapshot else None,
                    actions_taken=len(history),
                )

        target_el = _find_element(snapshot, action.ref)
        if action.ref is not None and snapshot is not None and target_el is None:
            return None, BrowserRunResult(
                status="error",
                summary="Blocked action targeting an unknown page element.",
                steps=tuple(history),
                error=_safe_error(
                    "REASONING_UNSAFE_OUTPUT",
                    "Action targeted an unknown element ref.",
                    correlation_id=self.correlation_id,
                    reason="unknown_element_ref",
                ),
                final_url=snapshot.url,
                actions_taken=len(history),
            )

        if target_el is not None and target_el.sensitive:
            return None, BrowserRunResult(
                status="approval_required",
                summary=(
                    f"Approval required before interacting with sensitive "
                    f"element '{target_el.ref}'."
                ),
                steps=tuple(history),
                pending_approval=BrowserApprovalPending(
                    action=action,
                    reason="sensitive_element",
                    element_ref=target_el.ref,
                ),
                final_url=snapshot.url if snapshot else None,
                actions_taken=len(history),
            )

        if _is_consequential_step(
            action=action, element=target_el, reason=decision.reason
        ):
            return None, BrowserRunResult(
                status="approval_required",
                summary=(
                    "Approval required before performing a consequential "
                    "browser action."
                ),
                steps=tuple(history),
                pending_approval=BrowserApprovalPending(
                    action=action,
                    reason="consequential_action",
                    element_ref=action.ref,
                ),
                final_url=snapshot.url if snapshot else None,
                actions_taken=len(history),
            )
        return action, None

    def _record_result(
        self,
        *,
        action: BrowserAction,
        result: BrowserActionResult,
        domains: frozenset[str],
        snapshot: PageSnapshot | None,
        history: list[BrowserStepRecord],
    ) -> tuple[PageSnapshot | None, BrowserRunResult | None]:
        history.append(
            BrowserStepRecord(
                action=action,
                ok=result.ok,
                error_code=result.error_code,
            )
        )
        next_snapshot = snapshot
        if result.snapshot is not None:
            if not url_in_allowed_domains(result.snapshot.url, domains):
                return next_snapshot, BrowserRunResult(
                    status="error",
                    summary="Stopped after page redirected outside allowed domains.",
                    steps=tuple(history),
                    error=_safe_error(
                        "REASONING_UNSAFE_OUTPUT",
                        "Page navigated outside allowed domains.",
                        correlation_id=self.correlation_id,
                        reason="domain_not_allowed",
                    ),
                    final_url=snapshot.url if snapshot else None,
                    actions_taken=len(history),
                )
            next_snapshot = result.snapshot

        if not result.ok:
            return next_snapshot, BrowserRunResult(
                status="error",
                summary="Browser extension reported an action error.",
                steps=tuple(history),
                error=_safe_error(
                    result.error_code or "BROWSER_ACTION_FAILED",
                    "Browser action failed on the active page.",
                    correlation_id=self.correlation_id,
                ),
                final_url=next_snapshot.url if next_snapshot else None,
                actions_taken=len(history),
            )
        return next_snapshot, None

    def _bridge_error_result(
        self,
        exc: Exception,
        snapshot: PageSnapshot | None,
        history: list[BrowserStepRecord],
    ) -> BrowserRunResult:
        code = getattr(exc, "code", None)
        safe_code = code if isinstance(code, str) and code.strip() else "BROWSER_ERROR"
        return BrowserRunResult(
            status="error",
            summary="Browser bridge execution failed.",
            steps=tuple(history),
            error=_safe_error(
                safe_code,
                "Browser action could not be completed.",
                correlation_id=self.correlation_id,
            ),
            final_url=snapshot.url if snapshot else None,
            actions_taken=len(history),
        )

    def _step_limit_result(
        self,
        snapshot: PageSnapshot | None,
        history: list[BrowserStepRecord],
    ) -> BrowserRunResult:
        return BrowserRunResult(
            status="step_limit",
            summary=f"Stopped at the {self.max_actions}-action safety limit.",
            steps=tuple(history),
            error=_safe_error(
                "BROWSER_STEP_LIMIT",
                f"Browser agent stopped after {self.max_actions} actions.",
                correlation_id=self.correlation_id,
                max_actions=str(self.max_actions),
            ),
            final_url=snapshot.url if snapshot else None,
            actions_taken=len(history),
        )

    async def run_async(
        self,
        goal: str,
        start_url: str,
        bridge: BrowserBridgeProtocol,
        *,
        session_id: str = "session-browser",
        allowed_domains: Iterable[str] | None = None,
        metrics: LatencyTracker | None = None,
    ) -> BrowserRunResult:
        """Execute up to ``max_actions`` browser steps asynchronously."""
        domains = self._run_loop_prepare(goal, start_url, session_id, allowed_domains)
        history: list[BrowserStepRecord] = []
        snapshot: PageSnapshot | None = None

        for step_index in range(1, self.max_actions + 1):
            decision, err = self._next_decision(
                goal=goal,
                start_url=start_url,
                domains=domains,
                snapshot=snapshot,
                history=history,
                metrics=metrics,
            )
            if err is not None or decision is None:
                assert err is not None
                return err

            action, gate_result = self._build_and_gate_action(
                decision=decision,
                step_index=step_index,
                session_id=session_id,
                domains=domains,
                snapshot=snapshot,
                history=history,
            )
            if gate_result is not None or action is None:
                assert gate_result is not None
                if gate_result.status == "done" and gate_result.final_url is None:
                    return BrowserRunResult(
                        status="done",
                        summary=gate_result.summary,
                        steps=gate_result.steps,
                        final_url=start_url,
                        actions_taken=gate_result.actions_taken,
                    )
                return gate_result

            try:
                result = await self._perform_async(bridge, action)
            except Exception as exc:
                return self._bridge_error_result(exc, snapshot, history)

            snapshot, rec_err = self._record_result(
                action=action,
                result=result,
                domains=domains,
                snapshot=snapshot,
                history=history,
            )
            if rec_err is not None:
                return rec_err

        return self._step_limit_result(snapshot, history)

    def run(
        self,
        goal: str,
        start_url: str,
        bridge: BrowserBridgeProtocol,
        *,
        session_id: str = "session-browser",
        allowed_domains: Iterable[str] | None = None,
        metrics: LatencyTracker | None = None,
    ) -> BrowserRunResult:
        """Execute up to ``max_actions`` browser steps (sync or async bridge)."""
        domains = self._run_loop_prepare(goal, start_url, session_id, allowed_domains)
        history: list[BrowserStepRecord] = []
        snapshot: PageSnapshot | None = None

        for step_index in range(1, self.max_actions + 1):
            decision, err = self._next_decision(
                goal=goal,
                start_url=start_url,
                domains=domains,
                snapshot=snapshot,
                history=history,
                metrics=metrics,
            )
            if err is not None or decision is None:
                assert err is not None
                return err

            action, gate_result = self._build_and_gate_action(
                decision=decision,
                step_index=step_index,
                session_id=session_id,
                domains=domains,
                snapshot=snapshot,
                history=history,
            )
            if gate_result is not None or action is None:
                assert gate_result is not None
                if gate_result.status == "done" and gate_result.final_url is None:
                    return BrowserRunResult(
                        status="done",
                        summary=gate_result.summary,
                        steps=gate_result.steps,
                        final_url=start_url,
                        actions_taken=gate_result.actions_taken,
                    )
                return gate_result

            try:
                result = self._perform_sync(bridge, action)
            except Exception as exc:
                return self._bridge_error_result(exc, snapshot, history)

            snapshot, rec_err = self._record_result(
                action=action,
                result=result,
                domains=domains,
                snapshot=snapshot,
                history=history,
            )
            if rec_err is not None:
                return rec_err

        return self._step_limit_result(snapshot, history)
