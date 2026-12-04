"""gulliver_explain: the engine's query plan, read as findings an agent can act on.

The plan comes from the same EXPLAIN that preflight uses for its estimate (one call, no data read). By default
the query is NOT executed. `analyze=true` asks for EXPLAIN ANALYZE, which runs the query: Gulliver only does that
when the budget gate would let `gulliver_run` run it, and the result always says which of the two happened
(`executed`, `plan_source`).

Plan rules (GX...) are separate from the lint rules (GV...): lint reads the SQL text, these read what the planner
decided. Each finding names the plan node, the lint rule about the same problem when there is one, and a
concrete next step.

  GX001 seq-scan-on-big-table      a filter that reads a whole big table
  GX002 sort-or-hash-spills        a sort or hash that goes (or is expected to go) to disk
  GX003 row-misestimate            the planner's row count is far from the measured one (analyze only)
  GX004 cross-join                 a join without a condition
  GX005 nested-loop-large-inputs   a row-by-row join over two large inputs
"""

from __future__ import annotations

from typing import Any

from . import cancel, guard, indexadvisor
from .config import ConfigError, Settings
from .core import _engine, _error, _fmt_usd, _gate, _scrubbed, _store, _table_infos
from .engines import Engine, EngineError, dialect_for
from .engines.base import PlanNotSupported
from .lint import RULES, lint
from .security import policy_for
from .sqlsafety import SYNTAX_ERROR_NEXT_STEP, classify

PLAN_RULES = {
    "GX001": "seq-scan-on-big-table",
    "GX002": "sort-or-hash-spills",
    "GX003": "row-misestimate",
    "GX004": "cross-join",
    "GX005": "nested-loop-large-inputs",
}
# the lint rules about the same problem, most specific first
RELATED_LINT = {
    "GX001": ("GV005", "GV013", "GV004"),
    "GX002": ("GV006", "GV011"),
    "GX003": (),
    "GX004": ("GV003",),
    "GX005": ("GV008", "GV003"),
}
_PLAN_TEXT = ("filter", "index_cond", "condition", "join_filter", "sort_key")   # plan fields that quote SQL text
BIG_TABLE_ROWS = 100_000          # GX001: tables smaller than this are cheap to scan
SELECTIVE_SHARE = 0.2             # GX001: the filter keeps at most this share of the table
BIG_SORT_ROWS = 1_000_000         # GX002 (estimated): rows sorted or hashed without a known memory limit
MISESTIMATE_FACTOR = 10.0         # GX003
MISESTIMATE_MIN_ROWS = 1_000
BIG_PRODUCT_ROWS = 10_000_000     # GX004 (error) / GX005: rows on one side x rows on the other
MAX_PLAN_NODES = 200              # nodes returned in `plan`
MAX_FINDINGS = 25
ANALYZE_TIMEOUT_CAP = 300.0

_SEQ = ("Seq Scan", "SEQ_SCAN", "TABLE_SCAN", "Parallel Seq Scan")
_DUCK_NL = ("NESTED_LOOP_JOIN", "BLOCKWISE_NL_JOIN", "PIECEWISE_MERGE_JOIN", "IE_JOIN")
_DUCK_WRAPPERS = ("RESULT_COLLECTOR", "EXPLAIN_ANALYZE", "QUERY_ROOT")


def _int(value: Any) -> int | None:
    try:
        return int(float(str(value).replace("~", "").strip()))
    except (TypeError, ValueError):
        return None


# -- one plan shape for every engine -----------------------------------------------------------------------
def _pg_node(node: dict[str, Any], path: str) -> dict[str, Any]:
    op = str(node.get("Node Type") or "?")
    loops = _int(node.get("Actual Loops")) or 1
    actual = _int(node.get("Actual Rows"))
    out: dict[str, Any] = {"id": path, "op": op, "est_rows": _int(node.get("Plan Rows")),
                           "width": _int(node.get("Plan Width"))}
    if node.get("Relation Name"):
        schema = node.get("Schema")
        out["table"] = f"{schema}.{node['Relation Name']}" if schema and schema != "public" else node["Relation Name"]
    if actual is not None:
        out["actual_rows"] = actual * loops
    for key, name in (("Filter", "filter"), ("Index Cond", "index_cond"), ("Hash Cond", "condition"),
                      ("Merge Cond", "condition"), ("Join Filter", "join_filter"), ("Join Type", "join_type"),
                      ("Index Name", "index"), ("Sort Method", "sort_method"), ("Sort Space Type", "sort_space"),
                      ("Parent Relationship", "side")):
        if node.get(key) is not None:
            out[name] = node[key]
    if node.get("Sort Key"):
        out["sort_key"] = node["Sort Key"]
    for key, name in (("Sort Space Used", "sort_kb"), ("Hash Batches", "hash_batches"),
                      ("HashAgg Batches", "hash_batches"), ("Disk Usage", "disk_kb"),
                      ("Temp Written Blocks", "temp_blocks"), ("Rows Removed by Filter", "rows_removed")):
        value = _int(node.get(key))
        if value is not None:
            out[name] = value * loops if name == "rows_removed" else value
    out["children"] = [_pg_node(child, f"{path}.{i}") for i, child in enumerate(node.get("Plans") or [])
                       if isinstance(child, dict)]
    return out


def _duck_children(node: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for c in (node.get("children") or []) if isinstance(c, dict)]


def _duck_node(node: dict[str, Any], path: str) -> dict[str, Any]:
    extra = node.get("extra_info") if isinstance(node.get("extra_info"), dict) else {}
    op = str(node.get("name") or node.get("type") or "?").strip()
    out: dict[str, Any] = {"id": path, "op": op, "est_rows": _int(extra.get("Estimated Cardinality")), "width": None}
    table = extra.get("Table")
    if table:
        short = ".".join(str(table).split(".")[1:]) if str(table).count(".") >= 2 else str(table)
        out["table"] = short.removeprefix("main.")
    for key in ("operator_cardinality", "intermediate_rows"):
        if key in node and _int(node[key]) is not None:
            out["actual_rows"] = _int(node[key])
            break
    if extra.get("Filters"):
        out["filter"] = extra["Filters"]
    if extra.get("Conditions"):
        out["condition"] = extra["Conditions"]
    if extra.get("Join Type"):
        out["join_type"] = extra["Join Type"]
    if extra.get("Order By"):
        out["sort_key"] = extra["Order By"]
    if _int(node.get("rows_scanned")) is not None:
        out["rows_scanned"] = _int(node.get("rows_scanned"))
    out["children"] = [_duck_node(child, f"{path}.{i}") for i, child in enumerate(_duck_children(node))]
    return out


def normalize(engine_name: str, raw: Any) -> list[dict[str, Any]]:
    """The engine's plan as a list of root nodes: {id, op, table, est_rows, actual_rows, ..., children}."""
    if engine_name == "postgres":
        doc = raw[0] if isinstance(raw, list) and raw else raw
        root = doc.get("Plan") if isinstance(doc, dict) else None
        return [_pg_node(root, "0")] if isinstance(root, dict) else []
    if engine_name == "duckdb":
        nodes = raw
        if isinstance(raw, dict):   # EXPLAIN ANALYZE: a profile object around the operator tree
            nodes = raw.get("operator") or raw.get("children") or []
        nodes = [n for n in (nodes if isinstance(nodes, list) else [nodes]) if isinstance(n, dict)]
        while len(nodes) == 1 and str(nodes[0].get("name") or "").strip() in _DUCK_WRAPPERS:
            nodes = _duck_children(nodes[0])
        return [_duck_node(n, str(i)) for i, n in enumerate(nodes)]
    return []


def walk(nodes: list[dict[str, Any]]):
    stack = list(reversed(nodes))
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(node.get("children") or []))


def _public_node(node: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in node.items() if k != "children" and v is not None}


def compact(nodes: list[dict[str, Any]], limit: int = MAX_PLAN_NODES) -> tuple[list[dict[str, Any]], int]:
    """The plan as a flat, bounded list (depth first; `id` gives the position in the tree)."""
    flat = [_public_node(n) for n in walk(nodes)]
    return flat[:limit], max(0, len(flat) - limit)


def _rows(node: dict[str, Any]) -> int | None:
    actual = node.get("actual_rows")
    return actual if actual is not None else node.get("est_rows")


def _table_rows(table: str | None, infos: dict[str, dict]) -> int | None:
    if not table:
        return None
    for key in (table.lower(), table.split(".")[-1].lower()):
        if key in infos and infos[key].get("rows") is not None:
            return int(infos[key]["rows"])
    for key, info in infos.items():
        if key.split(".")[-1] == table.split(".")[-1].lower() and info.get("rows") is not None:
            return int(info["rows"])
    return None


def _finding(rule: str, severity: str, evidence: str, node: dict[str, Any], message: str, next_step: str,
             **extra: Any) -> dict[str, Any]:
    return {"rule": rule, "name": PLAN_RULES[rule], "severity": severity, "evidence": evidence,
            "node": _public_node(node), "message": message, "next_step": next_step, **extra}


def findings_from_plan(nodes: list[dict[str, Any]], engine_name: str, infos: dict[str, dict] | None = None,
                       analyzed: bool = False, work_mem_bytes: int | None = None) -> list[dict[str, Any]]:
    """The plan rules. `infos`: table metadata ({ref: {"rows": n}}); `analyzed`: the plan has measured rows."""
    infos = {k.lower(): v for k, v in (infos or {}).items()}
    measured = "measured" if analyzed else "estimated"
    out: list[dict[str, Any]] = []
    for node in walk(nodes):
        op = node["op"]
        kids = node.get("children") or []
        # GX001: a selective filter answered by reading the whole table
        if op in _SEQ and node.get("filter") and node.get("table"):
            total = _table_rows(node["table"], infos)
            if total is None and node.get("rows_removed") is not None and node.get("actual_rows") is not None:
                total = node["rows_removed"] + node["actual_rows"]
            if total is None:
                total = node.get("rows_scanned")
            kept = _rows(node)
            if total and total >= BIG_TABLE_ROWS and kept is not None and kept <= total * SELECTIVE_SHARE:
                if engine_name == "postgres":
                    step = (f"Create an index that starts with the filtered column(s) of {node['table']} (see "
                            "`indexes` for the statement), or filter on the partition key if the table has one. "
                            "The rows stay the same.")
                else:
                    step = (f"Filter {node['table']} on the column it is sorted or partitioned by so whole row "
                            "groups are skipped, and select only the columns you need. An index only helps "
                            "DuckDB for lookups of a few rows.")
                out.append(_finding("GX001", "warn", measured, node,
                                    f"Sequential scan of {node['table']} (about {total:,} rows) to keep about "
                                    f"{kept:,}: the filter {node['filter']} cannot use an index or skip data.", step))
        # GX002: sorts and hashes that leave memory
        spilled = (str(node.get("sort_space") or "").lower() == "disk"
                   or str(node.get("sort_method") or "").lower().startswith("external")
                   or (node.get("hash_batches") or 0) > 1 or (node.get("disk_kb") or 0) > 0)
        is_sort = "Sort" in op or op == "ORDER_BY"
        is_hash = op in ("Hash", "HashAggregate", "HASH_GROUP_BY") or "Hash" in op
        if spilled:
            what = "sort" if is_sort else "hash"
            size = node.get("sort_kb") or node.get("disk_kb")
            out.append(_finding("GX002", "warn", "measured", node,
                                f"This {what} did not fit in memory and went to disk"
                                + (f" ({size:,} kB)" if size else "") + ".",
                                "Reduce the rows before this step (filter earlier, aggregate before joining, drop "
                                "an ORDER BY the caller does not need, or add LIMIT for a top-N). A human can raise "
                                "work_mem for the session; an index on the sort key avoids the sort."))
        elif (is_sort or is_hash) and not analyzed:
            rows = node.get("est_rows")
            width = node.get("width")
            over_mem = (work_mem_bytes is not None and rows is not None and width
                        and rows * width > work_mem_bytes)
            if over_mem or (work_mem_bytes is None and is_sort and rows is not None and rows >= BIG_SORT_ROWS):
                why = (f"about {rows * width / 1024 / 1024:,.0f} MB against work_mem "
                       f"{work_mem_bytes / 1024 / 1024:,.0f} MB" if over_mem and width and work_mem_bytes
                       else f"about {rows:,} rows")
                out.append(_finding("GX002", "info", "estimated", node,
                                    f"This {'sort' if is_sort else 'hash'} is expected to be large ({why}) and may "
                                    "spill to disk.",
                                    "Reduce the rows before this step: filter earlier, aggregate before joining, or "
                                    "add LIMIT so the engine keeps only the top rows. Run with analyze=true (inside "
                                    "the budget) to measure it."))
        # GX003: planner estimate far from reality
        est, actual = node.get("est_rows"), node.get("actual_rows")
        # (a DuckDB scan without its own filter can be cut by a join filter pushed into it: not a misestimate)
        pushed = engine_name == "duckdb" and op in _SEQ and not node.get("filter")
        if (analyzed and not pushed and est is not None and actual is not None
                and max(est, actual) >= MISESTIMATE_MIN_ROWS):
            ratio = (max(est, 1) / max(actual, 1)) if est >= actual else (max(actual, 1) / max(est, 1))
            if ratio >= MISESTIMATE_FACTOR:
                where = f" on {node['table']}" if node.get("table") else ""
                step = (f"Ask a human to run ANALYZE{where} so the planner has fresh statistics; for filters on "
                        "several related columns, extended statistics (CREATE STATISTICS) help."
                        if engine_name == "postgres" else
                        "The planner guessed wrong here, so join order and estimates above this node are "
                        "unreliable: trust gulliver_rehearse over the estimate for this query.")
                out.append(_finding("GX003", "warn", "measured", node,
                                    f"{op}{where}: the planner expected about {est:,} rows, the run produced "
                                    f"{actual:,} ({ratio:,.0f}x off).", step, estimated_rows=est, actual_rows=actual))
        # GX004 / GX005: joins
        if len(kids) >= 2:
            left, right = _rows(kids[0]), _rows(kids[1])
            product = left * right if left is not None and right is not None else None
            pg_loop = op == "Nested Loop"
            inner_indexed = pg_loop and any(n.get("index_cond") for n in walk([kids[1]]))
            cross = op == "CROSS_PRODUCT" or (pg_loop and not node.get("join_filter") and not inner_indexed
                                              and not any(n.get("filter") and "$" in str(n["filter"])
                                                          for n in walk([kids[1]])))
            if cross:
                big = product is not None and product >= BIG_PRODUCT_ROWS
                if product is None or product > max(left or 0, right or 0):
                    out.append(_finding("GX004", "error" if big else "info", measured, node,
                                        "Join without a condition: every row on one side is paired with every row "
                                        "on the other" + (f" (about {left:,} x {right:,} = {product:,} rows)."
                                                          if product is not None else "."),
                                        "Add the join condition (ON a.key = b.key). If you really need one row from "
                                        "the other side, select it in a subquery that returns one row."))
            elif (op in _DUCK_NL or (pg_loop and not inner_indexed)) and product is not None \
                    and product >= BIG_PRODUCT_ROWS:
                cond = node.get("join_filter") or node.get("condition") or "a non-equality condition"
                out.append(_finding("GX005", "warn", measured, node,
                                    f"Row-by-row join over two large inputs (about {left:,} x {right:,} "
                                    f"comparisons) on {cond}.",
                                    "Add an equality on a key both sides share and keep the range as an extra "
                                    "condition (the same rows when every matching pair shares that key), or "
                                    "aggregate one side first."
                                    + (" On Postgres an index on the inner side's join column lets the loop look "
                                       "rows up instead of scanning." if engine_name == "postgres" else "")))
        if len(out) >= MAX_FINDINGS:
            break
    order = {"error": 0, "warn": 1, "info": 2}
    out.sort(key=lambda f: (order.get(f["severity"], 9), f["rule"], f["node"]["id"]))
    return out


def _related(rule: str, lint_rules: set[str]) -> dict[str, Any] | None:
    options = RELATED_LINT.get(rule) or ()
    if not options:
        return None
    hit = next((r for r in options if r in lint_rules), None)
    if hit is None and rule not in ("GX004", "GX005"):
        return None   # only name a lint rule that fired on this SQL, or the one that is about the same thing
    chosen = hit or options[0]
    return {"rule": chosen, "name": RULES.get(chosen, ""), "found_in_this_sql": hit is not None}


# -- the gate for EXPLAIN ANALYZE ----------------------------------------------------------------------------
def _analyze_refusal(settings: Settings, statement: Any, gate: dict[str, Any], estimate: Any, conn_name: str,
                     shield_blocks: list[str]) -> str | None:
    """Why EXPLAIN ANALYZE may not run (it executes the query), or None when gulliver_run could run this SQL
    right now. The same gates as core.run: block, rehearsal, approval, runtime."""
    store = _store(settings)
    budget = settings.budget
    if statement.kind != "read":
        return "the statement writes data; only a SELECT is ever analyzed"
    if gate["status"] == "block" or shield_blocks:
        return "the budget gate blocks this query: " + "; ".join(gate.get("blocks") or shield_blocks)
    rehearsal = store.latest_rehearsal(statement.sql_hash, conn_name)
    if gate.get("needs_rehearsal") and rehearsal is None:
        return "the query is big enough that gulliver_rehearse must run first"
    cost = estimate.cost_usd
    if rehearsal:
        if rehearsal.get("status") == "block":
            return "the last rehearsal predicted it is over budget"
        pred = rehearsal.get("prediction") or {}
        runtime = (pred.get("runtime_s") or {}).get("value")
        if runtime is not None and runtime > budget.max_runtime_s:
            return f"the rehearsal predicts {runtime:,.0f}s, over the runtime limit"
        predicted = (pred.get("cost_usd") or {}).get("value")
        cost = max([c for c in (cost, predicted) if c is not None], default=None)
    if cost is not None and cost > budget.max_query_usd:
        return f"cost {_fmt_usd(cost)} is over the per-query limit"
    if cost is not None and store.spent_today()["usd"] + cost > budget.day_usd:
        return "today's budget would be exceeded"
    if cost is not None and cost > budget.approval_over_usd \
            and store.find_approval(statement.sql_hash, conn_name, cost=cost) is None:
        return f"cost {_fmt_usd(cost)} needs a human approval first (gulliver_run returns the receipt to approve)"
    return None


def _work_mem(engine: Engine) -> int | None:
    if engine.name != "postgres":
        return None
    try:
        rows = engine._run("SELECT setting::bigint * 1024 FROM pg_settings WHERE name = 'work_mem'")  # type: ignore[attr-defined]
        return int(rows[0][0]) if rows else None
    except (EngineError, TypeError, ValueError, IndexError):
        return None


def _history(settings: Settings, conn_name: str, sql: str, dialect: str, days: float = 30.0) -> dict[str, Any]:
    """What this query shape cost in Gulliver's own receipts (the `receipts` source of gulliver_top)."""
    from . import workload

    try:
        history = workload.read_receipts(settings, conn_name, days)
        groups = workload.group_entries(history.entries, dialect)
        mine = workload.fingerprint(sql, dialect)
    except Exception:   # the history is an extra; never fail an explain over it
        return {"source": "receipts", "found": False}
    total_cost = sum(g.cost_usd or 0 for g in groups)
    total_runtime = sum(g.runtime_s or 0 for g in groups)
    for g in groups:
        if g.fingerprint == mine:
            out: dict[str, Any] = {"source": "receipts", "found": True, "window_days": days, "calls": g.calls,
                                   "cost_usd": round(g.cost_usd or 0.0, 6),
                                   "runtime_s": round(g.runtime_s or 0.0, 3)}
            if total_cost:
                out["cost_share_pct"] = round(100 * (g.cost_usd or 0) / total_cost, 1)
            elif total_runtime:
                out["runtime_share_pct"] = round(100 * (g.runtime_s or 0) / total_runtime, 1)
            return out
    return {"source": "receipts", "found": False, "window_days": days,
            "note": "This query shape has not run through gulliver_run in the window, so there is no observed cost "
                    "to price the candidates with. gulliver_top with indexes=true prices them over a whole "
                    "workload."}


# -- the tool ------------------------------------------------------------------------------------------------
def explain(settings: Settings, sql: str, connection: str | None = None, analyze: bool = False,
            indexes: bool = True) -> dict[str, Any]:
    try:
        return _explain(settings, sql, connection, analyze, indexes)
    except ConfigError as exc:
        return _error(str(exc))
    except EngineError as exc:
        if cancel.cancelled():   # the MCP client gave up: the engine was interrupted on purpose
            return _error(cancel.MESSAGE, "Call again when the plan is needed.")
        return _error(_scrubbed(settings, connection, sql, exc),
                      "The engine rejected the SQL. Fix it (check table and column names with gulliver_inspect) "
                      "and try again.")


def _explain(settings: Settings, sql: str, connection: str | None, analyze: bool, indexes: bool) -> dict[str, Any]:
    from . import runaway

    conn = settings.connection(connection)
    dialect = dialect_for(conn.engine)
    statement = classify(sql, dialect, policy_for(conn))
    result: dict[str, Any] = {"action": "explain", "connection": conn.name, "engine": conn.engine,
                              "sql": sql.strip(), "sql_hash": statement.sql_hash, "statement": statement.public(),
                              "executed": False}
    if statement.kind == "block" or statement.select is None:
        result.update(status="block", findings=[],
                      next_step=SYNTAX_ERROR_NEXT_STEP if statement.parse_error else statement.reason if statement.code
                      else "Send one SELECT (or CREATE/INSERT ... SELECT). " + statement.reason)
        return result
    store = _store(settings)
    notes: list[str] = []
    with _engine(settings, connection) as (_, engine):
        infos, table_notes = _table_infos(engine, statement)
        info_dicts = {k: v.as_dict(with_columns=True) for k, v in infos.items()}
        lint_found = lint(statement.select, dialect, {k: v.as_dict() for k, v in infos.items()})
        lint_found, shield = guard.check_query(settings, conn, statement, dialect, infos, lint_found)
        select_sql = statement.select.sql(dialect=dialect)
        raw: Any = None
        try:
            raw = engine.plan(select_sql)                    # the one EXPLAIN: plan and estimate both come from it
            estimate = engine.estimate_from_plan(raw)
        except PlanNotSupported as exc:
            notes.append(f"{exc} Plan findings need DuckDB or Postgres; lint and index candidates still apply.")
            estimate = engine.estimate(select_sql)
        gate = _gate(settings, engine, estimate, lint_found, store.spent_today()["usd"])
        if shield["blocks"]:
            gate.update(status="block", blocks=gate["blocks"] + shield["blocks"])
        result["plan_source"] = ("EXPLAIN (planner estimates; the query was not executed)" if raw is not None
                                 else "none (this engine's plan is not read)")
        analyzed = False
        if analyze:
            refusal = None if raw is not None else "this engine's plan is not read by Gulliver"
            refusal = refusal or _analyze_refusal(settings, statement, gate, estimate, conn.name, shield["blocks"])
            ask: dict[str, Any] = {"requested": True, "ran": False}
            if refusal is None:
                rid = store.new_id("explain")
                loop_guard = runaway.check(settings, engine, sql, connection=conn.name,
                                           sql_hash=statement.sql_hash, kind="explain", cost=estimate.cost_usd,
                                           bytes_=estimate.bytes, receipt_id=rid)
                if loop_guard["status"] != "ok":
                    refusal = "the runaway guard stopped it: " + loop_guard["next_step"]
                else:
                    result["receipt_id"] = rid
                    import time

                    start = time.perf_counter()
                    raw = engine.plan(select_sql, analyze=True,
                                      timeout_s=min(settings.budget.max_runtime_s, ANALYZE_TIMEOUT_CAP))
                    elapsed = time.perf_counter() - start
                    paid = engine.cost_for(estimate.bytes, elapsed)
                    store.record_spend({"kind": "explain", "connection": conn.name, "engine": conn.engine,
                                        "sql_hash": statement.sql_hash, "cost_usd": paid, "bytes": estimate.bytes,
                                        "elapsed_s": round(elapsed, 4), **loop_guard["ledger"]})
                    analyzed = True
                    ask.update(ran=True, elapsed_s=round(elapsed, 4), cost_usd=paid)
                    result.update(executed=True, plan_source="EXPLAIN ANALYZE (the query was executed inside the "
                                                             "budget; no rows were returned)")
            if refusal is not None:
                ask["reason"] = ("Not executed: " + refusal + ". The findings below come from the planner's "
                                 "estimates.")
            result["analyze"] = ask
        nodes = normalize(engine.name, raw) if raw is not None else []
        masked = guard.mask_plan_text(settings, conn, list(walk(nodes)), _PLAN_TEXT)
        if masked:
            kinds = len(masked)   # a count only: the category names come out of the secret scan
            notes.append(f"Secret-shaped text in the plan ({kinds} kind{'s' if kinds != 1 else ''}) was masked by "
                         "the result policy.")
        found = findings_from_plan(nodes, engine.name, info_dicts, analyzed,
                                   _work_mem(engine) if nodes and not analyzed else None)
        lint_rules = {f.rule for f in lint_found}
        for f in found:
            related = _related(f["rule"], lint_rules)
            if related:
                f["related_lint"] = related
        advice: dict[str, Any] | None = None
        if indexes:
            advice = indexadvisor.advise(engine, select_sql, dialect, info_dicts)
    if advice is not None:
        advice["history"] = _history(settings, conn.name, sql, dialect)
        for cand in advice["candidates"]:
            cand["priced"] = ({"calls": advice["history"]["calls"], "cost_usd": advice["history"]["cost_usd"],
                               "runtime_s": advice["history"]["runtime_s"],
                               "basis": "what this query shape cost in the receipts window: the most the index "
                                        "can save on it, not a prediction"}
                              if advice["history"].get("found") else
                              {"basis": "no observed cost for this query shape yet"})
            for f in found:   # the index that answers a scan finding goes into its next step
                if f["rule"] == "GX001" and cand.get("ddl") and f["node"].get("table", "").lower().split(".")[-1] \
                        == cand["table"].lower().split(".")[-1] and "Suggested" not in f["next_step"]:
                    f["next_step"] += f" Suggested ({cand['evidence']}): {cand['ddl']}"
        result["indexes"] = advice
    flat, omitted = compact(nodes)
    worst = {f["severity"] for f in found}
    if gate["status"] == "block":
        status = "block"
        next_step = "Do not run this. Fix: " + "; ".join(gate["blocks"]) + "."
        if found:
            next_step += f" The plan shows why: {found[0]['message']} {found[0]['next_step']}"
    elif found and ({"error", "warn"} & worst):
        status = "warn"
        next_step = f"{found[0]['rule']} {found[0]['name']}: {found[0]['next_step']}"
        if len(found) > 1:
            next_step += f" ({len(found) - 1} more in findings.)"
    else:
        status = "warn" if gate["status"] == "warn" else "ok"
        if raw is None:
            next_step = "No plan to read on this engine. Use the lint findings and the estimate; then gulliver_preflight."
        elif found:
            next_step = f"Only notes: {found[0]['message']} Call gulliver_preflight, then gulliver_run."
        else:
            next_step = ("The plan shows no scan, sort or join problem. Call gulliver_preflight, then gulliver_run "
                         "with the same SQL.")
    if not analyze and raw is not None and status != "block":
        next_step += (" Estimates only: analyze=true measures real row counts and spills by running the query "
                      "inside the budget.")
    result.update(status=status, estimate=estimate.as_dict(), lint=[f.as_dict() for f in lint_found], gate=gate,
                  findings=found, plan=flat, next_step=next_step)
    if omitted:
        result["plan_nodes_omitted"] = omitted
    if table_notes or notes:
        result["notes"] = table_notes + notes
    store.save_receipt(result)
    return result


def render_text(result: dict[str, Any]) -> str:
    if result.get("status") == "error" or "findings" not in result:
        return f"{result.get('status')}: {result.get('error') or result.get('next_step', '')}"
    lines = [f"{result.get('plan_source', '')}"]
    for f in result["findings"]:
        node = f["node"]
        lines.append(f"{f['severity']:5} {f['rule']} {f['name']} [{f['evidence']}] at node {node['id']} {node['op']}"
                     + (f" on {node['table']}" if node.get("table") else ""))
        lines.append(f"      {f['message']}")
        if f.get("related_lint"):
            lines.append(f"      related lint: {f['related_lint']['rule']} {f['related_lint']['name']}")
        lines.append(f"      fix: {f['next_step']}")
    if not result["findings"]:
        lines.append("No plan findings.")
    for cand in (result.get("indexes") or {}).get("candidates") or []:
        lines.append(f"index ({cand['evidence']}): {cand.get('ddl') or ', '.join(cand['columns'])}"
                     f"  -- {'; '.join(cand['reasons'])}")
    for note in (result.get("indexes") or {}).get("notes") or []:
        lines.append(f"note: {note}")
    reason = (result.get("analyze") or {}).get("reason")
    if reason:
        lines.append(reason)
    lines.append(f"\nnext: {result.get('next_step', '')}")
    return "\n".join(lines)
