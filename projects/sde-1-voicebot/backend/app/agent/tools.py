"""Allow-listed workflow tools and their registry policies.

Each tool has a registry policy: one permission scope, an argument validator and
whether a repeated call is harmless (idempotent). The policy lives here, not in
the plan, so a plan cannot widen what a tool may do.

Week 3 adds two real tools for the co-pilot (docs/product.md, scenarios S2/S3):

- ``system_stats`` (safe, read-only): RAM and CPU usage and the top processes.
- ``open_url`` (safe only for allow-listed sites): opens a page in the browser.

Week 4 adds the two consequential tools of the browser co-pilot (contracts.md,
"W3 / W4: tools for the demo scenarios"):

- ``browser_task`` (one approval per task): hands the approved goal and start
  site to the browser agent; every action inside it is checked by
  ``BrowserTaskPolicy`` (``app.agent.browser_policy``). Without a connected
  extension it fails with the safe error ``BROWSER_NOT_CONNECTED``.
- ``close_app`` (always asks first): closes a running app by name, never a
  protected system process (``app.agent.close_app``).

Mock mode is the default: ``invoke_tool`` uses ``MOCK_RUNTIME``, which returns
fixture stats and only records URLs. Real stats and a real browser need a
``ToolRuntime`` built with ``ToolRuntime.real()`` (see ``runtime_from_env``).
"""

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlsplit

from app.agent.browser_policy import MAX_GOAL_CHARS, https_host
from app.agent.close_app import (
    ProcessCloser,
    PsutilProcessCloser,
    RecordingProcessCloser,
    validate_app_name,
)
from app.agent.errors import SafeToolError, WorkflowPolicyError
from app.agent.system_tools import (
    MockSystemStatsProvider,
    PsutilSystemStatsProvider,
    RecordingUrlOpener,
    SystemStatsProvider,
    UrlOpener,
    WebbrowserUrlOpener,
    format_system_stats,
)
from app.contracts.workflow import ToolSpec

MAX_TEXT_LENGTH = 1000
MAX_URL_LENGTH = 2048
DEFAULT_ALLOWED_HOSTS: frozenset[str] = frozenset({"youtube.com", "github.com"})
# Plain ASCII DNS labels only. A host with anything else ("%", ";", "_") may be
# parsed differently by the browser than by urlsplit, so it is never opened.
_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_HOSTNAME = re.compile(rf"{_LABEL}(?:\.{_LABEL})*\.?")

ArgumentValidator = Callable[[Mapping[str, str], frozenset[str]], None]


def _invalid(message: str) -> WorkflowPolicyError:
    return WorkflowPolicyError("WORKFLOW_INVALID_ARGUMENTS", message)


def _validate_text(arguments: Mapping[str, str], _hosts: frozenset[str]) -> None:
    if not isinstance(arguments, Mapping) or set(arguments) != {"text"}:
        raise _invalid("tool requires exactly one text argument")
    text = arguments["text"]
    if not isinstance(text, str):
        raise _invalid("tool requires exactly one text argument")
    if not text.strip():
        raise _invalid("tool text must be nonblank")
    if len(text) > MAX_TEXT_LENGTH:
        raise _invalid(f"tool text must be at most {MAX_TEXT_LENGTH} characters")


def _validate_no_arguments(
    arguments: Mapping[str, str], _hosts: frozenset[str]
) -> None:
    if not isinstance(arguments, Mapping) or arguments:
        raise _invalid("tool takes no arguments")


def host_is_allowed(host: str, allowed_hosts: frozenset[str]) -> bool:
    """True for an allow-listed host or one of its subdomains (www.youtube.com)."""
    host = host.lower().rstrip(".")
    return any(
        host == allowed or host.endswith("." + allowed) for allowed in allowed_hosts
    )


def _validate_url(arguments: Mapping[str, str], allowed_hosts: frozenset[str]) -> None:
    if not isinstance(arguments, Mapping) or set(arguments) != {"url"}:
        raise _invalid("open_url requires exactly one url argument")
    url = arguments["url"]
    if not isinstance(url, str) or not url.strip():
        raise _invalid("url must be a nonblank string")
    if len(url) > MAX_URL_LENGTH or any(ch.isspace() for ch in url):
        raise _invalid("url is too long or contains whitespace")
    if "\\" in url:
        # Browsers read a backslash as "/" in https links, so
        # https://evil.example\.youtube.com opens evil.example although
        # urlsplit reports a youtube.com subdomain.
        raise WorkflowPolicyError(
            "WORKFLOW_URL_NOT_ALLOWED", "links with a backslash are not allowed"
        )
    try:
        parts = urlsplit(url)
    except ValueError as exc:  # e.g. "https://[x" or NFKC-unsafe characters
        raise WorkflowPolicyError(
            "WORKFLOW_URL_NOT_ALLOWED", "this link cannot be parsed safely"
        ) from exc
    if parts.scheme != "https":
        raise WorkflowPolicyError(
            "WORKFLOW_URL_NOT_ALLOWED", "only https links can be opened"
        )
    if parts.username is not None or parts.password is not None:
        raise WorkflowPolicyError(
            "WORKFLOW_URL_NOT_ALLOWED", "links with credentials are not allowed"
        )
    if (
        not parts.hostname
        or not _HOSTNAME.fullmatch(parts.hostname)
        or not host_is_allowed(parts.hostname, allowed_hosts)
    ):
        raise WorkflowPolicyError(
            "WORKFLOW_URL_NOT_ALLOWED", "this site is not on the allow-list"
        )


def _validate_browser_task(
    arguments: Mapping[str, str], _hosts: frozenset[str]
) -> None:
    if not isinstance(arguments, Mapping) or set(arguments) != {"goal", "start_url"}:
        raise _invalid("browser_task requires exactly goal and start_url")
    goal, start_url = arguments["goal"], arguments["start_url"]
    if not isinstance(goal, str) or not 1 <= len(goal.strip()) <= MAX_GOAL_CHARS:
        raise _invalid(f"goal must be 1-{MAX_GOAL_CHARS} characters")
    if not isinstance(start_url, str) or len(start_url) > MAX_URL_LENGTH:
        raise _invalid("start_url must be a string of at most 2048 characters")
    if https_host(start_url) is None:
        raise WorkflowPolicyError(
            "WORKFLOW_URL_NOT_ALLOWED", "start_url must be a plain https link"
        )


def _validate_close_app(arguments: Mapping[str, str], _hosts: frozenset[str]) -> None:
    if not isinstance(arguments, Mapping) or set(arguments) != {"app"}:
        raise _invalid("close_app requires exactly one app argument")
    try:
        validate_app_name(arguments["app"])
    except ValueError as exc:
        raise _invalid(str(exc)) from exc


@dataclass(frozen=True)
class ToolPolicy:
    spec: ToolSpec
    scope: str
    validate: ArgumentValidator
    idempotent: bool


TOOL_POLICIES: dict[str, ToolPolicy] = {
    "echo_text": ToolPolicy(
        spec=ToolSpec(
            name="echo_text", description="Return supplied text", consequential=False
        ),
        scope="text:read",
        validate=_validate_text,
        idempotent=True,
    ),
    "mock_save_note": ToolPolicy(
        spec=ToolSpec(
            name="mock_save_note",
            description="Simulate saving a note without writing it",
            consequential=True,
        ),
        scope="notes:write",
        validate=_validate_text,
        idempotent=False,
    ),
    "system_stats": ToolPolicy(
        spec=ToolSpec(
            name="system_stats",
            description="Read RAM and CPU usage and the top processes by memory",
            consequential=False,
        ),
        scope="system:read",
        validate=_validate_no_arguments,
        idempotent=True,
    ),
    "open_url": ToolPolicy(
        spec=ToolSpec(
            name="open_url",
            description="Open an allow-listed https page in the browser",
            consequential=False,
        ),
        scope="browser:open",
        validate=_validate_url,
        # Opening twice opens two tabs, so it is never retried.
        idempotent=False,
    ),
    "browser_task": ToolPolicy(
        spec=ToolSpec(
            name="browser_task",
            description="Do a task in the user's browser (one approval per task)",
            consequential=True,
        ),
        scope="browser:act",
        validate=_validate_browser_task,
        idempotent=False,
    ),
    "close_app": ToolPolicy(
        spec=ToolSpec(
            name="close_app",
            description="Close a running app by name (always asks first)",
            consequential=True,
        ),
        scope="apps:close",
        validate=_validate_close_app,
        idempotent=False,
    ),
}

TOOL_SPECS: dict[str, ToolSpec] = {
    name: policy.spec for name, policy in TOOL_POLICIES.items()
}

# In mock mode every tool is harmless, so the default grants every scope.
# Callers can pass a narrower set to the executor.
DEFAULT_MOCK_SCOPES: frozenset[str] = frozenset(
    policy.scope for policy in TOOL_POLICIES.values()
)


def get_policy(tool_name: str) -> ToolPolicy:
    if tool_name not in TOOL_POLICIES:
        raise WorkflowPolicyError("WORKFLOW_UNKNOWN_TOOL", "unknown workflow tool")
    return TOOL_POLICIES[tool_name]


def validate_tool_call(
    tool_name: str,
    arguments: Mapping[str, str],
    *,
    allowed_hosts: frozenset[str] = DEFAULT_ALLOWED_HOSTS,
) -> None:
    """Validate the allow-list and the tool's exact arguments before invocation."""
    get_policy(tool_name).validate(arguments, allowed_hosts)


def check_scope(tool_name: str, granted_scopes: frozenset[str]) -> None:
    """Reject a tool whose registry scope was not granted to this run."""
    policy = get_policy(tool_name)
    if policy.scope not in granted_scopes:
        raise WorkflowPolicyError(
            "WORKFLOW_SCOPE_DENIED", f"scope '{policy.scope}' was not granted"
        )


class BrowserTaskRunner(Protocol):
    """Runs one approved browser task (the W3 agent loop over the W5 bridge).

    It must check every action with a ``BrowserTaskPolicy`` built from the same
    goal and start URL, and raise ``SafeToolError`` for refusals.
    """

    def run(self, goal: str, start_url: str) -> str: ...


@dataclass(frozen=True)
class ToolRuntime:
    """Where the real tools get their data and side effects from.

    ``browser`` is ``None`` until an extension is connected; ``browser_task``
    then fails with ``BROWSER_NOT_CONNECTED``.
    """

    stats: SystemStatsProvider = field(default_factory=MockSystemStatsProvider)
    opener: UrlOpener = field(default_factory=RecordingUrlOpener)
    allowed_hosts: frozenset[str] = DEFAULT_ALLOWED_HOSTS
    mode: str = "mock"
    closer: ProcessCloser = field(default_factory=RecordingProcessCloser)
    browser: BrowserTaskRunner | None = None

    @classmethod
    def real(
        cls,
        *,
        allowed_hosts: frozenset[str] = DEFAULT_ALLOWED_HOSTS,
        browser: BrowserTaskRunner | None = None,
    ) -> "ToolRuntime":
        return cls(
            stats=PsutilSystemStatsProvider(),
            opener=WebbrowserUrlOpener(),
            allowed_hosts=allowed_hosts,
            mode="real",
            closer=PsutilProcessCloser(),
            browser=browser,
        )

    def invoke(self, tool_name: str, arguments: Mapping[str, str]) -> str:
        """Invoke one validated tool; usable as the executor's ``invoker``."""
        validate_tool_call(tool_name, arguments, allowed_hosts=self.allowed_hosts)
        if tool_name == "echo_text":
            return arguments["text"]
        if tool_name == "mock_save_note":
            return f"Mock note saved: {arguments['text']}"
        if tool_name == "system_stats":
            return format_system_stats(self.stats.snapshot())
        if tool_name == "open_url":
            self.opener.open(arguments["url"])
            return f"Opened {urlsplit(arguments['url']).hostname}"
        if tool_name == "browser_task":
            if self.browser is None:
                raise SafeToolError(
                    "BROWSER_NOT_CONNECTED",
                    "The Jarvis browser extension is not connected.",
                )
            return self.browser.run(arguments["goal"], arguments["start_url"])
        if tool_name == "close_app":
            return self.closer.close(arguments["app"])
        raise WorkflowPolicyError("WORKFLOW_UNKNOWN_TOOL", "unknown workflow tool")


MOCK_RUNTIME = ToolRuntime()


def runtime_from_env() -> ToolRuntime:
    """Build the runtime from ``WORKFLOW_TOOLS_MODE`` and ``WORKFLOW_ALLOWED_HOSTS``.

    ``WORKFLOW_TOOLS_MODE`` is ``mock`` (default) or ``real``.
    ``WORKFLOW_ALLOWED_HOSTS`` is a comma-separated list such as
    ``youtube.com,github.com``.
    """
    mode = os.getenv("WORKFLOW_TOOLS_MODE", "mock").strip().lower()
    raw_hosts = os.getenv("WORKFLOW_ALLOWED_HOSTS")
    hosts = DEFAULT_ALLOWED_HOSTS
    if raw_hosts is not None:
        hosts = frozenset(
            host.strip().lower() for host in raw_hosts.split(",") if host.strip()
        )
        if not hosts:
            raise ValueError("WORKFLOW_ALLOWED_HOSTS must list at least one host")
    if mode == "mock":
        return ToolRuntime(allowed_hosts=hosts)
    if mode == "real":
        return ToolRuntime.real(allowed_hosts=hosts)
    raise ValueError("WORKFLOW_TOOLS_MODE must be 'mock' or 'real'")


def invoke_tool(tool_name: str, arguments: Mapping[str, str]) -> str:
    """Invoke an already validated tool in mock mode (no real side effects)."""
    return MOCK_RUNTIME.invoke(tool_name, arguments)
