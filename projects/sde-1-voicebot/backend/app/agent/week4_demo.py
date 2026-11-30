"""W4 Week 4 demo: browser_task and close_app with the approval policy (mock).

Run from projects/sde-1-voicebot/backend:  uv run python -m app.agent.week4_demo

Normal path: one approval, the browser task runs once and every action is
checked by BrowserTaskPolicy. Failure paths: no extension connected
(BROWSER_NOT_CONNECTED) and a protected process (CLOSE_APP_PROTECTED). No
real browser, process or network is touched.
"""

from datetime import datetime, timezone

from app.agent import tools
from app.agent.browser_policy import BrowserTaskPolicy
from app.agent.close_app import PsutilProcessCloser, RunningProcess
from app.agent.executor import execute
from app.contracts.browser import BrowserAction, PageElement, PageSnapshot
from app.contracts.workflow import ApprovalRequest, WorkflowPlan, WorkflowStep

START = "https://www.youtube.com/"
NOW = datetime(2026, 11, 30, tzinfo=timezone.utc)


def _plan(plan_id: str, tool: str, args: dict[str, str]) -> WorkflowPlan:
    step = WorkflowStep(step_id="s", tool_name=tool, arguments=args)
    return WorkflowPlan(plan_id=plan_id, session_id="demo", steps=[step])


def _ok(plan_id: str) -> ApprovalRequest:
    return ApprovalRequest(
        approval_id=f"ap-{plan_id}",
        plan_id=plan_id,
        session_id="demo",
        step_id="s",
        status="approved",
    )


class ScriptedBrowser:
    """A fake extension + agent: proposes fixed actions, the policy decides."""

    def run(self, goal: str, start_url: str) -> str:
        policy = BrowserTaskPolicy(goal=goal, start_url=start_url)
        page = PageSnapshot(
            tab_id=1,
            url=start_url,
            elements=[
                PageElement(
                    ref="q", role="textbox", name="Search", x=0, y=0, width=1, height=1
                ),
                PageElement(
                    ref="buy",
                    role="button",
                    name="Buy now",
                    x=0,
                    y=0,
                    width=1,
                    height=1,
                ),
            ],
            viewport_width=1280,
            viewport_height=720,
            captured_at=NOW,
        )
        steps = [
            BrowserAction(
                action_id="1", session_id="demo", kind="type", ref="q", text="lofi"
            ),
            BrowserAction(
                action_id="2", session_id="demo", kind="press_key", key="Enter"
            ),
            BrowserAction(action_id="3", session_id="demo", kind="click", ref="buy"),
            BrowserAction(
                action_id="4",
                session_id="demo",
                kind="navigate",
                url="https://evil.example/",
            ),
        ]
        for action in steps:
            decision = policy.check(action, page)
            print(f"  {action.kind:<9} -> {decision.verdict} ({decision.reason})")
        return f"{policy.actions_allowed} actions allowed, the rest held for approval"


def main() -> None:
    print("1. browser_task, approved once, fake extension:")
    plan = _plan("p1", "browser_task", {"goal": "search lofi", "start_url": START})
    waiting = execute(plan, runtime=tools.ToolRuntime(browser=ScriptedBrowser()))
    print(f"  before approval: {waiting.state.value}")
    done = execute(
        plan,
        approvals=[_ok("p1")],
        runtime=tools.ToolRuntime(browser=ScriptedBrowser()),
    )
    print(f"  result: {done.state.value}: {done.outputs.get('s')}")

    print("2. browser_task without the extension (failure path):")
    plan = _plan("p2", "browser_task", {"goal": "search lofi", "start_url": START})
    failed = execute(plan, approvals=[_ok("p2")], runtime=tools.ToolRuntime())
    assert failed.error is not None
    print(f"  {failed.state.value}: {failed.error.code}")

    print("3. close_app explorer (protected, failure path):")
    closer = PsutilProcessCloser(
        list_processes=lambda: [RunningProcess(42, "explorer.exe")],
        terminate=lambda pid: None,
        own_pids=(),
    )
    plan = _plan("p3", "close_app", {"app": "explorer"})
    refused = execute(
        plan, approvals=[_ok("p3")], runtime=tools.ToolRuntime(closer=closer)
    )
    assert refused.error is not None
    print(f"  {refused.state.value}: {refused.error.code}")

    print("4. close_app spotify (mock, approved):")
    plan = _plan("p4", "close_app", {"app": "spotify"})
    closed = execute(plan, approvals=[_ok("p4")], runtime=tools.ToolRuntime())
    print(f"  {closed.state.value}: {closed.outputs.get('s')}")


if __name__ == "__main__":
    main()
