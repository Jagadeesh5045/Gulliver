"""Answer verification: does the number a query returns mean what the question asked?

Text-to-SQL agents rarely fail with a syntax error; they fail with a confident, wrong number. The usual causes
are silent: a join that repeats rows (one order per order line, so SUM(amount) counts orders several times), an
inner join that drops rows with no partner or a NULL key, a WHERE filter that turns a LEFT JOIN into an inner
join, a NOT IN over a subquery that returns NULL (so it keeps nothing), an answer that is not at the grain the
question asked for, or a total that does not match an independent count. `gulliver verify-answer` checks a
query for these traps on the real data and returns evidence, not a guess:

  GA001 join-fan-out           a join repeats the rows a SUM / AVG / COUNT(col) adds up (measured)        fail
  GA002 rows-counted-many-times COUNT(*) over a join where every table's rows repeat (chasm trap)        fail
  GA003 inner-join-drops-rows  rows of the aggregated table have no partner (or a NULL key) and drop out  warn
  GA004 left-join-made-inner   a WHERE condition on the optional side of an outer join removes its NULLs  warn
  GA005 not-in-null            NOT IN (subquery) where the subquery returns NULL: no row can pass         fail
  GA006 grain-violated         the answer has more than one row per `grain` value (or NULL grain values)  fail/warn
  GA007 total-mismatch         SUM(total_column) differs from a known total or an independent query      fail
  GA008 join-not-verifiable    a join this check cannot measure (no equality, a function source, ...)    warn

How a join is measured: for each join that sits between an aggregate and the table it reads, one gated query
counts, on the near table's own rows (with the query's filters on that table), how many rows match more than
one row of the far table under the full join condition (with the far table's filters). A row that matches k
rows is counted k times by every SUM, AVG or COUNT(col) of the near side. GROUP BY expressions of the far table
are taken into account: a near row that meets one far row per group is not repeated inside a group. Filters
that span other tables are not applied, so a fan-out is measured on the rows each table could contribute.

Every query is one statement Gulliver writes itself and runs through the same gate as gulliver_run's checks
(estimate, budget, approval, loop guard, ledger). The checks return counts only, so no row values leave the
engine; a total for `total_column` is refused when the connection policy masks or denies that column.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from sqlglot import exp

from . import guard
from .config import ConfigError, Settings
from .core import _engine, _error, _fmt_usd, _store, _table_infos
from .engines import Engine, EngineError, dialect_for
from .security import policy_for
from .sqlsafety import classify, sql_fingerprint

RULES = {
    "GA001": "join-fan-out",
    "GA002": "rows-counted-many-times",
    "GA003": "inner-join-drops-rows",
    "GA004": "left-join-made-inner",
    "GA005": "not-in-null",
    "GA006": "grain-violated",
    "GA007": "total-mismatch",
    "GA008": "join-not-verifiable",
}
DEFAULT_CHECKS = 8
MAX_CHECKS = 20
MAX_GRAIN = 16
FLOAT_EPS = 1e-9          # relative difference that still counts as equal (floating point sums)
PURPOSE = "verify_answer"
_PROTECTED = ("deny", "mask", "hash", "last4")


def _immune_types() -> tuple[type, ...]:
    names = ("Min", "Max", "AnyValue", "ApproxDistinct", "ArgMax", "ArgMin", "LogicalAnd", "LogicalOr", "First",
             "Last", "Grouping")
    return tuple(getattr(exp, n) for n in names if isinstance(getattr(exp, n, None), type))


_IMMUNE = _immune_types()   # a repeated row cannot change these aggregates
_NULL_TOLERANT = tuple(getattr(exp, n) for n in ("Coalesce", "Case", "If", "Nvl2", "Or")
                       if isinstance(getattr(exp, n, None), type))


# -- small helpers -------------------------------------------------------------------------------------------
def _arg(node: exp.Expression, name: str) -> Any:
    value = node.args.get(name + "_")
    return value if value is not None else node.args.get(name)


def _conjuncts(cond: exp.Expression | None) -> list[exp.Expression]:
    if cond is None:
        return []
    while isinstance(cond, exp.Paren):
        cond = cond.this
    if isinstance(cond, exp.And):
        out: list[exp.Expression] = []
        for part in cond.flatten():
            out.extend(_conjuncts(part))
        return out
    return [cond]


def _aliases(node: exp.Expression) -> set[str]:
    return {c.table for c in node.find_all(exp.Column)}


def _plain(node: exp.Expression, dialect: str) -> str:
    copy = node.copy()
    for ident in copy.find_all(exp.Identifier):
        ident.set("quoted", False)
    return copy.sql(dialect=dialect)


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _int(value: Any) -> int:
    number = _num(value)
    return int(round(number)) if number is not None else 0


def _fmt(value: float | None) -> str:
    if value is None:
        return "NULL"
    if float(value).is_integer() and abs(value) < 1e15:
        return f"{int(value):,}"
    if 1e-3 <= abs(value) < 1e15:
        return f"{value:,.4f}".rstrip("0").rstrip(".")
    return f"{value:.6g}"


def _pct(part: int, whole: int) -> str:
    if not whole:
        return "n/a"
    share = 100.0 * part / whole
    if 0 < part < whole and round(share, 1) in (0.0, 100.0):
        return "<0.1%" if share < 50 else ">99.9%"
    return f"{share:.1f}%"


# -- the query as sources, joins and measures ------------------------------------------------------------------
@dataclass
class _Source:
    alias: str
    node: exp.Expression
    label: str
    checkable: bool
    filters: list[exp.Expression] = field(default_factory=list)


@dataclass
class _Join:
    prior: str
    joined: str
    prior_cols: list[exp.Expression]
    joined_cols: list[exp.Expression]
    side: str
    text: str
    cross: list[exp.Expression] = field(default_factory=list)
    made_inner: bool = False


@dataclass
class _Measure:
    text: str
    kind: str                     # values | rows | immune | unresolved
    aliases: frozenset[str] = frozenset()


@dataclass
class _Scope:
    name: str
    select: exp.Select
    sources: dict[str, _Source]
    joins: list[_Join]
    group: list[exp.Expression]
    measures: list[_Measure]
    unverifiable: list[tuple[str, str]] = field(default_factory=list)   # (alias, reason)
    made_inner: dict[str, str] = field(default_factory=dict)            # alias -> the WHERE condition
    notes: list[str] = field(default_factory=list)


def _schema(infos: dict[str, Any], dialect: str) -> Any:
    from sqlglot.schema import MappingSchema

    schema = MappingSchema(dialect=dialect)
    for ref, info in infos.items():
        cols = getattr(info, "columns", None) or []
        if not cols:
            continue
        try:
            schema.add_table(exp.to_table(ref, dialect=dialect), {str(c["name"]): "TEXT" for c in cols},
                             dialect=dialect)
        except Exception:   # mixed name depths: qualify without a schema (qualified columns still work)
            return None
    return schema


def qualified(select: exp.Expression, dialect: str, infos: dict[str, Any]) -> tuple[exp.Expression | None, str]:
    """The query with every column qualified by its source alias (and USING turned into ON), or (None, why)."""
    from sqlglot.optimizer.qualify import qualify

    for schema in (_schema(infos, dialect), None):
        try:
            tree = qualify(select.copy(), schema=schema, dialect=dialect, validate_qualify_columns=False)
            return tree, ""
        except Exception as exc:  # noqa: PERF203 - a second try without the schema
            reason = f"{type(exc).__name__}: {exc}"
    return None, reason


def _scope_name(select: exp.Select, root: exp.Expression) -> str:
    cte = select.find_ancestor(exp.CTE)
    if cte is not None:
        return f"CTE {cte.alias_or_name}"
    node: exp.Expression | None = select
    while node is not None and node is not root:
        if isinstance(node, (exp.Subquery, exp.Exists, exp.In)):
            return "subquery"
        node = node.parent
    return "main query"


def _source(item: exp.Expression, dialect: str) -> _Source:
    alias = item.alias_or_name
    if isinstance(item, exp.Table) and isinstance(item.this, exp.Identifier):
        bare = item.copy()
        bare.set("alias", None)
        name = _plain(bare, dialect)
        label = name if name.split(".")[-1].lower() == alias.lower() else f"{name} {alias}"
        return _Source(alias, item, label, True)
    if isinstance(item, exp.Subquery) and isinstance(item.this, (exp.Select, exp.Union)) and not item.find(exp.Lateral):
        return _Source(alias, item, f"(subquery) {alias}", True)
    return _Source(alias, item, f"{type(item).__name__.lower()} {alias}", False)


def _null_rejecting(cond: exp.Expression) -> bool:
    """False when a WHERE condition can be true for the NULLs of an outer join (IS NULL, COALESCE, OR, CASE)."""
    if any(cond.find_all(*_NULL_TOLERANT)):
        return False
    for is_ in cond.find_all(exp.Is):
        if isinstance(is_.expression, exp.Null) and not isinstance(is_.parent, exp.Not):
            return False
    return True


def _measure(agg: exp.AggFunc, sources: dict[str, _Source], dialect: str) -> _Measure:
    text = _plain(agg, dialect)
    if isinstance(agg, _IMMUNE) or isinstance(agg.this, exp.Distinct) or agg.args.get("distinct"):
        return _Measure(text, "immune")
    cols = list(agg.find_all(exp.Column))
    if not cols:   # COUNT(*), COUNT(1), SUM(1): counts the joined rows
        return _Measure(text, "rows")
    aliases = {c.table for c in cols}
    if "" in aliases or not aliases <= set(sources):
        return _Measure(text, "unresolved", frozenset(aliases))
    return _Measure(text, "values", frozenset(aliases))


def _analyze_select(select: exp.Select, root: exp.Expression, dialect: str) -> _Scope | None:
    joins = select.args.get("joins") or []
    from_ = _arg(select, "from")
    if not joins or from_ is None:
        return None
    items = [from_.this] + [j.this for j in joins]
    sources: dict[str, _Source] = {}
    for item in items:
        src = _source(item, dialect)
        sources[src.alias] = src
    scope = _Scope(_scope_name(select, root), select, sources, [], [], [])
    prior: list[str] = [items[0].alias_or_name]
    for j in joins:
        joined = j.this.alias_or_name
        kind = (j.args.get("kind") or "").upper()
        side = (j.args.get("side") or "").upper()
        if kind in ("SEMI", "ANTI"):          # never repeats the left rows
            prior.append(joined)
            continue
        pairs: dict[str, tuple[list[exp.Expression], list[exp.Expression]]] = {}
        cross: list[exp.Expression] = []
        for cond in _conjuncts(j.args.get("on")):
            if cond.find(exp.Select):
                scope.notes.append(f"A join condition with a subquery ({_plain(cond, dialect)[:80]}) is not measured.")
                continue
            used = _aliases(cond)
            if isinstance(cond, exp.EQ):
                left, right = _aliases(cond.this), _aliases(cond.expression)
                if len(left) == 1 and len(right) == 1 and left != right and "" not in left | right:
                    a, b = next(iter(left)), next(iter(right))
                    if b == joined and a in prior:
                        pairs.setdefault(a, ([], []))[0].append(cond.this)
                        pairs[a][1].append(cond.expression)
                        continue
                    if a == joined and b in prior:
                        pairs.setdefault(b, ([], []))[0].append(cond.expression)
                        pairs[b][1].append(cond.this)
                        continue
            if used == {joined} and side in ("", "LEFT"):     # it only limits which rows of `joined` take part
                sources[joined].filters.append(cond)
            elif len(used) == 1 and used <= set(prior) and not side:
                sources[next(iter(used))].filters.append(cond)
            else:
                cross.append(cond)
        if j.args.get("using"):
            scope.unverifiable.append((joined, "USING could not be resolved to columns (no table metadata)"))
        elif not pairs:
            reason = "a cross join" if kind == "CROSS" or j.args.get("on") is None else "no equality between columns"
            scope.unverifiable.append((joined, reason))
        elif len(pairs) > 1:
            scope.unverifiable.append((joined, f"it joins {len(pairs)} earlier tables at once ({', '.join(pairs)})"))
        else:
            other, (pcols, jcols) = next(iter(pairs.items()))
            mine = [c for c in cross if _aliases(c) <= {other, joined}]
            if len(mine) < len(cross):
                scope.notes.append(f"Join to {joined}: conditions that use a third table are left out of its check.")
            on_text = " AND ".join(f"{_plain(p, dialect)} = {_plain(q, dialect)}" for p, q in zip(pcols, jcols, strict=True))
            scope.joins.append(_Join(other, joined, pcols, jcols, side, f"{other} -> {joined} ON {on_text}", mine))
        prior.append(joined)
    known = set(sources)
    where = select.args.get("where")
    for cond in _conjuncts(where.this if where is not None else None):
        if cond.find(exp.Select):
            continue
        used = _aliases(cond)
        if len(used) == 1 and used <= known and "" not in used:
            sources[next(iter(used))].filters.append(cond)
        elif len(used) == 2 and used <= known:
            for jn in scope.joins:
                if {jn.prior, jn.joined} == used:
                    jn.cross.append(cond)
        for jn in scope.joins:
            if jn.side == "LEFT":
                optional = {jn.joined}
            elif jn.side == "RIGHT":
                optional = set(prior[:prior.index(jn.joined)])
            elif jn.side == "FULL":
                optional = {jn.prior, jn.joined}
            else:
                continue
            if optional & used and _null_rejecting(cond):
                jn.made_inner = True
                scope.made_inner.setdefault(jn.joined, _plain(cond, dialect))
    group = _arg(select, "group")
    scope.group = list(group.expressions) if group is not None else []
    for projection in select.expressions:
        for agg in projection.find_all(exp.AggFunc):
            if agg.find_ancestor(exp.Window) is not None or agg.find_ancestor(exp.Select) is not select:
                continue
            if agg.find_ancestor(exp.AggFunc) is not None:
                continue
            scope.measures.append(_measure(agg, sources, dialect))
    return scope


def analyze(tree: exp.Expression, dialect: str) -> list[_Scope]:
    """Every SELECT in the query (main query, CTEs, subqueries) that joins tables and aggregates."""
    scopes = []
    for select in tree.find_all(exp.Select):
        scope = _analyze_select(select, tree, dialect)
        if scope is not None:
            scopes.append(scope)
    return scopes


def _component(scope: _Scope, start: str, without: _Join) -> set[str]:
    seen = {start}
    todo = [start]
    while todo:
        here = todo.pop()
        for jn in scope.joins:
            if jn is without:
                continue
            for a, b in ((jn.prior, jn.joined), (jn.joined, jn.prior)):
                if a == here and b not in seen:
                    seen.add(b)
                    todo.append(b)
    return seen


def _near_side(scope: _Scope, jn: _Join, aliases: frozenset[str]) -> str | None:
    """'prior' when the aliases sit on the prior side of the join, 'joined' for the other side, None when the
    measure spans both (the join is inside the measure's own grain)."""
    left = _component(scope, jn.prior, jn)
    right = _component(scope, jn.joined, jn)
    if aliases <= left and not aliases & right:
        return "prior"
    if aliases <= right and not aliases & left:
        return "joined"
    return None


# -- the measuring queries ----------------------------------------------------------------------------------------
def _with(ctes: list[str], root_with: Any) -> str:
    recursive = "RECURSIVE " if root_with is not None and root_with.args.get("recursive") else ""
    return f"WITH {recursive}" + ",\n".join(ctes)


def _where(parts: list[str]) -> str:
    return (" WHERE " + " AND ".join(f"({p})" for p in parts)) if parts else ""


def join_sql(scope: _Scope, jn: _Join, near_is_prior: bool, root_ctes: list[str], root_with: Any, dialect: str,
             unmatched: bool) -> str:
    """One statement that measures a join from the near table's side (see the module docstring)."""
    def q(node: exp.Expression) -> str:
        return node.sql(dialect=dialect)

    near, far = (jn.prior, jn.joined) if near_is_prior else (jn.joined, jn.prior)
    near_cols, far_cols = (jn.prior_cols, jn.joined_cols) if near_is_prior else (jn.joined_cols, jn.prior_cols)
    near_src, far_src = scope.sources[near], scope.sources[far]
    ids: list[str] = []
    for node in [*near_cols, *[c for cond in jn.cross for c in cond.find_all(exp.Column) if c.table == near]]:
        text = q(node)
        if text not in ids:
            ids.append(text)
    on = [f"{q(a)} = {q(b)}" for a, b in zip(near_cols, far_cols, strict=True)] + [q(c) for c in jn.cross]
    near_filters = [q(c) for c in near_src.filters]
    far_filters = [q(c) for c in far_src.filters]
    far_groups = [q(g) for g in scope.group if _aliases(g) == {far}]
    not_null = [f"{i} IS NOT NULL" for i in ids]
    named = ", ".join(f"{i} AS gv_i{n}" for n, i in enumerate(ids))
    same = " AND ".join(f"gv_match.gv_i{n} = gv_near.gv_i{n}" for n in range(len(ids)))
    near_from, far_from = q(near_src.node), q(far_src.node)
    ctes = [
        *root_ctes,
        f"gv_near AS (SELECT {named}, COUNT(*) AS gv_c FROM {near_from}{_where(near_filters + not_null)} "
        f"GROUP BY {', '.join(ids)})",
        f"gv_match AS (SELECT {named}, COUNT(*) AS gv_m FROM {near_from} JOIN {far_from} ON "
        f"{' AND '.join(f'({p})' for p in on + far_filters)}{_where(near_filters + not_null)} "
        f"GROUP BY {', '.join(ids + far_groups)})",
        f"gv_fan AS (SELECT {', '.join(f'gv_match.gv_i{n}' for n in range(len(ids)))}, MAX(gv_near.gv_c) AS gv_c, "
        f"MAX(gv_match.gv_m / gv_near.gv_c) AS gv_x, SUM(gv_match.gv_m - gv_near.gv_c) AS gv_extra FROM gv_match "
        f"JOIN gv_near ON {same} WHERE gv_match.gv_m > gv_near.gv_c "
        f"GROUP BY {', '.join(f'gv_match.gv_i{n}' for n in range(len(ids)))})",
    ]
    null_any = " OR ".join(f"{q(c)} IS NULL" for c in near_cols)
    parts = [
        f"(SELECT COUNT(*) FROM {near_from}{_where(near_filters)}) AS gv_near_rows",
        f"(SELECT COUNT(*) FROM {near_from}{_where(near_filters + [null_any])}) AS gv_null_rows",
        "(SELECT SUM(gv_c) FROM gv_fan) AS gv_fan_rows",
        "(SELECT MAX(gv_x) FROM gv_fan) AS gv_max_matches",
        "(SELECT SUM(gv_extra) FROM gv_fan) AS gv_extra_rows",
    ]
    if unmatched:
        exists = f"NOT EXISTS (SELECT 1 FROM {far_from}{_where(on)})"
        parts.append(f"(SELECT COUNT(*) FROM {near_from}{_where(near_filters + [exists])}) AS gv_unmatched")
    return _with(ctes, root_with) + "\nSELECT " + ",\n  ".join(parts)


def _preserved(jn: _Join, near_is_prior: bool) -> bool:
    """Does the join keep the near table's rows that have no partner?"""
    if jn.made_inner:
        return False
    return jn.side == "FULL" or (jn.side == "LEFT" and near_is_prior) or (jn.side == "RIGHT" and not near_is_prior)


# -- the tool ---------------------------------------------------------------------------------------------------
def _validate(grain: Any, total_column: Any, expect_total: Any, against: Any, tolerance: Any,
              max_checks: Any) -> str | None:
    if grain is not None:
        if not isinstance(grain, list) or not all(isinstance(g, str) and g.strip() for g in grain):
            return "grain must be a list of output column names."
        if len(grain) > MAX_GRAIN:
            return f"grain takes at most {MAX_GRAIN} columns."
    if total_column is not None and (not isinstance(total_column, str) or not total_column.strip()):
        return "total_column must be the name of an output column."
    if expect_total is not None and _num(expect_total) is None:
        return "expect_total must be a finite number."
    if against is not None and (not isinstance(against, str) or not against.strip()):
        return "against must be one SELECT that returns one number."
    if expect_total is not None and against is not None:
        return "Give expect_total or against, not both."
    if (expect_total is not None or against is not None) and total_column is None:
        return "expect_total and against need total_column: the output column to add up."
    if total_column is not None and expect_total is None and against is None:
        return "total_column needs expect_total (a known number) or against (a SELECT that returns the number)."
    if isinstance(tolerance, bool) or _num(tolerance) is None or not 0 <= float(tolerance) <= 1:
        return "tolerance must be a relative difference from 0 to 1 (0.01 = 1%)."
    if isinstance(max_checks, bool) or not isinstance(max_checks, int) or not 0 <= max_checks <= MAX_CHECKS:
        return f"max_checks must be a whole number from 0 to {MAX_CHECKS}."
    return None


class _Run:
    """Collects checks, findings, evidence and money for one verify_answer call."""

    def __init__(self, settings: Settings, conn: Any, engine: Engine) -> None:
        self.settings, self.conn, self.engine = settings, conn, engine
        self.checks: list[dict[str, Any]] = []
        self.findings: list[dict[str, Any]] = []
        self.evidence: list[str] = []
        self.not_checked: list[dict[str, Any]] = []
        self.notes: list[str] = []
        self.cost = 0.0
        self.priced = True
        self.queries = 0

    def query(self, sql: str, what: str) -> dict[str, Any] | None:
        from .features import Blocked, _gated_run

        try:
            res = _gated_run(self.settings, self.conn.name, self.engine, sql, PURPOSE, preview_rows=2)
        except Blocked as blocked:
            info = blocked.result
            self.not_checked.append({"check": what, "status": info.get("status"),
                                     "reason": info.get("error") or info.get("next_step"),
                                     **({"receipt_id": info["receipt_id"]} if info.get("receipt_id") else {})})
            return None
        except EngineError as exc:
            self.not_checked.append({"check": what, "status": "error", "reason": str(exc)[:400]})
            return None
        self.queries += 1
        if res.get("cost_usd") is None:
            self.priced = False
        else:
            self.cost += float(res["cost_usd"])
        rows = res.get("rows") or []
        return rows[0] if rows else {}

    def find(self, rule: str, severity: str, scope: str, message: str, fix: str, **measured: Any) -> None:
        item = {"rule": rule, "name": RULES[rule], "severity": severity, "scope": scope, "message": message,
                "fix": fix}
        if measured:
            item["measured"] = measured
        self.findings.append(item)
        self.evidence.append(f"{rule} {message}")


def _join_checks(run: _Run, scopes: list[_Scope], tree: exp.Expression, dialect: str, budget: int) -> None:
    root_with = _arg(tree, "with")
    root_ctes = [c.sql(dialect=dialect) for c in root_with.expressions] if root_with is not None else []
    for scope in scopes:
        measured_here = any(m.kind in ("values", "rows") for m in scope.measures)
        for alias, reason in scope.unverifiable if measured_here else []:
            run.find("GA008", "warn", scope.name, f"In the {scope.name}, the join to {scope.sources[alias].label} "
                     f"cannot be measured: {reason}.",
                     "Join on equal columns (a = b) where you can, or check the row counts with gulliver_profile.")
        for alias, cond in scope.made_inner.items():
            run.find("GA004", "warn", scope.name, f"In the {scope.name}, the outer join to "
                     f"{scope.sources[alias].label} is filtered in WHERE ({cond}): rows without a match are "
                     "removed, so it works as an inner join.",
                     "Move the condition into the join's ON clause to keep the unmatched rows, or write "
                     "INNER JOIN if dropping them is intended.")
        run.notes.extend(f"{scope.name}: {note}" for note in scope.notes)
    # which join, from which side, matters for which measure
    wanted: dict[tuple[int, int, bool], dict[str, Any]] = {}
    order: list[tuple[int, int, bool]] = []
    for si, scope in enumerate(scopes):
        for m in scope.measures:
            if m.kind == "unresolved":
                run.not_checked.append({"check": f"{m.text} in the {scope.name}", "status": "skipped",
                                        "reason": "its columns could not be matched to one table of the join"})
            if m.kind != "values":
                continue
            for ji, jn in enumerate(scope.joins):
                side = _near_side(scope, jn, m.aliases)
                if side is None:
                    continue
                k = (si, ji, side == "prior")
                if k not in wanted:
                    wanted[k] = {"measures": [], "rows_for": set()}
                    order.append(k)
                wanted[k]["measures"].append(m.text)
    for si, scope in enumerate(scopes):
        if not any(m.kind == "rows" for m in scope.measures):
            continue
        for alias in scope.sources:
            for ji, jn in enumerate(scope.joins):
                side = _near_side(scope, jn, frozenset({alias}))
                if side is None:
                    continue
                k = (si, ji, side == "prior")
                if k not in wanted:
                    wanted[k] = {"measures": [], "rows_for": set()}
                    order.append(k)
                wanted[k]["rows_for"].add(alias)
    results: dict[tuple[int, int, bool], dict[str, Any]] = {}
    for n, k in enumerate(order):
        si, ji, near_is_prior = k
        scope, jn = scopes[si], scopes[si].joins[ji]
        near, far = (jn.prior, jn.joined) if near_is_prior else (jn.joined, jn.prior)
        what = f"join {scope.sources[near].label} -> {scope.sources[far].label} in the {scope.name}"
        if not (scope.sources[near].checkable and scope.sources[far].checkable):
            run.not_checked.append({"check": what, "status": "skipped", "reason": "a source is not a table or subquery"})
            continue
        if n >= budget:
            run.not_checked.append({"check": what, "status": "skipped",
                                    "reason": f"max_checks ({budget}) reached; raise max_checks to measure it"})
            continue
        want_unmatched = bool(wanted[k]["measures"]) and not _preserved(jn, near_is_prior)
        sql = join_sql(scope, jn, near_is_prior, root_ctes, root_with, dialect, want_unmatched)
        row = run.query(sql, what)
        if row is None:
            continue
        near_rows, fan_rows = _int(row.get("gv_near_rows")), _int(row.get("gv_fan_rows"))
        measured = {"near_rows": near_rows, "repeated_rows": fan_rows,
                    "max_matches_per_row": max(_int(row.get("gv_max_matches")), 1 if near_rows else 0),
                    "extra_rows": _int(row.get("gv_extra_rows")), "null_join_value_rows": _int(row.get("gv_null_rows"))}
        if want_unmatched:
            measured["unmatched_rows"] = _int(row.get("gv_unmatched"))
        results[k] = measured
        run.checks.append({"check": "join", "scope": scope.name, "join": jn.text, "near": scope.sources[near].label,
                           "far": scope.sources[far].label, "side": jn.side.lower() or "inner",
                           "measures": wanted[k]["measures"], "result": "repeats_rows" if fan_rows else "no_repeats",
                           "measured": measured, "sql": sql})
        nl, fl = scope.sources[near].label, scope.sources[far].label
        names = ", ".join(wanted[k]["measures"])
        verb = "counts" if len(wanted[k]["measures"]) == 1 else "count"
        top = measured["max_matches_per_row"]
        if fan_rows and wanted[k]["measures"]:
            run.find("GA001", "fail", scope.name,
                     f"{fan_rows:,} of {near_rows:,} {nl} rows ({_pct(fan_rows, near_rows)}) match more than one "
                     f"{fl} row (up to {top:,}) in the {scope.name}, so {names} {verb} them up to {top:,} times "
                     f"({measured['extra_rows']:,} extra rows).",
                     f"Aggregate {fl} to one row per join value in a subquery or CTE before the join, or use "
                     f"EXISTS when {fl} only filters the rows. COUNT(DISTINCT ...) only fixes counts, not sums.",
                     **measured, join=jn.text)
        elif wanted[k]["measures"]:
            per_group = " per group" if any(_aliases(g) == {far} for g in scope.group) else ""
            run.evidence.append(f"Join {jn.text} in the {scope.name}: each of the {near_rows:,} {nl} rows meets at "
                                f"most one {fl} row{per_group}, so {names} {verb} each row once.")
        unmatched = measured.get("unmatched_rows", 0)
        if want_unmatched and unmatched:
            nulls = measured["null_join_value_rows"]
            run.find("GA003", "warn", scope.name,
                     f"{unmatched:,} of {near_rows:,} {nl} rows ({_pct(unmatched, near_rows)}) have no partner in "
                     f"{fl}" + (f" ({nulls:,} with a NULL join value)" if nulls else "")
                     + f", so the join leaves them out of {', '.join(wanted[k]['measures'])}.",
                     f"If they belong in the answer, use LEFT JOIN {fl} (and COALESCE the label); if not, say "
                     "in the answer that they are excluded.", near_rows=near_rows, unmatched_rows=unmatched,
                     null_join_value_rows=nulls, join=jn.text)
    # COUNT(*) over a join: which table's rows does it count?
    for si, scope in enumerate(scopes):
        rows_measures = [m.text for m in scope.measures if m.kind == "rows"]
        if not rows_measures:
            continue
        repeated: dict[str, bool | None] = {}
        for alias in scope.sources:
            state: bool | None = False
            for ji, jn in enumerate(scope.joins):
                side = _near_side(scope, jn, frozenset({alias}))
                if side is None:
                    continue
                got = results.get((si, ji, side == "prior"))
                if got is None:
                    state = None if state is False else state
                elif got["repeated_rows"]:
                    state = True
            repeated[alias] = state
        if scope.unverifiable or any(v is None for v in repeated.values()):
            run.not_checked.append({"check": f"{', '.join(rows_measures)} in the {scope.name}", "status": "skipped",
                                    "reason": "not every join could be measured"})
            continue
        counted = [a for a, rep in repeated.items() if not rep]
        if not counted:
            run.find("GA002", "fail", scope.name,
                     f"In the {scope.name}, every table's rows repeat in the join, so {', '.join(rows_measures)} "
                     "counts combinations of rows, not rows of any one table (chasm trap).",
                     "Count each table in its own subquery (or CTE) grouped by the shared key, then join the counts.")
        else:
            labels = ", ".join(scope.sources[a].label for a in counted)
            others = [scope.sources[a].label for a, rep in repeated.items() if rep]
            run.evidence.append(f"{', '.join(rows_measures)} in the {scope.name} counts rows of {labels}"
                                + (f"; rows of {', '.join(others)} repeat, so use COUNT(DISTINCT <their key>) to "
                                   "count those." if others else "."))


def _not_in_checks(run: _Run, tree: exp.Expression, dialect: str, budget: int) -> None:
    root_with = _arg(tree, "with")
    root_ctes = [c.sql(dialect=dialect) for c in root_with.expressions] if root_with is not None else []
    done = 0
    for node in tree.find_all(exp.Not):
        if not isinstance(node.this, exp.In) or node.this.args.get("query") is None:
            continue
        sub = node.this.args["query"]
        body = sub.this if isinstance(sub, exp.Subquery) else sub
        names = getattr(body, "named_selects", [])
        tables = sorted({_plain(t.this, dialect) for t in body.find_all(exp.Table) if isinstance(t.this, exp.Identifier)})
        text = (f"{_plain(node.this.this, dialect)[:80]} NOT IN (SELECT {names[0] if names else '...'} FROM "
                f"{', '.join(tables)[:80] or '...'})")
        defined = {t.alias_or_name for t in body.find_all(exp.Table)} | \
                  {s.alias_or_name for s in body.find_all(exp.Subquery)} | \
                  {c.alias_or_name for c in body.find_all(exp.CTE)}
        if len(names) != 1 or any(c.table and c.table not in defined for c in body.find_all(exp.Column)):
            run.not_checked.append({"check": f"NULL check for {text}", "status": "skipped",
                                    "reason": "a correlated subquery or one with several columns"})
            continue
        if done >= budget:
            run.not_checked.append({"check": f"NULL check for {text}", "status": "skipped",
                                    "reason": f"max_checks ({budget}) reached"})
            continue
        done += 1
        col = exp.to_identifier(names[0], quoted=True).sql(dialect=dialect)
        sql = (_with(root_ctes, root_with) + "\n" if root_ctes else "") + \
            f"SELECT COUNT(*) AS gv_nulls FROM ({body.sql(dialect=dialect)}) AS gv_sub WHERE gv_sub.{col} IS NULL"
        row = run.query(sql, f"NULL check for {text}")
        if row is None:
            continue
        nulls = _int(row.get("gv_nulls"))
        run.checks.append({"check": "not_in_null", "expression": text, "result": "nulls" if nulls else "no_nulls",
                           "measured": {"null_values": nulls}, "sql": sql})
        if nulls:
            run.find("GA005", "fail", "query", f"{text}: the subquery returns {nulls:,} NULL value(s), so NOT IN is "
                     "never true and the answer silently loses every row it should keep.",
                     "Use NOT EXISTS (SELECT 1 FROM ... WHERE inner.col = outer.col), or add WHERE col IS NOT NULL "
                     "inside the subquery.", null_values=nulls)
        else:
            run.evidence.append(f"{text}: the subquery returns no NULL, so NOT IN behaves as written.")


def _output_names(engine: Engine, sql: str) -> list[str]:
    return [str(c) for c in engine.query_columns(sql)]


def _protected(run: _Run, stmt: Any, dialect: str, column: str) -> str | None:
    infos, _ = _table_infos(run.engine, stmt)
    _, found = guard.check_query(run.settings, run.conn, stmt, dialect, infos, [])
    for item in found.get("sensitive_columns") or []:
        if str(item.get("column", "")).lower() == column.lower() and item.get("action") in _PROTECTED:
            return str(item.get("action"))
    return None


def _answer_checks(run: _Run, stmt: Any, dialect: str, grain: list[str] | None, total_column: str | None,
                   expect_total: Any, against: str | None, tolerance: float) -> dict[str, Any]:
    out: dict[str, Any] = {}
    inner = stmt.select.sql(dialect=dialect)
    try:
        names = _output_names(run.engine, inner)
    except EngineError as exc:
        run.not_checked.append({"check": "grain and total", "status": "error", "reason": str(exc)[:400]})
        return out
    by_lower = {n.lower(): n for n in names}
    wanted = [*(grain or []), *([total_column] if total_column else [])]
    missing = [c for c in wanted if c.strip().lower() not in by_lower]
    if missing:
        raise ValueError(f"Not an output column of the query: {', '.join(missing)}. It returns: "
                         f"{', '.join(names[:40])}.")
    q = run.engine.quote
    total = by_lower[total_column.strip().lower()] if total_column else None
    if total is not None:
        action = _protected(run, stmt, dialect, total)
        if action:
            raise PermissionError(f"The connection policy applies '{action}' to {total}, so Gulliver does not "
                                  "return its total.")
    if grain:
        cols = [by_lower[g.strip().lower()] for g in grain]
        refs = [f"gv_a.{q(c)}" for c in cols]
        inner_sel = ", ".join(f"{r} AS gv_g{n}" for n, r in enumerate(refs)) + ", COUNT(*) AS gv_n" + \
            (f", SUM(gv_a.{q(total)}) AS gv_s" if total else "")
        nulls = " OR ".join(f"gv_g{n} IS NULL" for n in range(len(refs)))
        sql = ("SELECT COUNT(*) AS gv_groups, SUM(gv_n) AS gv_rows, "
               "SUM(CASE WHEN gv_n > 1 THEN 1 ELSE 0 END) AS gv_dup_groups, MAX(gv_n) AS gv_max_rows, "
               f"SUM(CASE WHEN {nulls} THEN gv_n ELSE 0 END) AS gv_null_rows"
               + (", SUM(gv_s) AS gv_total" if total else "")
               + f" FROM (SELECT {inner_sel} FROM ({inner}) AS gv_a GROUP BY {', '.join(refs)}) AS gv_grain")
    else:
        sql = f"SELECT COUNT(*) AS gv_rows, SUM(gv_a.{q(total)}) AS gv_total FROM ({inner}) AS gv_a"  # type: ignore[arg-type]
    row = run.query(sql, "grain and total of the answer")
    if row is None:
        return out
    rows = _int(row.get("gv_rows"))
    out["answer_rows"] = rows
    if grain:
        cols = [by_lower[g.strip().lower()] for g in grain]
        dup, top, null_rows = _int(row.get("gv_dup_groups")), _int(row.get("gv_max_rows")), _int(row.get("gv_null_rows"))
        groups = _int(row.get("gv_groups"))
        measured = {"rows": rows, "distinct_grain_values": groups, "repeated_grain_values": dup,
                    "max_rows_per_grain_value": top, "rows_with_null_grain": null_rows}
        run.checks.append({"check": "grain", "grain": cols, "result": "violated" if dup else "holds",
                           "measured": measured, "sql": sql})
        label = ", ".join(cols)
        if dup:
            run.find("GA006", "fail", "answer", f"The answer has {rows:,} rows but only {groups:,} distinct "
                     f"({label}) values: {dup:,} of them appear more than once (up to {top:,} rows), so it is not "
                     f"one row per ({label}).",
                     "Group by exactly the grain columns, or find the join that repeats rows (see GA001).",
                     **measured)
        else:
            run.evidence.append(f"Grain ({label}): {rows:,} rows, one per value.")
        if null_rows:
            run.find("GA006", "warn", "answer", f"{null_rows:,} answer row(s) have a NULL in ({label}); a NULL "
                     "group usually comes from an outer join without a match or a missing value.",
                     "Say what the NULL group means in the answer, or filter or COALESCE it.", **measured)
    if total is not None:
        got = _num(row.get("gv_total"))
        expected: float | None
        source: str
        if against is not None:
            expected, source = _against(run, against, dialect)
            if expected is None and source == "":
                return out
        else:
            expected, source = float(expect_total), "the expected total"
        out["total"] = {"column": total, "answer": got, "expected": expected, "tolerance": tolerance}
        limit = max(tolerance, FLOAT_EPS) * max(abs(got or 0.0), abs(expected or 0.0))
        same = got is not None and expected is not None and abs(got - expected) <= limit
        if got is None and expected is None:
            same = True
        diff = (got - expected) if got is not None and expected is not None else None
        measured = {"answer_total": got, "expected_total": expected, "difference": diff, "tolerance": tolerance}
        run.checks.append({"check": "total", "column": total, "against": source, "result": "match" if same else
                           "mismatch", "measured": measured, "sql": sql})
        if same:
            run.evidence.append(f"Total of {total}: {_fmt(got)} matches {source} ({_fmt(expected)}).")
        else:
            share = f", {abs(diff) / abs(expected) * 100:.2f}%" if diff is not None and expected else ""
            run.find("GA007", "fail", "answer", f"Total of {total} is {_fmt(got)} but {source} is {_fmt(expected)} "
                     f"(difference {_fmt(diff)}{share}).",
                     "Find where the two formulations differ: a join that repeats or drops rows (GA001, GA003), a "
                     "filter on one side only, or NULLs.", **measured)
    return out


def _against(run: _Run, against: str, dialect: str) -> tuple[float | None, str]:
    stmt = classify(against, dialect, policy_for(run.conn))
    if stmt.kind != "read" or stmt.select is None:
        raise ValueError("against must be one SELECT that returns one number: "
                         + (stmt.reason or "it is not a read-only SELECT."))
    names = _output_names(run.engine, stmt.select.sql(dialect=dialect))
    if len(names) != 1:
        raise ValueError(f"against must return one column; it returns {len(names)} ({', '.join(names[:10])}).")
    action = _protected(run, stmt, dialect, names[0])
    if action:
        raise PermissionError(f"The connection policy applies '{action}' to {names[0]}, so Gulliver does not "
                              "return it.")
    sql = stmt.select.sql(dialect=dialect)
    from .features import Blocked, _gated_run

    try:
        res = _gated_run(run.settings, run.conn.name, run.engine, sql, PURPOSE, preview_rows=2)
    except Blocked as blocked:
        info = blocked.result
        run.not_checked.append({"check": "against query", "status": info.get("status"),
                                "reason": info.get("error") or info.get("next_step"),
                                **({"receipt_id": info["receipt_id"]} if info.get("receipt_id") else {})})
        return None, ""
    run.queries += 1
    if res.get("cost_usd") is None:
        run.priced = False
    else:
        run.cost += float(res["cost_usd"])
    rows = res.get("rows") or []
    if len(rows) != 1:
        raise ValueError(f"against must return exactly one row; it returned {len(rows)}"
                         + (" or more" if res.get("truncated") else "") + ".")
    value = next(iter(rows[0].values()))
    number = _num(value)
    if value is not None and number is None:
        raise ValueError("against must return a number.")
    return number, "the against query"


def verify_answer(settings: Settings, sql: str, connection: str | None = None, grain: list[str] | None = None,
                  total_column: str | None = None, expect_total: float | None = None, against: str | None = None,
                  tolerance: float = 0.0, max_checks: int = DEFAULT_CHECKS) -> dict[str, Any]:
    """Check a query's answer for silent traps on the real data. See the module docstring."""
    problem = _validate(grain, total_column, expect_total, against, tolerance, max_checks)
    if problem:
        return _error(problem, "Fix the argument and call again.")
    if not sql or not sql.strip():
        return _error("Give the SELECT whose answer you want to verify.",
                      "Pass the exact SQL you ran (or will run) with gulliver_run.")
    result: dict[str, Any] = {"action": PURPOSE}
    try:
        conn_cfg = settings.connection(connection)
    except ConfigError as exc:
        return _error(str(exc))
    dialect = dialect_for(conn_cfg.engine)
    stmt = classify(sql, dialect, policy_for(conn_cfg))
    if stmt.kind == "block":
        return {**result, "status": "block", "statement": stmt.public(),
                "next_step": stmt.reason or "Give one read-only SELECT."}
    if stmt.kind != "read" or stmt.select is None:
        return _error("verify-answer checks one read-only SELECT; this statement writes.",
                      "Pass the SELECT part of the statement.")
    result.update(connection=conn_cfg.name, engine=conn_cfg.engine, sql_hash=sql_fingerprint(sql))
    try:
        with _engine(settings, connection) as (conn, engine):
            run = _Run(settings, conn, engine)
            infos, _ = _table_infos(engine, stmt)
            tree, why = qualified(stmt.select, dialect, infos)
            scopes: list[_Scope] = []
            if tree is None:
                run.not_checked.append({"check": "joins", "status": "skipped",
                                        "reason": f"the query could not be analysed ({why[:200]})"})
            else:
                try:
                    scopes = analyze(tree, dialect)
                except Exception as exc:   # an unusual query shape: say so instead of guessing
                    run.not_checked.append({"check": "joins", "status": "skipped",
                                            "reason": f"the query could not be analysed ({type(exc).__name__})"})
                _join_checks(run, scopes, tree, dialect, max_checks)
                _not_in_checks(run, tree, dialect, max_checks)
            answer = _answer_checks(run, stmt, dialect, grain, total_column, expect_total, against,
                                    float(tolerance)) if (grain or total_column) else {}
    except (ValueError, PermissionError) as exc:
        status = "block" if isinstance(exc, PermissionError) else "error"
        return {**result, "status": status, "error": str(exc),
                "next_step": "Leave that column out of total_column, or ask the human." if status == "block"
                else "Fix the argument and call again."}
    except (EngineError, ConfigError) as exc:
        return _error(str(exc))
    return _finish(settings, result, run, scopes, answer)


def _finish(settings: Settings, result: dict[str, Any], run: _Run, scopes: list[_Scope],
            answer: dict[str, Any]) -> dict[str, Any]:
    severities = {f["severity"] for f in run.findings}
    status = "fail" if "fail" in severities else "warn" if ("warn" in severities or run.not_checked) else "ok"
    joins = sum(len(s.joins) + len(s.unverifiable) for s in scopes)
    nothing = not run.checks and not run.findings and not run.not_checked
    if nothing:
        run.evidence.append("No SUM, AVG or COUNT reads across a join here, so a join cannot count a row twice. "
                            "Pass grain or total_column to check more.")
    fails = [f for f in run.findings if f["severity"] == "fail"]
    if fails:
        verdict = f"Do not trust this answer yet: {fails[0]['message']}"
        if len(fails) > 1:
            verdict += f" (and {len(fails) - 1} more problem(s))"
        step = ("Do not present this number. Apply the `fix` of each finding, then call gulliver_verify_answer "
                "again with the new SQL.")
    elif status == "warn":
        verdict = "No trap that changes the number was measured, but some checks warn or could not run."
        step = ("Read findings and not_checked. Present the answer with the evidence lines and say what was not "
                "verified.")
    elif nothing:
        verdict = "Nothing to measure: no SUM, AVG or COUNT reads across a join, and no grain or total was given."
        step = "Present the answer; pass grain, or total_column with expect_total or against, to check more."
    else:
        verdict = "Every measured check passed."
        step = "Present the answer together with the evidence lines; run it with gulliver_run if you have not."
    result.update(status=status, verdict=verdict, evidence=run.evidence, findings=run.findings, checks=run.checks,
                  not_checked=run.not_checked, notes=run.notes, joins_found=joins, queries_run=run.queries,
                  cost_usd=round(run.cost, 6) if run.priced else None, next_step=step, **answer)
    if result["cost_usd"] is not None:
        result["cost"] = _fmt_usd(result["cost_usd"])
    _store(settings).save_receipt(result)
    return result


# -- text output --------------------------------------------------------------------------------------------------
def render_text(result: dict[str, Any]) -> str:
    if result.get("status") in ("error", "block") or "verdict" not in result:
        return f"{result.get('status')}: {result.get('error') or result.get('next_step', '')}"
    lines = [f"{result['status']}: {result['verdict']}", ""]
    for line in result.get("evidence") or []:
        lines.append(f"- {line}")
    for f in result.get("findings") or []:
        lines.append(f"  fix ({f['rule']}): {f['fix']}")
    for item in result.get("not_checked") or []:
        lines.append(f"not checked: {item['check']}: {item.get('reason') or item.get('status')}")
    cost = result.get("cost") or "unpriced"
    lines.append(f"\n{result.get('queries_run', 0)} gated quer{'y' if result.get('queries_run') == 1 else 'ies'}, "
                 f"{cost}. receipt {result.get('receipt_id', '')}")
    lines.append(f"next: {result.get('next_step', '')}")
    return "\n".join(lines)


__all__ = ["RULES", "analyze", "join_sql", "qualified", "render_text", "verify_answer"]
