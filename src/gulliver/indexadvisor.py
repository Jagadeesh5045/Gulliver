"""Index advisor: which indexes would help a query or a workload.

Two levels of evidence, always labelled:

  heuristic   candidates read from the SQL itself (equality filters first, then join keys, then one range
              column, then ORDER BY ... LIMIT columns). Engine-neutral: no database is needed.
  confirmed   on Postgres with the hypopg extension, each candidate is created as a hypothetical index (nothing is
              written, the session is read-only) and the query is planned again: `confirmed` means the planner
              picks the index and its cost goes down; `not_confirmed` means it does not.

Nothing here creates an index. The DDL is text for a human to review.
"""

from __future__ import annotations

import json
import re
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from .engines.base import Engine, EngineError

SMALL_TABLE_ROWS = 10_000     # below this an index rarely pays off
MAX_COLUMNS = 4
MAX_CANDIDATES = 8
MAX_WORKLOAD_CANDIDATES = 20
MIN_IMPROVEMENT = 0.05        # planner cost must fall by at least 5% to count as confirmed
_RANGE = (exp.GT, exp.GTE, exp.LT, exp.LTE)
_NAME_OK = re.compile(r"[^a-z0-9_]+")


def _table_name(table: exp.Table) -> str:
    return ".".join(p for p in (table.catalog, table.db, table.name) if p)


def _plain_column(node: exp.Expression | None) -> exp.Column | None:
    """The column when `node` is a bare column (casts and parentheses allowed), else None: an index on `ts` does
    not serve DATE(ts) = ..."""
    while isinstance(node, exp.Paren):
        node = node.this
    return node if isinstance(node, exp.Column) else None


def _has_column(node: exp.Expression | None) -> bool:
    return node is not None and node.find(exp.Column) is not None


def _conjuncts(node: exp.Expression | None) -> list[exp.Expression]:
    if node is None:
        return []
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return _conjuncts(node.left) + _conjuncts(node.right)
    return [node]


class _Uses:
    """Per table: the columns a query filters, joins and orders on, in the order they appear."""

    def __init__(self) -> None:
        self.eq: dict[str, list[str]] = {}
        self.range: dict[str, list[str]] = {}
        self.join: dict[str, list[str]] = {}
        self.order: dict[str, list[str]] = {}
        self.wrapped: dict[str, list[str]] = {}   # columns inside a function in a filter (GV005)

    def add(self, bucket: dict[str, list[str]], table: str, column: str) -> None:
        cols = bucket.setdefault(table, [])
        if column.lower() not in (c.lower() for c in cols):
            cols.append(column)

    def tables(self) -> list[str]:
        seen: list[str] = []
        for bucket in (self.eq, self.join, self.range, self.order):
            for table in bucket:
                if table not in seen:
                    seen.append(table)
        return seen


def _resolver(scope: Any, table_info: dict[str, dict] | None):
    tables: dict[str, str] = {}
    for alias, source in scope.sources.items():
        if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier):
            tables[str(alias).lower()] = _table_name(source)
    info = {k.lower(): v for k, v in (table_info or {}).items()}

    def columns_of(table: str) -> set[str] | None:
        entry = info.get(table.lower()) or info.get(table.split(".")[-1].lower())
        cols = (entry or {}).get("columns")
        return {str(c["name"]).lower() for c in cols} if cols else None

    def resolve(column: exp.Column) -> str | None:
        if column.table:
            return tables.get(column.table.lower())
        if len(tables) == 1 and len(scope.sources) == 1:
            return next(iter(tables.values()))
        owners = [t for t in dict.fromkeys(tables.values()) if (columns_of(t) or set()) >= {column.name.lower()}]
        return owners[0] if len(owners) == 1 else None

    return resolve


def _read_condition(node: exp.Expression, resolve: Any, uses: _Uses, in_join: bool) -> None:
    for part in _conjuncts(node):
        if isinstance(part, exp.EQ):
            left, right = _plain_column(part.left), _plain_column(part.right)
            if left is not None and right is not None:
                lt, rt = resolve(left), resolve(right)
                if lt and rt and lt != rt:
                    uses.add(uses.join, lt, left.name)
                    uses.add(uses.join, rt, right.name)
                continue
            for col, other in ((left, part.right), (right, part.left)):
                if col is not None and not _has_column(other):
                    table = resolve(col)
                    if table:
                        uses.add(uses.eq, table, col.name)
            for side, other in ((part.left, part.right), (part.right, part.left)):
                if _plain_column(side) is None and _has_column(side) and not _has_column(other):
                    for col in side.find_all(exp.Column):
                        table = resolve(col)
                        if table:
                            uses.add(uses.wrapped, table, col.name)
        elif isinstance(part, exp.In) and not part.args.get("query"):
            col = _plain_column(part.this)
            if col is not None and not any(_has_column(e) for e in part.expressions):
                table = resolve(col)
                if table:
                    uses.add(uses.eq, table, col.name)
        elif isinstance(part, _RANGE):
            for col, other in ((_plain_column(part.left), part.right), (_plain_column(part.right), part.left)):
                if col is not None and not _has_column(other):
                    table = resolve(col)
                    if table:
                        uses.add(uses.range, table, col.name)
        elif isinstance(part, exp.Between):
            col = _plain_column(part.this)
            if col is not None and not _has_column(part.args.get("low")) and not _has_column(part.args.get("high")):
                table = resolve(col)
                if table:
                    uses.add(uses.range, table, col.name)
        elif isinstance(part, exp.Like):
            col = _plain_column(part.this)
            pattern = part.expression
            if (col is not None and isinstance(pattern, exp.Literal) and pattern.is_string
                    and pattern.this[:1] not in ("%", "_", "")):
                table = resolve(col)
                if table:
                    uses.add(uses.range, table, col.name)


def read_uses(tree: exp.Expression, table_info: dict[str, dict] | None = None) -> _Uses:
    uses = _Uses()
    for scope in traverse_scope(tree):
        select = scope.expression
        if not isinstance(select, exp.Select):
            continue
        resolve = _resolver(scope, table_info)
        where = select.args.get("where")
        if where is not None:
            _read_condition(where.this, resolve, uses, in_join=False)
        for join in select.args.get("joins") or []:
            on = join.args.get("on")
            if on is not None:
                _read_condition(on, resolve, uses, in_join=True)
            for ident in join.args.get("using") or []:
                name = ident.name if isinstance(ident, exp.Expression) else str(ident)
                for source in scope.sources.values():
                    if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier):
                        uses.add(uses.join, _table_name(source), name)
        order = select.args.get("order")
        if order is not None and select.args.get("limit") is not None:
            cols = [_plain_column(o.this) for o in order.expressions]
            if cols and all(c is not None for c in cols):
                owners = {resolve(c) for c in cols if c is not None}
                if len(owners) == 1 and None not in owners:
                    for c in cols:
                        if c is not None:
                            uses.add(uses.order, next(iter(owners)), c.name)
    return uses


def _quote(name: str, dialect: str) -> str:
    return exp.to_identifier(name, quoted=not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)).sql(dialect=dialect)


def index_name(table: str, columns: list[str]) -> str:
    base = _NAME_OK.sub("_", f"idx_{table.split('.')[-1]}_{'_'.join(columns)}".lower()).strip("_")
    return base[:60] or "idx_gulliver"


def ddl_for(table: str, columns: list[str], dialect: str) -> tuple[str, str | None]:
    """(kind, statement). Warehouses without secondary indexes get the clustering statement instead."""
    target = ".".join(_quote(p, dialect) for p in table.split("."))
    cols = ", ".join(_quote(c, dialect) for c in columns)
    if dialect == "snowflake":
        return "clustering", f"ALTER TABLE {target} CLUSTER BY ({cols})"
    if dialect == "bigquery":
        return "clustering", None
    return "index", f"CREATE INDEX {index_name(table, columns)} ON {target} ({cols})"


def candidates(sql: str, dialect: str = "duckdb", table_info: dict[str, dict] | None = None,
               existing: dict[str, list[list[str]]] | None = None) -> dict[str, Any]:
    """Heuristic index candidates for one query. Returns {"candidates": [...], "notes": [...]}.

    table_info: {table: {"rows": n, "columns": [...]}} (optional; resolves unqualified columns and skips small
    tables). existing: {table: [[col, ...], ...]} indexes that are already there (optional)."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except SqlglotError:
        return {"candidates": [], "notes": ["The SQL could not be parsed, so no index candidates were read."]}
    try:
        uses = read_uses(tree, table_info)
    except Exception as exc:   # unusual SQL must not break the report this is part of
        return {"candidates": [], "notes": [f"Index candidates could not be read ({type(exc).__name__})."]}
    info = {k.lower(): v for k, v in (table_info or {}).items()}
    have = {k.lower(): v for k, v in (existing or {}).items()}
    out: list[dict[str, Any]] = []
    notes: list[str] = []
    for table in uses.tables():
        columns: list[str] = []
        reasons: list[str] = []
        for col in uses.eq.get(table, []):
            columns.append(col)
            reasons.append(f"equality filter on {col}")
        for col in uses.join.get(table, []):
            if col.lower() not in (c.lower() for c in columns):
                columns.append(col)
                reasons.append(f"join key {col}")
        ranged = [c for c in uses.range.get(table, []) if c.lower() not in (x.lower() for x in columns)]
        if ranged:
            columns.append(ranged[0])
            reasons.append(f"range filter on {ranged[0]} (last, so the equality columns narrow first)")
        elif uses.order.get(table):
            for col in uses.order[table]:
                if col.lower() not in (c.lower() for c in columns):
                    columns.append(col)
                    reasons.append(f"ORDER BY {col} with LIMIT (the index returns rows already sorted)")
        columns = columns[:MAX_COLUMNS]
        reasons = reasons[:MAX_COLUMNS]
        if not columns:
            continue
        entry = info.get(table.lower()) or info.get(table.split(".")[-1].lower()) or {}
        rows = entry.get("rows")
        if rows is not None and rows < SMALL_TABLE_ROWS:
            notes.append(f"{table} has about {rows:,} rows: too small for an index on "
                         f"({', '.join(columns)}) to matter.")
            continue
        lowered = [c.lower() for c in columns]
        covered = next((ix for ix in have.get(table.lower(), []) + have.get(table.split(".")[-1].lower(), [])
                        if [c.lower() for c in ix[:len(lowered)]] == lowered), None)
        if covered:
            notes.append(f"{table} already has an index starting with ({', '.join(columns)}).")
            continue
        kind, statement = ddl_for(table, columns, dialect)
        cand: dict[str, Any] = {"table": table, "columns": columns, "kind": kind, "reasons": reasons,
                                "evidence": "heuristic"}
        if statement:
            cand["ddl"] = statement
        if kind == "clustering":
            cand["note"] = ("This warehouse has no secondary indexes: cluster (or partition) the table by these "
                            "columns instead" + ("." if statement else
                                                 "; on BigQuery set the table's clustering fields."))
        if rows is not None:
            cand["table_rows"] = rows
        out.append(cand)
    for table, cols in uses.wrapped.items():
        notes.append(f"{table}: {', '.join(cols)} sits inside a function in a filter, so an index on it cannot be "
                     "used. Rewrite the filter first (lint GV005; gulliver_fix does it with the same rows).")
    return {"candidates": out[:MAX_CANDIDATES], "notes": notes}


# -- what the engine already has ---------------------------------------------------------------------------
def existing_indexes(engine: Engine, tables: list[str]) -> dict[str, list[list[str]]]:
    """{table: [[column, ...], ...]} for the engines that have indexes. Empty when it cannot be read."""
    out: dict[str, list[list[str]]] = {}
    try:
        if engine.name == "postgres":
            rows = engine._run(  # type: ignore[attr-defined]
                "SELECT n.nspname, t.relname, "
                "ARRAY(SELECT a.attname FROM unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord) "
                "JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.attnum ORDER BY k.ord) "
                "FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid "
                "JOIN pg_namespace n ON n.oid = t.relnamespace "
                "WHERE t.relname = ANY(%s)", [[t.split(".")[-1] for t in tables]])
            for schema, name, cols in rows:
                full = name if schema == "public" else f"{schema}.{name}"
                out.setdefault(full.lower(), []).append([str(c) for c in cols or []])
        elif engine.name == "duckdb":
            rows = engine.con.execute(  # type: ignore[attr-defined]
                "SELECT schema_name, table_name, expressions FROM duckdb_indexes()").fetchall()
            for schema, name, expressions in rows:
                cols = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", str(expressions or ""))
                full = name if schema == "main" else f"{schema}.{name}"
                out.setdefault(str(full).lower(), []).append(cols)
    except Exception:   # a catalog that cannot be read only means fewer skips
        return {}
    return out


# -- hypopg: let the Postgres planner say whether it would use the index ------------------------------------------
def hypopg_available(engine: Engine) -> bool:
    if engine.name != "postgres":
        return False
    try:
        return bool(engine._run("SELECT 1 FROM pg_extension WHERE extname = 'hypopg'"))  # type: ignore[attr-defined]
    except EngineError:
        return False


def _total_cost(plan_doc: Any) -> float | None:
    if isinstance(plan_doc, list) and plan_doc:
        plan_doc = plan_doc[0]
    root = plan_doc.get("Plan") if isinstance(plan_doc, dict) else None
    cost = (root or {}).get("Total Cost")
    return float(cost) if isinstance(cost, (int, float)) else None


def confirm_with_hypopg(engine: Engine, sql: str, cands: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Plan `sql` with each candidate as a hypothetical index. Returns copies with evidence `confirmed` or
    `not_confirmed` and the planner cost before and after. Nothing is written: hypopg indexes live in this
    session's memory and are reset afterwards."""
    run = engine._run  # type: ignore[attr-defined]
    try:
        before = _total_cost(engine.plan(sql))
    except EngineError:
        return cands
    if before is None:
        return cands
    out: list[dict[str, Any]] = []
    for cand in cands:
        new = dict(cand)
        if cand.get("kind") == "index" and cand.get("ddl"):
            try:
                run("SELECT hypopg_reset()")
                created = run("SELECT indexname FROM hypopg_create_index(%s)", [cand["ddl"]])
                name = str(created[0][0]) if created else ""
                plan_doc = engine.plan(sql)
                after = _total_cost(plan_doc)
                used = bool(name) and name in json.dumps(plan_doc, default=str)
                if after is not None:
                    improvement = 1.0 - after / before if before else 0.0
                    ok = used and improvement >= MIN_IMPROVEMENT
                    new.update(evidence="confirmed" if ok else "not_confirmed",
                               planner_cost_before=round(before, 2), planner_cost_after=round(after, 2),
                               planner_cost_saved_pct=round(max(0.0, improvement) * 100, 1), used_by_plan=used,
                               confirmed_by="hypopg (hypothetical index; planner cost units, not time or money)")
            except EngineError as exc:
                new["confirm_error"] = str(exc)
            finally:
                try:
                    run("SELECT hypopg_reset()")
                except EngineError:
                    pass
        out.append(new)
    return out


def advise(engine: Engine | None, sql: str, dialect: str, table_info: dict[str, dict] | None = None,
           hypopg: bool | None = None) -> dict[str, Any]:
    """Candidates for one query, confirmed with hypopg when the connection has it (`hypopg`: already known)."""
    tables = list((table_info or {}).keys())
    existing = existing_indexes(engine, tables) if engine is not None and tables else {}
    result = candidates(sql, dialect, table_info, existing)
    result["evidence"] = "heuristic"
    if hypopg is None:
        hypopg = engine is not None and bool(result["candidates"]) and hypopg_available(engine)
    if engine is not None and result["candidates"] and hypopg:
        result["candidates"] = confirm_with_hypopg(engine, sql, result["candidates"])
        result["evidence"] = "hypopg"
    elif engine is not None and engine.name == "postgres" and result["candidates"]:
        result["notes"].append("Heuristic only: install the hypopg extension (CREATE EXTENSION hypopg, by a "
                               "human) and Gulliver confirms each candidate with the planner.")
    return result


# -- a whole workload (gulliver_top) -------------------------------------------------------------------------
def for_workload(items: list[dict[str, Any]], dialect: str, engine: Engine | None,
                 rank_by: str, month_factor: float | None) -> dict[str, Any]:
    """Candidates over the analysed query groups of `gulliver top`, each priced from the history.

    items: [{"rank", "sql", "calls", "cost_usd", "runtime_s", "share_pct", "tables": {...table info}}].
    The price of a candidate is the share of the workload spent by the queries it could help: an upper bound
    for what the index can save, not a prediction. With hypopg the planner's cost change is added per query."""
    merged: dict[tuple[str, tuple[str, ...]], dict[str, Any]] = {}
    notes: list[str] = []
    confirmed_any = False
    hypopg = engine is not None and hypopg_available(engine)
    for item in items:
        info = item.get("tables") or {}
        found = advise(engine, item["sql"], dialect, info, hypopg=hypopg)
        for note in found["notes"]:
            if note not in notes and len(notes) < 20:
                notes.append(note)
        for cand in found["candidates"]:
            key = (cand["table"].lower(), tuple(c.lower() for c in cand["columns"]))
            entry = merged.setdefault(key, {**{k: v for k, v in cand.items() if not k.startswith("planner_")
                                               and k not in ("used_by_plan", "evidence", "confirm_error")},
                                            "evidence": "heuristic", "helps": [], "calls": 0, "cost_usd": 0.0,
                                            "runtime_s": 0.0, "share_pct": 0.0, "_saved": 0.0, "_confirmed": 0,
                                            "_checked": 0})
            entry["helps"].append(item["rank"])
            entry["calls"] += int(item.get("calls") or 0)
            entry["cost_usd"] += float(item.get("cost_usd") or 0.0)
            entry["runtime_s"] += float(item.get("runtime_s") or 0.0)
            entry["share_pct"] += float(item.get("share_pct") or 0.0)
            if cand.get("evidence") in ("confirmed", "not_confirmed"):
                entry["_checked"] += 1
                if cand["evidence"] == "confirmed":
                    entry["_confirmed"] += 1
                    confirmed_any = True
                    metric = float(item.get("cost_usd") or 0.0) or float(item.get("runtime_s") or 0.0)
                    entry["_saved"] += metric * float(cand.get("planner_cost_saved_pct") or 0.0) / 100.0
    out: list[dict[str, Any]] = []
    for entry in merged.values():
        checked, confirmed, saved = entry.pop("_checked"), entry.pop("_confirmed"), entry.pop("_saved")
        priced: dict[str, Any] = {
            "queries": len(entry["helps"]), "calls": entry.pop("calls"),
            "workload_share_pct": round(min(100.0, entry.pop("share_pct")), 1), "ranked_by": rank_by,
            "basis": f"share of the workload's {rank_by} spent by the queries this could help (an upper bound "
                     "for the saving, not a prediction)",
        }
        cost, runtime = entry.pop("cost_usd"), entry.pop("runtime_s")
        if cost:
            priced["observed_cost_usd"] = round(cost, 6)
            if month_factor:
                priced["cost_per_month_usd"] = round(cost * month_factor, 2)
        if runtime:
            priced["observed_runtime_s"] = round(runtime, 3)
        if checked:
            entry["evidence"] = "confirmed" if confirmed else "not_confirmed"
            entry["confirmed_for"] = f"{confirmed} of {checked} queries (hypopg)"
            if confirmed and saved:
                unit = "usd" if cost else "runtime_s"
                priced[f"planner_saving_{unit}"] = round(saved, 6)
                priced["planner_saving_accuracy"] = ("heuristic: planner cost units applied to the observed "
                                                     "cost; not a measurement")
        entry["priced"] = priced
        out.append(entry)
    out.sort(key=lambda e: (e["evidence"] != "confirmed", -e["priced"]["workload_share_pct"], e["table"]))
    if not hypopg and engine is not None and engine.name == "postgres" and out:
        notes.append("Heuristic only: with the hypopg extension Gulliver confirms each candidate with the planner.")
    return {"evidence": "hypopg" if hypopg else "heuristic", "candidates": out[:MAX_WORKLOAD_CANDIDATES],
            "omitted": max(0, len(out) - MAX_WORKLOAD_CANDIDATES), "notes": notes,
            "confirmed": confirmed_any,
            "note": "An index speeds up reads and slows down writes and takes space. Review each one; Gulliver "
                    "never creates them."}


def for_top(ranked: list[dict[str, Any]], groups: list[Any], dialect: str, engine: Engine | None,
            rank_by: str, month_factor: float | None) -> dict[str, Any]:
    """`gulliver top --indexes`: candidates for the analysed groups (the full SQL comes from the group, the
    numbers from the ranked item)."""
    from .core import _table_infos
    from .sqlsafety import classify

    items: list[dict[str, Any]] = []
    for item, group in zip(ranked, groups, strict=False):
        statement = classify(group.sql, dialect)
        if statement.kind == "block" or statement.select is None:
            continue
        infos: dict[str, dict] = {}
        if engine is not None:
            found, _ = _table_infos(engine, statement)
            infos = {k: v.as_dict(with_columns=True) for k, v in found.items()}
        items.append({"rank": item["rank"], "sql": statement.select.sql(dialect=dialect), "calls": item.get("calls"),
                      "cost_usd": item.get("cost_usd"), "runtime_s": item.get("runtime_s"),
                      "share_pct": item.get("share_pct"), "tables": infos})
    result = for_workload(items, dialect, engine, rank_by, month_factor)
    result["queries_read"] = len(items)
    if engine is None:
        result["notes"].append("No connection of this dialect: table sizes are unknown, so candidates are not "
                               "filtered by table size or by existing indexes.")
    if not ranked:
        result["notes"].append("No groups were analysed (analyze=0): raise analyze to get index candidates.")
    return result


def render_workload_text(result: dict[str, Any]) -> list[str]:
    lines = ["", f"Index candidates ({result['evidence']}; priced as the share of the workload they could help):"]
    if not result["candidates"]:
        lines.append("  none")
    for c in result["candidates"]:
        priced = c["priced"]
        lines.append(f"  [{c['evidence']}] {c['table']}({', '.join(c['columns'])})  helps #"
                     f"{', #'.join(str(r) for r in c['helps'])}  {priced['workload_share_pct']:g}% of the workload")
        if c.get("ddl"):
            lines.append(f"      {c['ddl']}")
    for note in result.get("notes") or []:
        lines.append(f"  note: {note}")
    return lines
