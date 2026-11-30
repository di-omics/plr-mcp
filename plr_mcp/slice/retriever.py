"""Deterministic retriever over the fictional Slack and Drive fixtures.

Scores each source by how many distinct words of the request it shares (after
lowercasing, dropping a short stopword list, and a trailing plural "s"), keeps
the sources that share at least MIN_SCORE words, and sorts them by score, then
by source ID. No embeddings, no network, no LLM: the same request always picks
the same sources.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Set, Tuple

FIXTURES = Path(__file__).with_name("fixtures")
MIN_SCORE = 2
_STOPWORDS = {
    "a", "an", "and", "any", "are", "at", "be", "before", "by", "can", "do", "for", "from",
    "go", "if", "in", "is", "it", "of", "on", "or", "s", "so", "the", "this", "to", "use",
    "we", "will", "with",
}  # fmt: skip


@dataclass(frozen=True)
class Source:
    """1 fixture excerpt with its source ID."""

    id: str
    kind: str  # slack | drive
    where: str  # channel or folder
    title: str
    date: str
    text: str


def terms(text: str) -> Set[str]:
    out = set()
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        if len(word) > 3 and word.endswith("s"):
            word = word[:-1]
        if word not in _STOPWORDS:
            out.add(word)
    return out


def load_sources(fixtures: Path = FIXTURES) -> List[Source]:
    slack = json.loads((fixtures / "slack.json").read_text())
    drive = json.loads((fixtures / "drive.json").read_text())
    sources = [
        Source(m["id"], "slack", m["channel"], f"{m['author']}, {m['date']}", m["date"], m["text"])
        for m in slack["messages"]
    ]
    sources += [
        Source(d["id"], "drive", d["folder"], d["title"], d["date"], d["text"])
        for d in drive["documents"]
    ]
    return sources


def retrieve(
    request: str, sources: List[Source], min_score: int = MIN_SCORE
) -> Tuple[List[Tuple[Source, int]], List[Tuple[Source, int]]]:
    """Return (picked, skipped), each a list of (source, score)."""
    wanted = terms(request)
    scored = [(s, len(wanted & terms(f"{s.title} {s.text}"))) for s in sources]
    scored.sort(key=lambda pair: (-pair[1], pair[0].id))
    picked = [(s, n) for s, n in scored if n >= min_score]
    skipped = [(s, n) for s, n in scored if n < min_score]
    return picked, skipped
