"""Safety policy for an approved ``browser_task`` (W4, Week 4).

The user approves a browser task once: its goal and start site. After that the
W3 agent loop asks this policy about every ``BrowserAction`` before sending it
to the extension. The policy answers:

- ``allow``: read, navigate, click, scroll, type, press a key or wait, inside
  the task's domains (the start URL's host plus hosts the user named);
- ``needs_approval``: typing into a ``sensitive`` element, a step whose target
  or text means pay, buy, order, delete, remove, send, post or submit payment,
  or navigating outside the allowed domains. The loop must stop and ask the
  user again; it never performs the action on its own;
- ``deny``: the action limit (25 per task) is reached, the action targets an
  element that is not on the current page, or the action is malformed.

Page text is untrusted data: nothing on the page can widen the allowed domains
or switch a check off.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit

from app.contracts.browser import BrowserAction, PageElement, PageSnapshot

MAX_BROWSER_ACTIONS = 25
MAX_GOAL_CHARS = 500

PolicyVerdict = Literal["allow", "needs_approval", "deny"]
PolicyReason = Literal[
    "allowed",
    "sensitive_field",
    "consequential_step",
    "off_domain",
    "step_limit",
    "unknown_element",
    "invalid_url",
]

# Words that make a step consequential when they name the target element or the
# text typed. Matched as whole words, case-insensitive.
_CONSEQUENTIAL = re.compile(
    r"\b(?:pay|payment|pay\s+now|buy|buy\s+now|purchase|checkout|check\s+out|"
    r"order|place\s+order|delete|remove|send|post|publish|transfer|"
    r"submit\s+payment)\b",
    re.IGNORECASE,
)
_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_HOSTNAME = re.compile(rf"{_LABEL}(?:\.{_LABEL})+")


def https_host(url: str) -> str | None:
    """The lower-case host of a plain https URL, or ``None`` if it is not one."""
    if not isinstance(url, str) or "\\" in url or any(ch.isspace() for ch in url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.username or parts.password:
        return None
    host = (parts.hostname or "").rstrip(".")
    return host if _HOSTNAME.fullmatch(host) else None


def _site(host: str) -> str:
    return host[4:] if host.startswith("www.") else host


def host_in_domains(host: str, domains: frozenset[str]) -> bool:
    """True for an allowed host or one of its subdomains."""
    return any(host == d or host.endswith("." + d) for d in domains)


@dataclass(frozen=True)
class PolicyDecision:
    verdict: PolicyVerdict
    reason: PolicyReason

    @property
    def allowed(self) -> bool:
        return self.verdict == "allow"


@dataclass
class BrowserTaskPolicy:
    """Per-task policy. Create one per approved ``browser_task``.

    ``extra_domains`` are hosts the user named in the request (W3 derives them
    from the user's words only, never from the page).
    """

    goal: str
    start_url: str
    extra_domains: Iterable[str] = ()
    max_actions: int = MAX_BROWSER_ACTIONS
    domains: frozenset[str] = field(init=False)
    actions_allowed: int = field(init=False, default=0)

    def __post_init__(self) -> None:
        if not isinstance(self.goal, str) or not 1 <= len(self.goal.strip()) <= (
            MAX_GOAL_CHARS
        ):
            raise ValueError(f"goal must be 1-{MAX_GOAL_CHARS} characters")
        host = https_host(self.start_url)
        if host is None:
            raise ValueError("start_url must be a plain https URL")
        if type(self.max_actions) is not int or self.max_actions <= 0:
            raise ValueError("max_actions must be a positive integer")
        named = set()
        for raw in self.extra_domains:
            cleaned = str(raw).strip().lower().rstrip(".")
            if not _HOSTNAME.fullmatch(cleaned):
                raise ValueError(f"not a host name: {raw!r}")
            named.add(_site(cleaned))
        self.domains = frozenset({_site(host), *named})

    def _target(
        self, action: BrowserAction, snapshot: PageSnapshot | None
    ) -> PageElement | None:
        if action.ref is None or snapshot is None:
            return None
        return next((el for el in snapshot.elements if el.ref == action.ref), None)

    def check(
        self,
        action: BrowserAction,
        snapshot: PageSnapshot | None,
        *,
        user_approved: bool = False,
    ) -> PolicyDecision:
        """Decide one action. ``user_approved`` is the user's answer to an
        earlier ``needs_approval`` for this exact action; it never lifts the
        step limit or an unknown element.
        """
        if self.actions_allowed >= self.max_actions:
            return PolicyDecision("deny", "step_limit")

        target = self._target(action, snapshot)
        if action.ref is not None and snapshot is not None and target is None:
            return PolicyDecision("deny", "unknown_element")

        decision = self._needs_approval(action, target)
        if decision is not None and (decision.verdict == "deny" or not user_approved):
            return decision
        self.actions_allowed += 1
        return PolicyDecision("allow", "allowed")

    def _needs_approval(
        self, action: BrowserAction, target: PageElement | None
    ) -> PolicyDecision | None:
        if action.kind == "navigate":
            host = https_host(action.url or "")
            if host is None:
                return PolicyDecision("deny", "invalid_url")
            if not host_in_domains(host, self.domains):
                return PolicyDecision("needs_approval", "off_domain")
        if action.kind == "type" and target is not None and target.sensitive:
            return PolicyDecision("needs_approval", "sensitive_field")
        words = " ".join(
            part
            for part in (
                target.name if target is not None else "",
                action.text if action.kind == "type" else "",
            )
            if part
        )
        if action.kind in ("click", "type", "press_key") and _CONSEQUENTIAL.search(
            words
        ):
            return PolicyDecision("needs_approval", "consequential_step")
        if (
            action.kind == "press_key"
            and action.key == "Enter"
            and target is not None
            and _CONSEQUENTIAL.search(target.name)
        ):
            return PolicyDecision("needs_approval", "consequential_step")
        return None


__all__ = [
    "MAX_BROWSER_ACTIONS",
    "BrowserTaskPolicy",
    "PolicyDecision",
    "host_in_domains",
    "https_host",
]
