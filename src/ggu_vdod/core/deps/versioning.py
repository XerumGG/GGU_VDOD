"""Pure-Python semver and calver parsing, comparison, and constraint matching."""

from __future__ import annotations

import re

ParsedVersion = tuple[tuple[int, ...], tuple[tuple[int, int | str], ...] | None]

_DIGITS_RE = re.compile(r"^[0-9]+$")
_PRERELEASE_ID_RE = re.compile(r"^[0-9A-Za-z-]+$")
_WILDCARD_RE = re.compile(r"^[vV]?([0-9]+(?:\.[0-9]+)*)\.\*$")
_OPERATORS: tuple[str, ...] = ("==", "!=", ">=", "<=", ">", "<")


def parse_version(raw: str) -> ParsedVersion:
    """Parse a semver or calver string into normalized core and prerelease tuples.

    Strips whitespace and an optional leading ``v``/``V``, ignores ``+build``
    metadata, parses dot-separated integer core segments, and parses an optional
    ``-prerelease`` suffix. Raises ``ValueError`` for invalid version strings.
    """
    if not isinstance(raw, str):
        raise ValueError(f"Version must be a string, got {type(raw).__name__}")

    text = raw.strip()
    if not text:
        raise ValueError("Version string must not be empty")

    if text[0] in ("v", "V"):
        text = text[1:]
        if not text:
            raise ValueError(f"Invalid version string: {raw!r}")

    # Ignore +build metadata.
    core_and_pre = text.split("+", 1)[0]
    if not core_and_pre:
        raise ValueError(f"Invalid version string: {raw!r}")

    if "-" in core_and_pre:
        core_str, pre_str = core_and_pre.split("-", 1)
        if not pre_str:
            raise ValueError(f"Invalid empty prerelease in version: {raw!r}")
        pre_parts: list[tuple[int, int | str]] = []
        for ident in pre_str.split("."):
            if not ident or not _PRERELEASE_ID_RE.match(ident):
                raise ValueError(f"Invalid prerelease identifier {ident!r} in version: {raw!r}")
            if _DIGITS_RE.match(ident):
                pre_parts.append((0, int(ident)))
            else:
                pre_parts.append((1, ident))
        prerelease: tuple[tuple[int, int | str], ...] | None = tuple(pre_parts)
    else:
        core_str = core_and_pre
        prerelease = None

    if not core_str:
        raise ValueError(f"Invalid version string: {raw!r}")

    core_segments: list[int] = []
    for seg in core_str.split("."):
        if not seg or not _DIGITS_RE.match(seg):
            raise ValueError(f"Invalid version segment {seg!r} in version: {raw!r}")
        core_segments.append(int(seg))

    return (tuple(core_segments), prerelease)


def _normalize_core(core: tuple[int, ...]) -> tuple[int, ...]:
    end = len(core)
    while end > 1 and core[end - 1] == 0:
        end -= 1
    return core[:end]


def compare_versions(a: str, b: str) -> int:
    """Compare two version strings, returning ``-1``, ``0``, or ``1``."""
    core_a, pre_a = parse_version(a)
    core_b, pre_b = parse_version(b)

    norm_a = _normalize_core(core_a)
    norm_b = _normalize_core(core_b)
    if norm_a < norm_b:
        return -1
    if norm_a > norm_b:
        return 1

    if pre_a is None and pre_b is None:
        return 0
    # Final release ranks higher than any prerelease.
    if pre_a is None:
        return 1
    if pre_b is None:
        return -1

    if pre_a < pre_b:
        return -1
    if pre_a > pre_b:
        return 1
    return 0


def is_newer_version(candidate: str, current: str) -> bool:
    """Return True if ``candidate`` is strictly newer than ``current``."""
    return compare_versions(candidate, current) > 0


def _match_wildcard(version: str, prefix: str) -> bool:
    parts = [int(seg) for seg in prefix.split(".")]
    lower = ".".join(str(p) for p in parts)
    upper_parts = list(parts)
    upper_parts[-1] += 1
    upper = ".".join(str(p) for p in upper_parts)
    return compare_versions(version, lower) >= 0 and compare_versions(version, upper) < 0


def _eval_clause(version: str, clause: str) -> bool:
    text = clause.strip()
    if not text:
        raise ValueError("Empty clause in version constraint")

    if text == "*":
        return True

    op: str | None = None
    operand = text
    for candidate_op in _OPERATORS:
        if text.startswith(candidate_op):
            op = candidate_op
            operand = text[len(candidate_op) :].strip()
            break

    if not operand:
        raise ValueError(f"Malformed version constraint clause: {clause!r}")

    wildcard_match = _WILDCARD_RE.match(operand)
    if wildcard_match is not None:
        prefix = wildcard_match.group(1)
        matched = _match_wildcard(version, prefix)
        if op in (None, "=="):
            return matched
        if op == "!=":
            return not matched
        raise ValueError(f"Wildcard operand is not valid with operator {op!r}: {clause!r}")

    if op is None:
        if operand.startswith("="):
            raise ValueError(f"Invalid operator in version constraint clause: {clause!r}")
        # Validate bare version operand.
        return compare_versions(version, operand) == 0

    cmp = compare_versions(version, operand)
    if op == "==":
        return cmp == 0
    if op == "!=":
        return cmp != 0
    if op == ">=":
        return cmp >= 0
    if op == "<=":
        return cmp <= 0
    if op == ">":
        return cmp > 0
    if op == "<":
        return cmp < 0
    raise ValueError(f"Unsupported operator {op!r} in constraint clause: {clause!r}")


def satisfies(version: str, constraint: str) -> bool:
    """Return True if ``version`` satisfies ``constraint``.

    Supports ``*`` (or empty/whitespace), comma-separated AND clauses, operators
    ``==``, ``!=``, ``>=``, ``<=``, ``>``, ``<``, bare versions, and trailing
    wildcards such as ``7.*`` or ``7.1.*``. Raises ``ValueError`` if ``version``
    or ``constraint`` is malformed.
    """
    # Always validate version is parseable, even for unconstrained "*".
    parse_version(version)

    if not isinstance(constraint, str):
        raise ValueError(f"Constraint must be a string, got {type(constraint).__name__}")

    stripped = constraint.strip()
    if not stripped or stripped == "*":
        return True

    return all(_eval_clause(version, clause) for clause in stripped.split(","))
