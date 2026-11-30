"""Privacy redaction for screen text, notes, transcripts, browser snapshots and logs.

Sensitive values (email addresses, tokens/API keys, payment card numbers, and
phone numbers) are masked before text enters any LLM prompt or log record.
"""

import logging
import re
from collections.abc import Sequence

from app.contracts.reasoning import ContextItem

# Email addresses
_EMAIL_RE = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
)

# Bearer tokens, JWTs, well-known API key prefixes, and key/value credentials.
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{4,}\b")
_KNOWN_KEY_RE = re.compile(
    r"\b(?:"
    r"sk_(?:live|test)_[A-Za-z0-9]{8,}"
    r"|pk_(?:live|test)_[A-Za-z0-9]{8,}"
    r"|sk-[A-Za-z0-9_-]{12,}"
    r"|gh[pousr]_[A-Za-z0-9_]{12,}"
    r"|AIza[0-9A-Za-z_-]{16,}"
    r"|xox[baprs]-[0-9A-Za-z-]{10,}"
    r"|AKIA[0-9A-Z]{16}"
    r")\b"
)
_KV_SECRET_RE = re.compile(
    r"\b(?P<key>token|api[_-]?key|access[_-]?token|refresh[_-]?token"
    r"|auth[_-]?token|secret|client[_-]?secret|password|passwd|private[_-]?key)"
    r"(?P<sep>\s*[:=]\s*['\"]?)(?P<val>[^\s'\",;]{4,})(?P<quote>['\"]?)",
    re.IGNORECASE,
)

# Candidate card numbers: 13-19 digits with optional spaces or hyphens.
_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_GROUPED_CARD_RE = re.compile(r"^(?:\d{4}[ -]){3}\d{3,4}$")

# Phone numbers: formatted numbers or international +country numbers with >=10 digits.
_PHONE_RE = re.compile(
    r"(?<!\w)(?:"
    r"\+\d{1,3}[-.\s]\(\d{2,4}\)[-.\s]?\d{3,4}[-.\s]?\d{4}"
    r"|\+\d{1,3}[-.\s]?(?:\d[-.\s]?){8,13}\d"
    r"|\(\d{3}\)[-.\s]?\d{3}[-.\s]?\d{4}"
    r"|\b\d{3}[-.\s]\d{3}[-.\s]\d{4}\b"
    r")(?!\w)"
)


def _passes_luhn(digits: str) -> bool:
    total = 0
    reverse = digits[::-1]
    for idx, ch in enumerate(reverse):
        num = int(ch)
        if idx % 2 == 1:
            num *= 2
            if num > 9:
                num -= 9
        total += num
    return total % 10 == 0


def _replace_card(match: re.Match[str]) -> str:
    raw = match.group(0)
    digits = re.sub(r"\D", "", raw)
    if not 13 <= len(digits) <= 19:
        return raw
    # Mask both Luhn-valid numbers and standard 4-group test card formats.
    if _passes_luhn(digits) or _GROUPED_CARD_RE.fullmatch(raw):
        return "[REDACTED_CARD]"
    return raw


def _replace_kv_secret(match: re.Match[str]) -> str:
    return (
        f"{match.group('key')}{match.group('sep')}"
        f"[REDACTED_TOKEN]{match.group('quote')}"
    )


def redact_sensitive_text(text: str) -> str:
    """Mask emails, tokens/keys, card numbers, and phone numbers in ``text``."""
    if not text:
        return text
    redacted = _EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    redacted = _BEARER_RE.sub("Bearer [REDACTED_TOKEN]", redacted)
    redacted = _JWT_RE.sub("[REDACTED_TOKEN]", redacted)
    redacted = _KNOWN_KEY_RE.sub("[REDACTED_TOKEN]", redacted)
    redacted = _KV_SECRET_RE.sub(_replace_kv_secret, redacted)
    redacted = _CARD_CANDIDATE_RE.sub(_replace_card, redacted)
    redacted = _PHONE_RE.sub("[REDACTED_PHONE]", redacted)
    return redacted


def redact_context_items(items: Sequence[ContextItem]) -> list[ContextItem]:
    """Return copies of ``items`` with sensitive text masked, keeping IDs intact."""
    result: list[ContextItem] = []
    for item in items:
        safe_text = redact_sensitive_text(item.text)
        if safe_text == item.text:
            result.append(item)
        else:
            result.append(item.model_copy(update={"text": safe_text}))
    return result


class ReasoningRedactingFilter(logging.Filter):
    """Logging filter that masks sensitive text before a log record is emitted."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:  # noqa: BLE001
            rendered = str(record.msg)
        record.msg = redact_sensitive_text(rendered)
        record.args = ()
        return True
