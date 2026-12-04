"""Your own recognizers for the result guard: value patterns and a column-name deny list.

    [policy.patterns.employee_id]        # in gulliver.toml; also under [connections.<name>.policy.patterns.*]
    regex = "EMP-[0-9]{6}"
    kind = "pii"                         # pii (default) or secret
    action = "mask"                      # optional: allow, warn, mask, hash, last4, deny; else the kind's action

    [policy]
    deny_columns = ["salary", "hr.people.national_id"]

A pattern tags a column whose cells match it as a whole (category `pii:employee_id` or `secret:<name>`), the
same way the built-in e-mail and IBAN shapes do. A `secret` pattern is also searched for inside longer text
cells, like the built-in API-key shapes.

A regular expression from a config file runs on every previewed cell, so a slow one is a denial of service.
Each pattern is refused at config load when it is too long, does not compile, matches the empty string, or
fails the timing probe: it is run against growing inputs built from its own characters, and one that takes
more than PROBE_LIMIT_S on any of them (catastrophic backtracking) is rejected. The probe is a test, not a
proof: it catches the usual nested repeats such as `(a+)+` and `(x|x)*`, not every possible slow pattern.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

MAX_PATTERNS = 50
MAX_REGEX_CHARS = 300
MAX_DENY_COLUMNS = 500
PROBE_LIMIT_S = 0.05        # one search on one probe input
PROBE_TOTAL_S = 1.0         # the whole probe of one pattern
PROBE_MAX_CHARS = 4096
KINDS = ("pii", "secret")
_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,39}")
_COLUMN_RE = re.compile(r"[A-Za-z0-9_$ .\-]{1,200}")


class PatternError(ValueError):
    """A custom pattern or deny list that is not accepted. The message says which one and why."""


@dataclass(frozen=True)
class Pattern:
    name: str
    regex: re.Pattern[str]
    kind: str = "pii"
    action: str | None = None

    @property
    def category(self) -> str:
        return f"{self.kind}:{self.name}"


def _probe_lengths() -> list[int]:
    lengths, n = [], 6
    while n < 40:           # small steps first: exponential backtracking doubles per character
        lengths.append(n)
        n += 2
    while n <= PROBE_MAX_CHARS:
        lengths.append(n)
        n = int(n * 1.5)
    return [*lengths, PROBE_MAX_CHARS]


def _atoms(regex: str) -> list[str]:
    """Short strings to repeat: characters of the pattern itself (they are what its repeats accept) and a few
    from each common class."""
    own = [ch for ch in dict.fromkeys(regex) if ch.isalnum() or ch in " _-.@:/"][:12]
    pairs = [a + b for a, b in zip(own, own[1:], strict=False)][:6]
    return list(dict.fromkeys([*own, *pairs, "a", "A", "0", " ", "a0", "a ", "a.", "aA0_- ."]))


def probe(rx: re.Pattern[str]) -> float | None:
    """Seconds of the slowest search when the pattern is too slow, else None."""
    started = time.perf_counter()
    for atom in _atoms(rx.pattern):
        for length in _probe_lengths():
            body = (atom * (length // len(atom) + 1))[:length]
            for text in (body + "\x00", body):      # a tail that cannot match forces every backtrack
                t0 = time.perf_counter()
                rx.search(text)
                rx.fullmatch(text)
                took = time.perf_counter() - t0
                if took > PROBE_LIMIT_S:
                    return took
                if time.perf_counter() - started > PROBE_TOTAL_S:
                    return time.perf_counter() - started
    return None


@lru_cache(maxsize=256)
def _compile(regex: str) -> re.Pattern[str]:
    """Compile and probe once per distinct pattern text (config is loaded on every tool call)."""
    if len(regex) > MAX_REGEX_CHARS:
        raise PatternError(f"regex is {len(regex)} characters; the limit is {MAX_REGEX_CHARS}")
    try:
        rx = re.compile(regex)
    except (re.error, RecursionError, OverflowError) as exc:
        raise PatternError(f"regex does not compile: {exc}") from exc
    if rx.fullmatch("") or rx.search("\x00"):
        raise PatternError("regex matches empty or unrelated text; it would tag every cell")
    slow = probe(rx)
    if slow is not None:
        raise PatternError(f"regex is too slow (a probe search took {slow * 1000:.0f} ms; the limit is "
                           f"{PROBE_LIMIT_S * 1000:.0f} ms). Bound its repeats, e.g. [0-9]{{1,20}} instead of "
                           "[0-9]+, and do not nest repeats like (a+)+")
    return rx


def parse_patterns(raw: Any, where: str, actions: tuple[str, ...]) -> tuple[Pattern, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise PatternError(f"{where}.patterns must be a table of [{where}.patterns.<name>] tables")
    if len(raw) > MAX_PATTERNS:
        raise PatternError(f"{where}.patterns has {len(raw)} patterns; the limit is {MAX_PATTERNS}")
    out: list[Pattern] = []
    for name, spec in raw.items():
        here = f"{where}.patterns.{name}"
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
            raise PatternError(f"{here}: the name must be lowercase letters, digits and _ (start with a letter, "
                               "at most 40 characters)")
        if isinstance(spec, str):
            spec = {"regex": spec}
        if not isinstance(spec, dict):
            raise PatternError(f"{here} must be a table with a regex")
        unknown = set(spec) - {"regex", "kind", "action"}
        if unknown:
            raise PatternError(f"Unknown keys in {here}: {', '.join(sorted(map(str, unknown)))}")
        regex = spec.get("regex")
        if not isinstance(regex, str) or not regex:
            raise PatternError(f"{here}.regex must be a non-empty string")
        kind = str(spec.get("kind", "pii")).strip().lower()
        if kind not in KINDS:
            raise PatternError(f"{here}.kind = {spec.get('kind')!r} is not valid; use pii or secret")
        action = spec.get("action")
        if action is not None:
            action = str(action).strip().lower()
            if action not in actions:
                raise PatternError(f"{here}.action = {spec.get('action')!r} is not valid; use one of "
                                   f"{', '.join(actions)}")
        try:
            rx = _compile(regex)
        except PatternError as exc:
            raise PatternError(f"{here}: {exc}") from exc
        out.append(Pattern(name, rx, kind, action))
    return tuple(out)


def parse_deny_columns(raw: Any, where: str) -> tuple[str, ...]:
    """Column names (bare, or table.column / schema.table.column) that are never returned."""
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(c, str) for c in raw):
        raise PatternError(f"{where}.deny_columns must be a list of column names")
    if len(raw) > MAX_DENY_COLUMNS:
        raise PatternError(f"{where}.deny_columns has {len(raw)} names; the limit is {MAX_DENY_COLUMNS}")
    names: list[str] = []
    for column in raw:
        text = column.strip().strip('"`').lower()
        if not _COLUMN_RE.fullmatch(text):
            raise PatternError(f"{where}.deny_columns: {column!r} is not a column name (use the exact name; "
                               "wildcards are not supported)")
        names.append(text)
    return tuple(dict.fromkeys(names))


def merge_global(conn_policy: Any, global_policy: dict[str, Any]) -> Any:
    """A connection's policy with the top-level [policy] patterns and deny list added (the connection wins on
    a pattern of the same name)."""
    if not global_policy or not isinstance(conn_policy, (dict, type(None))):
        return conn_policy      # a malformed connection policy is reported by the guard, as before
    merged = dict(conn_policy or {})
    if global_policy.get("patterns"):
        own = merged.get("patterns")
        merged["patterns"] = {**global_policy["patterns"], **(own if isinstance(own, dict) else {})}
    if global_policy.get("deny_columns"):
        own_list = merged.get("deny_columns")
        merged["deny_columns"] = [*global_policy["deny_columns"], *(own_list if isinstance(own_list, list) else [])]
    return merged


def match_whole(value: str, patterns: tuple[Pattern, ...]) -> str | None:
    return next((p.category for p in patterns if p.regex.fullmatch(value)), None)
