"""Notes search (S5): plain-text/Markdown files in the user's notes folders, BM25 ranked."""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

_WORD = re.compile(r"[a-z0-9]+")
_STOP = set(
    "a an the is are was were be to of in on at for and or my me i you it this that what "
    "which who whom when where how do does did from with about tell say said notes note "
    "please jarvis hey can could would will".split()
)
EXTS = {".md", ".txt", ".markdown", ".org"}
MAX_FILE_BYTES = 512_000


def notes_dirs() -> list[Path]:
    raw = os.getenv("JARVIS_NOTES_DIRS", "")
    dirs = [Path(p).expanduser() for p in raw.split(os.pathsep) if p.strip()]
    return [d for d in dirs if d.is_dir()]


def write_dir() -> Path:
    dirs = notes_dirs()
    target = dirs[0] if dirs else Path.home() / "Documents/Notes"
    target.mkdir(parents=True, exist_ok=True)
    return target


def _tokens(text: str) -> list[str]:
    return [w for w in _WORD.findall(text.lower()) if w not in _STOP and len(w) > 1]


@dataclass
class Chunk:
    path: Path
    heading: str
    text: str

    @property
    def source_id(self) -> str:
        return f"note:{self.path.name}"


def _chunks() -> list[Chunk]:
    out: list[Chunk] = []
    for root in notes_dirs():
        for path in sorted(root.rglob("*")):
            if path.suffix.lower() not in EXTS or not path.is_file():
                continue
            if path.stat().st_size > MAX_FILE_BYTES:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            heading = path.stem
            buf: list[str] = []
            for line in text.splitlines():
                if line.startswith("#"):
                    if "".join(buf).strip():
                        out.append(Chunk(path, heading, "\n".join(buf).strip()))
                    heading, buf = line.lstrip("# ").strip() or path.stem, []
                else:
                    buf.append(line)
                    if sum(len(b) for b in buf) > 1200:
                        out.append(Chunk(path, heading, "\n".join(buf).strip()))
                        buf = []
            if "".join(buf).strip():
                out.append(Chunk(path, heading, "\n".join(buf).strip()))
    return out


def search(query: str, k: int = 4) -> list[tuple[float, Chunk]]:
    chunks = _chunks()
    q = _tokens(query)
    if not chunks or not q:
        return []
    docs = [_tokens(f"{c.path.stem} {c.heading} {c.text}") for c in chunks]
    avg = sum(len(d) for d in docs) / len(docs) or 1
    df: dict[str, int] = {}
    for d in docs:
        for w in set(d):
            df[w] = df.get(w, 0) + 1
    n = len(docs)
    scored = []
    for chunk, d in zip(chunks, docs):
        score = 0.0
        for w in q:
            tf = d.count(w)
            if not tf:
                continue
            idf = math.log(1 + (n - df[w] + 0.5) / (df[w] + 0.5))
            score += idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * len(d) / avg))
        if score > 0:
            scored.append((score, chunk))
    scored.sort(key=lambda s: -s[0])
    return scored[:k]


def add_note(text: str) -> Path:
    path = write_dir() / "jarvis-notes.md"
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    with path.open("a", encoding="utf-8") as fh:
        fh.write(f"\n## {stamp}\n{text.strip()}\n")
    return path
