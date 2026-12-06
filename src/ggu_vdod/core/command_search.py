"""Pure-Python command palette items and fuzzy/substring ranking (zero PySide6 imports)."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Sequence

_WORD_SPLIT_RE = re.compile(r"[\s_\-/:.]+")
_BOUNDARY_CHARS = frozenset(" _-/:.")


@dataclass(frozen=True)
class CommandItem:
    """Metadata describing a command exposed in the command palette."""

    command_id: str
    title: str
    category: str
    keywords: tuple[str, ...] = ()
    shortcut: str = ""
    payload: str = ""


def _fuzzy_subsequence_score(needle: str, haystack: str) -> float | None:
    """Return a positive compactness/boundary score if *needle* is a subsequence of *haystack*."""
    if not needle or not haystack or len(needle) > len(haystack):
        return None

    first_char = needle[0]
    best: float | None = None
    n_len = len(needle)
    h_len = len(haystack)

    for start in range(h_len):
        if haystack[start] != first_char:
            continue
        if h_len - start < n_len:
            break

        positions = [start]
        pos = start + 1
        matched = True
        for ch in needle[1:]:
            found = haystack.find(ch, pos)
            if found == -1:
                matched = False
                break
            positions.append(found)
            pos = found + 1
        if not matched:
            continue

        span = positions[-1] - positions[0] + 1
        consecutive = sum(
            1 for i in range(1, len(positions)) if positions[i] == positions[i - 1] + 1
        )
        boundaries = sum(
            1 for p in positions if p == 0 or haystack[p - 1] in _BOUNDARY_CHARS
        )
        # Prefer tight spans, consecutive runs, word boundaries, and earlier starts.
        candidate = (
            50.0
            + consecutive * 8.0
            + boundaries * 6.0
            - (span - n_len) * 1.5
            - positions[0] * 0.1
        )
        if best is None or candidate > best:
            best = candidate

    return best


def _score_field_exact_and_substring(
    query_cf: str,
    text_cf: str,
    *,
    exact_score: float,
    prefix_score: float,
    word_prefix_score: float,
    substring_score: float,
) -> float | None:
    if not text_cf:
        return None
    if text_cf == query_cf:
        return exact_score
    if text_cf.startswith(query_cf):
        return prefix_score - len(text_cf) * 0.01

    words = [w for w in _WORD_SPLIT_RE.split(text_cf) if w]
    for word_idx, word in enumerate(words):
        if word.startswith(query_cf):
            return word_prefix_score - word_idx * 0.5 - len(text_cf) * 0.01

    idx = text_cf.find(query_cf)
    if idx != -1:
        return substring_score - idx * 0.25 - len(text_cf) * 0.01
    return None


def _score_command(query_cf: str, compact_query: str, tokens: list[str], item: CommandItem) -> float | None:
    title_cf = (item.title or "").strip().casefold()
    category_cf = (item.category or "").strip().casefold()
    keywords_cf = [k.strip().casefold() for k in item.keywords if isinstance(k, str) and k.strip()]

    best: float | None = None

    def _consider(value: float | None) -> None:
        nonlocal best
        if value is not None and (best is None or value > best):
            best = value

    _consider(
        _score_field_exact_and_substring(
            query_cf,
            title_cf,
            exact_score=1000.0,
            prefix_score=900.0,
            word_prefix_score=800.0,
            substring_score=700.0,
        )
    )

    for kw in keywords_cf:
        _consider(
            _score_field_exact_and_substring(
                query_cf,
                kw,
                exact_score=650.0,
                prefix_score=600.0,
                word_prefix_score=560.0,
                substring_score=500.0,
            )
        )

    _consider(
        _score_field_exact_and_substring(
            query_cf,
            category_cf,
            exact_score=480.0,
            prefix_score=460.0,
            word_prefix_score=445.0,
            substring_score=430.0,
        )
    )

    # Multi-token query matching across combined title/category/keywords
    if len(tokens) > 1:
        combined_fields = [title_cf, category_cf, *keywords_cf]
        if all(any(tok in field for field in combined_fields) for tok in tokens):
            title_hits = sum(1 for tok in tokens if tok in title_cf)
            _consider(320.0 + title_hits * 20.0)

    # Ordered fuzzy subsequence match (compact query ignores spaces so "op set" or "opset" both match)
    if compact_query:
        title_fuzzy = _fuzzy_subsequence_score(compact_query, title_cf)
        if title_fuzzy is not None:
            _consider(200.0 + title_fuzzy)

        for kw in keywords_cf:
            kw_fuzzy = _fuzzy_subsequence_score(compact_query, kw)
            if kw_fuzzy is not None:
                _consider(140.0 + kw_fuzzy)

        cat_fuzzy = _fuzzy_subsequence_score(compact_query, category_cf)
        if cat_fuzzy is not None:
            _consider(100.0 + cat_fuzzy)

    return best


def search_commands(
    query: str,
    commands: Sequence[CommandItem],
    *,
    limit: int = 50,
) -> list[CommandItem]:
    """Rank and return matching commands for *query* up to *limit* items."""
    if limit <= 0 or not commands:
        return []

    q_cf = str(query or "").strip().casefold()
    if not q_cf:
        return list(commands)[:limit]

    tokens = [tok for tok in q_cf.split() if tok]
    compact_query = "".join(tokens)

    scored: list[tuple[float, int, CommandItem]] = []
    for idx, item in enumerate(commands):
        score = _score_command(q_cf, compact_query, tokens, item)
        if score is not None:
            scored.append((score, -idx, item))

    scored.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    return [entry[2] for entry in scored[:limit]]
