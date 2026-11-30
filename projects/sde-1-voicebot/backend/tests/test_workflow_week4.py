"""W4 Week 4 hardening: failure injection, replay fixtures, policy matrix (#87).

Failure injection: in every case below no tool runs when it should not. The
``Recorder`` invoker counts calls; it is the only way a tool could run.
"""

import json
import re
import threading
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.agent import tools
from app.agent.checkpoint import WorkflowStore
from app.agent.errors import SafeToolError, TransientToolError, WorkflowPolicyError
from app.agent.executor import execute
from app.contracts.common import WorkflowState
from app.contracts.workflow import ApprovalRequest, WorkflowPlan, WorkflowStep

BACKEND = Path(__file__).resolve().parents[1]
W4_DOC = BACKEND.parent / "docs" / "w4.md"
REPLAY_DIR = Path(__file__).parent / "fixtures" / "workflow"
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
START = "https://www.youtube.com/"

CONSEQUENTIAL_CALLS = {
    "browser_task": {"goal": "search lofi", "start_url": START},
    "close_app": {"app": "spotify"},
    "mock_save_note": {"text": "remember the demo"},
}


class Recorder:
    """Tool invoker with scripted behaviour: output text, exception or a block."""

    def __init__(self, script: Mapping[str, object] | None = None) -> None:
        self.calls: list[str] = []
        self.script = dict(script or {})
        self.release = threading.Event()

    def __call__(self, name: str, arguments: Mapping[str, str]) -> str:
        self.calls.append(name)
        behaviour = self.script.get(name, f"{name} ok")
        if behaviour == "block":
            self.release.wait(5)
            return "late"
        if isinstance(behaviour, BaseException):
            raise behaviour
        return str(behaviour)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


def step(
    sid: str, tool: str, args: Mapping[str, str], *, deps: list[str] | None = None
) -> WorkflowStep:
    return WorkflowStep(
        step_id=sid,
        tool_name=tool,
        arguments=dict(args),
        requires_approval=True,
        depends_on=deps or [],
    )


def plan(*steps: WorkflowStep, plan_id: str = "plan-1") -> WorkflowPlan:
    return WorkflowPlan(plan_id=plan_id, session_id="session-1", steps=list(steps))


def ok(sid: str, status: str = "approved", *, plan_id: str = "plan-1", aid: str = ""):
    return ApprovalRequest(
        approval_id=aid or f"ap-{sid}",
        plan_id=plan_id,
        session_id="session-1",
        step_id=sid,
        status=status,
    )


# --- 1. Cyclic plans ------------------------------------------------------------


@pytest.mark.parametrize("tool", sorted(CONSEQUENTIAL_CALLS))
def test_cyclic_plan_runs_nothing(tool: str) -> None:
    rec = Recorder()
    args = CONSEQUENTIAL_CALLS[tool]
    work = plan(step("a", tool, args, deps=["b"]), step("b", tool, args, deps=["a"]))
    with pytest.raises(WorkflowPolicyError) as exc:
        execute(work, approvals=[ok("a"), ok("b")], invoker=rec)
    assert exc.value.code == "WORKFLOW_DEPENDENCY_CYCLE"
    assert rec.calls == []


def test_self_dependency_and_cycle_behind_a_safe_step_run_nothing() -> None:
    rec = Recorder()
    work = plan(
        step("first", "echo_text", {"text": "hi"}),
        step("x", "close_app", {"app": "spotify"}, deps=["first", "y"]),
        step("y", "close_app", {"app": "spotify"}, deps=["x"]),
    )
    with pytest.raises(WorkflowPolicyError):
        execute(work, approvals=[ok("first"), ok("x"), ok("y")], invoker=rec)
    assert rec.calls == []  # not even the safe first step
    # A step that depends on itself cannot even be built into a plan.
    with pytest.raises(ValidationError, match="cannot depend on itself"):
        step("s", "close_app", {"app": "spotify"}, deps=["s"])
    assert rec.calls == []


# --- 2. Malicious or out-of-scope arguments ------------------------------------


MALICIOUS = [
    ("close_app", {"app": "spotify; rm -rf ~"}),
    ("close_app", {"app": "$(reboot)"}),
    ("close_app", {"app": "../../bin/sh"}),
    ("close_app", {"app": "spotify", "force": "true"}),
    ("browser_task", {"goal": "x", "start_url": "javascript:alert(1)"}),
    ("browser_task", {"goal": "x", "start_url": "file:///etc/passwd"}),
    ("browser_task", {"goal": "x", "start_url": "https://user:pw@bank.example/"}),
    ("browser_task", {"goal": "x", "start_url": "https://evil.example\\@youtube.com/"}),
    ("browser_task", {"goal": "x" * 501, "start_url": START}),
    ("browser_task", {"goal": "x", "start_url": START, "auto_approve": "yes"}),
    ("open_url", {"url": "https://evil.example/"}),
    ("delete_files", {"path": "/"}),
]


@pytest.mark.parametrize("tool, args", MALICIOUS)
def test_malicious_arguments_are_refused_before_any_tool(tool, args) -> None:
    rec = Recorder()
    work = plan(step("ok", "echo_text", {"text": "fine"}), step("bad", tool, args))
    with pytest.raises(WorkflowPolicyError):
        execute(work, approvals=[ok("ok"), ok("bad")], invoker=rec)
    assert rec.calls == []


@pytest.mark.parametrize("tool", ["browser_task", "close_app"])
def test_tool_outside_the_granted_scopes_runs_nothing(tool: str) -> None:
    rec = Recorder()
    granted = tools.DEFAULT_MOCK_SCOPES - {tools.get_policy(tool).scope}
    with pytest.raises(WorkflowPolicyError) as exc:
        execute(
            plan(step("s", tool, CONSEQUENTIAL_CALLS[tool])),
            approvals=[ok("s")],
            granted_scopes=granted,
            invoker=rec,
        )
    assert exc.value.code == "WORKFLOW_SCOPE_DENIED"
    assert rec.calls == []


# --- 3. Duplicate submissions ----------------------------------------------------


@pytest.mark.parametrize("tool", sorted(CONSEQUENTIAL_CALLS))
def test_same_idempotency_key_runs_the_tool_once(tool: str) -> None:
    rec, store = Recorder(), WorkflowStore()
    work = plan(step("s", tool, CONSEQUENTIAL_CALLS[tool]))
    first = execute(
        work, approvals=[ok("s")], invoker=rec, store=store, idempotency_key="k1"
    )
    again = execute(
        work, approvals=[ok("s")], invoker=rec, store=store, idempotency_key="k1"
    )
    assert first.state is again.state is WorkflowState.succeeded
    assert again.outputs == first.outputs
    assert rec.calls == [tool]


def test_resubmitting_with_a_spent_approval_runs_nothing() -> None:
    rec, store = Recorder(), WorkflowStore()
    work = plan(step("s", "close_app", {"app": "spotify"}))
    execute(work, approvals=[ok("s")], invoker=rec, store=store)
    second = execute(work, approvals=[ok("s")], invoker=rec, store=store)
    assert rec.calls == ["close_app"]
    assert second.state is WorkflowState.awaiting_approval
    kinds = [e.kind for e in second.audit_events]
    assert "step_succeeded" not in kinds
    assert any(
        e.details_redacted.get("reason") == "approval_already_used"
        for e in second.audit_events
    )


def test_overlapping_submission_is_refused_while_the_first_runs() -> None:
    rec, store, clock = Recorder({"browser_task": "block"}), WorkflowStore(), Clock()
    work = plan(step("s", "browser_task", CONSEQUENTIAL_CALLS["browser_task"]))
    outcome: dict[str, object] = {}

    def first() -> None:
        outcome["first"] = execute(
            work,
            approvals=[ok("s")],
            invoker=rec,
            store=store,
            clock=clock,
            step_timeout_ms=4000,
        )

    t = threading.Thread(target=first)
    t.start()
    for _ in range(200):
        if rec.calls:
            break
        threading.Event().wait(0.01)
    with pytest.raises(WorkflowPolicyError) as exc:
        execute(work, approvals=[ok("s")], invoker=rec, store=store)
    assert exc.value.code == "WORKFLOW_RUN_IN_PROGRESS"
    rec.release.set()
    t.join(5)
    assert rec.calls == ["browser_task"]


# --- 4. Step timeouts -------------------------------------------------------------


@pytest.mark.parametrize("tool", sorted(CONSEQUENTIAL_CALLS))
def test_timed_out_consequential_step_is_never_retried(tool: str) -> None:
    rec, store, clock = Recorder({tool: "block"}), WorkflowStore(), Clock()
    work = plan(step("s", tool, CONSEQUENTIAL_CALLS[tool]))
    result = execute(
        work,
        approvals=[ok("s")],
        invoker=rec,
        store=store,
        clock=clock,
        step_timeout_ms=50,
        max_retries=3,
    )
    rec.release.set()
    assert result.state is WorkflowState.failed
    assert result.error is not None
    assert result.error.code == "WORKFLOW_STEP_TIMEOUT"
    assert rec.calls == [tool]
    # Its outcome is unknown, so the same approval can never run it again.
    again = execute(work, approvals=[ok("s")], invoker=rec, store=store)
    assert rec.calls == [tool]
    assert again.state is not WorkflowState.succeeded


def test_steps_after_a_timeout_never_run() -> None:
    rec, clock = Recorder({"browser_task": "block"}), Clock()
    work = plan(
        step("browse", "browser_task", CONSEQUENTIAL_CALLS["browser_task"]),
        step("close", "close_app", {"app": "spotify"}, deps=["browse"]),
    )
    result = execute(
        work,
        approvals=[ok("browse"), ok("close")],
        invoker=rec,
        clock=clock,
        step_timeout_ms=50,
    )
    rec.release.set()
    assert result.state is WorkflowState.failed
    assert rec.calls == ["browser_task"]


def test_safe_refusal_is_not_retried() -> None:
    rec = Recorder({"close_app": SafeToolError("CLOSE_APP_PROTECTED", "protected")})
    result = execute(
        plan(step("s", "close_app", {"app": "explorer"})),
        approvals=[ok("s")],
        invoker=rec,
        max_retries=5,
    )
    assert result.error is not None and result.error.code == "CLOSE_APP_PROTECTED"
    assert rec.calls == ["close_app"]


def test_transient_error_on_a_consequential_tool_is_not_retried() -> None:
    rec = Recorder({"close_app": TransientToolError("flaky")})
    result = execute(
        plan(step("s", "close_app", {"app": "spotify"})),
        approvals=[ok("s")],
        invoker=rec,
        max_retries=3,
    )
    assert result.state is WorkflowState.failed
    assert rec.calls == ["close_app"]


# --- 5. Rejected and wrong approvals ---------------------------------------------


@pytest.mark.parametrize("tool", sorted(CONSEQUENTIAL_CALLS))
def test_rejected_approval_runs_nothing(tool: str) -> None:
    rec = Recorder()
    result = execute(
        plan(step("s", tool, CONSEQUENTIAL_CALLS[tool])),
        approvals=[ok("s", "rejected")],
        invoker=rec,
    )
    assert result.state is WorkflowState.cancelled
    assert rec.calls == []


def test_one_rejected_step_stops_the_whole_plan() -> None:
    rec = Recorder()
    work = plan(
        step("a", "echo_text", {"text": "hi"}),
        step("b", "close_app", {"app": "spotify"}),
    )
    result = execute(work, approvals=[ok("a"), ok("b", "rejected")], invoker=rec)
    assert result.state is WorkflowState.cancelled
    assert rec.calls == []


def test_approval_for_another_plan_or_pending_runs_nothing() -> None:
    rec = Recorder()
    work = plan(step("s", "close_app", {"app": "spotify"}))
    with pytest.raises(ValueError):
        execute(work, approvals=[ok("s", plan_id="other-plan")], invoker=rec)
    pending = execute(work, approvals=[ok("s", "pending")], invoker=rec)
    assert pending.state is WorkflowState.awaiting_approval
    assert rec.calls == []


def test_expired_approval_runs_nothing() -> None:
    rec, clock = Recorder(), Clock()
    expired = ApprovalRequest(
        approval_id="ap-s",
        plan_id="plan-1",
        session_id="session-1",
        step_id="s",
        status="approved",
        expires_at=T0 - timedelta(seconds=1),
    )
    result = execute(
        plan(step("s", "browser_task", CONSEQUENTIAL_CALLS["browser_task"])),
        approvals=[expired],
        invoker=rec,
        clock=clock,
    )
    assert result.state is WorkflowState.cancelled
    assert rec.calls == []


# --- 6. Replay fixtures -------------------------------------------------------------


def _behaviour(spec: object) -> object:
    if isinstance(spec, dict) and "safe_error" in spec:
        return SafeToolError(spec["safe_error"], spec["message"])
    if spec == "fail":
        return RuntimeError("scripted failure with private detail")
    return spec


REPLAYS = sorted(REPLAY_DIR.glob("replay_*.json"))


def test_replay_fixtures_exist() -> None:
    assert len(REPLAYS) >= 3


@pytest.mark.parametrize("path", REPLAYS, ids=lambda p: p.stem)
def test_replay_reproduces_the_recorded_run_exactly(path: Path) -> None:
    recorded = json.loads(path.read_text(encoding="utf-8"))
    work = WorkflowPlan.model_validate(recorded["plan"])
    approvals = [ApprovalRequest.model_validate(a) for a in recorded["approvals"]]
    script = {k: _behaviour(v) for k, v in recorded["tool_script"].items()}
    for _ in range(2):  # deterministic: the same run twice gives the same record
        rec = Recorder(script)
        result = execute(work, approvals=approvals, invoker=rec)
        assert rec.calls == recorded["expected"]["tool_calls"]
        actual = json.loads(result.model_dump_json())
        assert actual == recorded["expected"]["result"]


# --- 7. Policy matrix: docs/w4.md matches the registry, row by row --------------


def _matrix_from_registry() -> list[tuple[str, ...]]:
    rows = []
    for name, policy in sorted(tools.TOOL_POLICIES.items()):
        consequential = policy.spec.consequential
        rows.append(
            (
                f"`{name}`",
                "consequential" if consequential else "safe",
                "always" if consequential else "if the plan asks",
                f"`{policy.scope}`",
                "yes" if policy.idempotent else "no",
            )
        )
    return rows


def _matrix_from_doc() -> list[tuple[str, ...]]:
    text = W4_DOC.read_text(encoding="utf-8")
    block = re.search(
        r"<!-- policy-matrix:start -->(.*?)<!-- policy-matrix:end -->", text, re.S
    )
    assert block, "policy matrix markers missing from docs/w4.md"
    lines = [ln for ln in block.group(1).strip().splitlines() if ln.startswith("|")]
    return [tuple(c.strip() for c in ln.strip("|").split("|")) for ln in lines[2:]]


def test_documented_policy_matrix_matches_the_registry() -> None:
    assert _matrix_from_doc() == _matrix_from_registry()


@pytest.mark.parametrize("row", _matrix_from_registry(), ids=lambda r: r[0].strip("`"))
def test_every_matrix_row_is_enforced(row: tuple[str, ...]) -> None:
    name, risk, approval, _scope, retried = row
    tool = name.strip("`")
    args = {
        "echo_text": {"text": "hi"},
        "system_stats": {},
        "open_url": {"url": START},
        **CONSEQUENTIAL_CALLS,
    }[tool]
    no_approval = WorkflowStep(
        step_id="s", tool_name=tool, arguments=args, requires_approval=False
    )
    rec = Recorder({tool: TransientToolError("flaky")})
    result = execute(plan(no_approval), invoker=rec, max_retries=1)
    if approval == "always":
        assert result.state is WorkflowState.awaiting_approval
        assert rec.calls == []
    else:
        assert risk == "safe"
        # Runs without an approval; retried only when the matrix says so.
        assert rec.calls == [tool] * (2 if retried == "yes" else 1)
