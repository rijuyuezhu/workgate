"""Scoped lexical/CJK/IDF retrieval of saved memories (#455 / #476)."""

import math
import re
import time
import unicodedata
from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from .memory import MemoryRepository
from .memory_protection import project_stored_memories

_CJK = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]+")
_WORD = re.compile(r"[^\W_]+")
_IDENTIFIER = re.compile(
    r"(?<![a-z0-9_./\\-])(?:[a-z]:\\[^\s，。；！？、,;]+"
    r"|(?:/?[a-z0-9_.-]+/)+[a-z0-9_.-]+"
    r"|[a-z0-9]+(?:[_.-][a-z0-9]+)+|[a-z]*\d+[a-z0-9]*)"
    r"(?![a-z0-9_/\\-]|\.[a-z0-9])"
)
_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "could",
        "do",
        "for",
        "from",
        "how",
        "i",
        "in",
        "is",
        "it",
        "me",
        "my",
        "of",
        "on",
        "or",
        "please",
        "should",
        "that",
        "the",
        "this",
        "to",
        "use",
        "was",
        "we",
        "what",
        "when",
        "where",
        "which",
        "who",
        "will",
        "with",
        "would",
        "you",
        "your",
        "我们",
        "你们",
        "这个",
        "那个",
        "可以",
        "能否",
        "如何",
        "什么",
        "怎么",
        "一下",
        "进行",
    }
)


def normalize(text: str) -> str:
    """Normalize text with ASCII fast path or Unicode NFKC + casefold."""
    return (
        text.lower()
        if text.isascii()
        else unicodedata.normalize("NFKC", text).casefold()
    )


def terms(query: str) -> list[str]:
    """Tokenize query into Latin words and CJK bigrams/trigrams without stop words."""
    folded = normalize(query)
    words: list[str] = []
    position = 0
    for match in _CJK.finditer(folded):
        words.extend(_WORD.findall(folded[position : match.start()]))
        run = match.group()
        if len(run) == 1:
            words.append(run)
        else:
            words.extend(
                run[i : i + width]
                for i in range(len(run))
                for width in (2, 3)
                if i + width <= len(run)
            )
        position = match.end()
    words.extend(_WORD.findall(folded[position:]))
    return list(dict.fromkeys(w for w in words if w and w not in _STOP_WORDS))[
        :48
    ]


def _identifier_pattern(value: str) -> re.Pattern[str]:
    return re.compile(
        r"(?<![a-z0-9_./\\-])"
        + re.escape(value)
        + r"(?![a-z0-9_/\\-]|\.[a-z0-9])"
    )


def _word_hit(haystack: str, token: str) -> bool:
    """Check whole-word occurrence while separating adjacent CJK runs."""
    start = haystack.find(token)
    while start >= 0:
        end = start + len(token)
        left_ok = (
            start == 0
            or not haystack[start - 1].isalnum()
            or bool(_CJK.fullmatch(haystack[start - 1]))
        )
        right_ok = (
            end == len(haystack)
            or not haystack[end].isalnum()
            or bool(_CJK.fullmatch(haystack[end]))
        )
        if left_ok and right_ok:
            return True
        start = haystack.find(token, start + 1)
    return False


class _Query:
    def __init__(self, query: str) -> None:
        self.text = normalize(query).strip()
        self.tokens = terms(self.text)
        self.token_kinds = [
            (token, bool(_CJK.fullmatch(token))) for token in self.tokens
        ]
        self.identifiers = list(dict.fromkeys(_IDENTIFIER.findall(self.text)))[
            :16
        ]
        self.identifier_patterns = [
            _identifier_pattern(value) for value in self.identifiers
        ]
        if self.text in self.identifiers:
            self.phrase = _identifier_pattern(self.text)
        else:
            left = r"(?<![a-z0-9])" if re.match(r"[a-z0-9]", self.text) else ""
            right = (
                r"(?![a-z0-9])" if re.search(r"[a-z0-9]$", self.text) else ""
            )
            self.phrase = re.compile(left + re.escape(self.text) + right)

    def match(
        self, text: str, key: str = "", *, normalized: bool = False
    ) -> tuple[list[str], float]:
        if not self.text:
            return [], 1.0
        norm_key = normalize(key)
        haystack = norm_key + " " + (text if normalized else normalize(text))
        if self.text == norm_key:
            return [], 10.0
        hits = [
            token
            for token, is_cjk in self.token_kinds
            if (token in haystack if is_cjk else _word_hit(haystack, token))
        ]
        bonus = (
            3.0
            if self.text in haystack and self.phrase.search(haystack)
            else 0.0
        )
        if self.identifier_patterns:
            matched_ids = sum(
                value in haystack and bool(pattern.search(haystack))
                for value, pattern in zip(
                    self.identifiers, self.identifier_patterns, strict=True
                )
            )
            bonus += 2.0 * matched_ids / len(self.identifier_patterns)
        return hits, bonus


def _recency(stamp: float, now: float) -> float:
    return 0.1 / (1.0 + max(0.0, now - stamp) / (30 * 86_400))


def _entry_timestamp(entry: dict[str, Any]) -> float:
    raw = entry.get("updated_at")
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str) and raw:
        try:
            return datetime.fromisoformat(raw).timestamp()
        except ValueError:
            return 0.0
    return 0.0


def snippet_for_query(text: str, query: str, *, size: int = 1400) -> str:
    """Return an excerpt centered around the strongest lexical match."""
    if len(text) <= size:
        return text
    parsed = _Query(query)
    folded = normalize(text)
    match = parsed.phrase.search(folded)
    if match is None:
        match = next(
            (
                m
                for pattern in parsed.identifier_patterns
                if (m := pattern.search(folded))
            ),
            None,
        )
    if match is not None:
        position = match.start()
    else:
        position = next(
            (
                index
                for token in sorted(parsed.tokens, key=len, reverse=True)
                if (index := folded.find(token)) >= 0
            ),
            0,
        )
    if len(folded) != len(text):
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi) // 2
            if len(normalize(text[:mid])) < position:
                lo = mid + 1
            else:
                hi = mid
        position = lo
    start = max(0, min(position - size // 4, len(text) - size))
    end = start + size
    return (
        ("…" if start else "")
        + text[start:end]
        + ("…" if end < len(text) else "")
    )


def rank_memories(
    query: str,
    memories: Sequence[dict[str, Any]],
    *,
    limit: int = 20,
    include_unmatched: bool = False,
) -> list[dict[str, Any]]:
    """Rank visible memories using IDF-weighted lexical coverage and exact bonuses."""
    parsed = _Query(query)
    matches: list[tuple[list[str], float, float, dict[str, Any]]] = []
    df: Counter[str] = Counter()
    for entry in memories:
        text = str(entry.get("value", entry.get("text", "")))
        key = str(entry.get("key", ""))
        hits, bonus = parsed.match(text, key)
        stamp = _entry_timestamp(entry)
        matches.append((hits, bonus, stamp, entry))
        df.update(hits)

    total = len(memories)
    weights = {
        token: math.log1p((total - count + 0.5) / (count + 0.5))
        for token, count in df.items()
    }
    denominator = sum(weights.values()) or 1.0
    now = time.time()
    ranked: list[tuple[float, float, dict[str, Any]]] = []
    for hits, bonus, stamp, entry in matches:
        score = bonus + sum(weights[token] for token in hits) / denominator
        if not score and not include_unmatched:
            continue
        ranked.append((score, stamp, entry))
    ranked.sort(
        key=lambda row: (
            row[0] + _recency(row[1], now),
            row[1],
            str(row[2].get("key", "")),
        ),
        reverse=True,
    )
    return [entry for _, _, entry in ranked[: max(0, limit)]]


def search_memories(
    repo: MemoryRepository,
    owner: str,
    query: str,
    *,
    agent_id: str | None = None,
    filters: dict[str, Any] | None = None,
    limit: int = 20,
    include_unmatched: bool = False,
) -> list[dict[str, Any]]:
    """Retrieve and rank owner- and agent-scoped memories after content filtering."""
    visible = [
        entry
        for entry in project_stored_memories(
            repo.list(owner, agent_id), filters
        )
        if not entry.get("contentFilterBlocked")
    ]
    return rank_memories(
        query, visible, limit=limit, include_unmatched=include_unmatched
    )
