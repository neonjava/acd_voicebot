"""Opt-in local notes search (RAG stretch goal S5).

Reads only folders explicitly listed in ``REASONING_NOTES_DIRS`` (or passed
explicitly to ``search_notes``). Disabled by default. Only ``.md`` and ``.txt``
files are read, symlinks leaving the opted-in folder are skipped, file and result
counts are bounded, sensitive text is redacted, and every match carries a
``kind="note"`` ``SourceReference`` with a ``path#line`` locator.
"""

import os
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

from app.contracts.reasoning import ContextItem, SourceReference
from app.reasoning.context_builder import _keywords
from app.reasoning.metrics import LatencyTracker
from app.reasoning.redaction import redact_sensitive_text

ALLOWED_SUFFIXES: frozenset[str] = frozenset({".md", ".txt"})
DEFAULT_MAX_FILES = 100
DEFAULT_MAX_FILE_BYTES = 64_000
DEFAULT_MAX_RESULTS = 5
DEFAULT_MAX_SNIPPET_CHARS = 400


def _require_utc(value: datetime, name: str) -> None:
    if value.tzinfo is None or value.utcoffset() != timezone.utc.utcoffset(value):
        raise ValueError(f"{name} must be timezone-aware UTC")


def configured_notes_dirs() -> list[Path]:
    """Return opted-in note folders from ``REASONING_NOTES_DIRS`` (off by default)."""
    raw = os.getenv("REASONING_NOTES_DIRS", "").strip()
    if not raw:
        return []
    return [Path(part.strip()) for part in raw.split(os.pathsep) if part.strip()]


def _iter_safe_note_files(
    roots: Sequence[Path], *, max_files: int, max_file_bytes: int
) -> list[tuple[Path, str]]:
    """Collect ``(resolved_file, relative_posix_path)`` without following symlinks."""
    collected: list[tuple[Path, str]] = []
    for root in roots:
        if not isinstance(root, Path):
            root = Path(root)
        if root.is_symlink() or not root.exists() or not root.is_dir():
            continue
        resolved_root = root.resolve(strict=True)
        for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
            current_dir = Path(dirpath)
            dirnames[:] = sorted(
                d for d in dirnames if not (current_dir / d).is_symlink()
            )
            for filename in sorted(filenames):
                if len(collected) >= max_files:
                    return collected
                candidate = current_dir / filename
                if candidate.suffix.lower() not in ALLOWED_SUFFIXES:
                    continue
                if candidate.is_symlink():
                    continue
                try:
                    resolved_file = candidate.resolve(strict=True)
                except OSError:
                    continue
                if not resolved_file.is_relative_to(resolved_root):
                    continue
                try:
                    if resolved_file.stat().st_size > max_file_bytes:
                        continue
                except OSError:
                    continue
                rel = resolved_file.relative_to(resolved_root).as_posix()
                collected.append((resolved_file, rel))
    return collected


def search_notes(
    question: str,
    *,
    now: datetime,
    notes_dirs: Sequence[Path | str] | None = None,
    max_results: int = DEFAULT_MAX_RESULTS,
    max_files: int = DEFAULT_MAX_FILES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_snippet_chars: int = DEFAULT_MAX_SNIPPET_CHARS,
    metrics: LatencyTracker | None = None,
) -> list[ContextItem]:
    """Search opted-in local ``.md``/``.txt`` notes and return redacted items.

    Returns ``[]`` when no folders are configured. Every returned item has
    ``source.kind == "note"`` and ``source.locator == "<rel_path>#<line>"``.
    """
    _require_utc(now, "now")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("question must be nonblank")
    for val, name in (
        (max_results, "max_results"),
        (max_files, "max_files"),
        (max_file_bytes, "max_file_bytes"),
        (max_snippet_chars, "max_snippet_chars"),
    ):
        if type(val) is not int or val <= 0:
            raise ValueError(f"{name} must be a positive integer")

    roots = (
        configured_notes_dirs() if notes_dirs is None else [Path(p) for p in notes_dirs]
    )
    if not roots:
        return []

    def _run_search() -> list[ContextItem]:
        q_words = _keywords(question)
        if not q_words:
            return []

        files = _iter_safe_note_files(
            roots, max_files=max_files, max_file_bytes=max_file_bytes
        )
        scored: list[tuple[int, str, str, str]] = []
        seen_ids: set[str] = set()

        for file_path, rel_path in files:
            try:
                raw_text = file_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
                line = raw_line.strip()
                if not line:
                    continue
                overlap = len(q_words & _keywords(line))
                if overlap == 0:
                    continue
                safe_line = redact_sensitive_text(line)[:max_snippet_chars].strip()
                if not safe_line:
                    continue
                locator = f"{rel_path}#{line_no}"
                source_id = locator
                if source_id in seen_ids:
                    suffix = 2
                    while f"{locator}:{suffix}" in seen_ids:
                        suffix += 1
                    source_id = f"{locator}:{suffix}"
                seen_ids.add(source_id)
                scored.append((overlap, locator, source_id, safe_line))

        scored.sort(key=lambda row: (-row[0], row[1], row[2]))
        items: list[ContextItem] = []
        for _overlap, locator, source_id, safe_line in scored[:max_results]:
            items.append(
                ContextItem(
                    item_id=source_id,
                    text=safe_line,
                    source=SourceReference(
                        source_id=source_id,
                        locator=locator,
                        kind="note",
                    ),
                )
            )
        return items

    if metrics is not None:
        with metrics.measure("retrieval"):
            return _run_search()
    return _run_search()
