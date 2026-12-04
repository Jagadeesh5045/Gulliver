"""gulliver_explain: the plan as findings, EXPLAIN ANALYZE only inside the gate, and the index advisor."""
import json
from dataclasses import replace

import duckdb
import pytest

from gulliver import indexadvisor, plan
from gulliver.cli import main
from gulliver.config import Connection
from gulliver.engines.postgres import PostgresEngine

# -- Postgres plans in the shape of EXPLAIN (FORMAT JSON) / (ANALYZE, BUFFERS, FORMAT JSON) -----------------------
PG_SEQ_SCAN = [{"Plan": {
    "Node Type": "Seq Scan", "Relation Name": "orders", "Schema": "public", "Alias": "orders",
    "Startup Cost": 0.0, "Total Cost": 25480.0, "Plan Rows": 120, "Plan Width": 64,
    "Filter": "(customer_id = 42)"}}]

PG_ANALYZED = [{"Plan": {
    "Node Type": "Sort", "Startup Cost": 90000.0, "Total Cost": 95000.0, "Plan Rows": 2000000, "Plan Width": 48,
    "Actual Rows": 1900000, "Actual Loops": 1, "Sort Key": ["o.created_at"], "Sort Method": "external merge",
    "Sort Space Used": 104320, "Sort Space Type": "Disk",
    "Plans": [{
        "Node Type": "Hash Join", "Parent Relationship": "Outer", "Join Type": "Inner",
        "Plan Rows": 2000000, "Plan Width": 48, "Actual Rows": 1900000, "Actual Loops": 1,
        "Hash Cond": "(o.customer_id = c.id)",
        "Plans": [
            {"Node Type": "Seq Scan", "Parent Relationship": "Outer", "Relation Name": "orders", "Schema": "public",
             "Plan Rows": 500, "Plan Width": 40, "Actual Rows": 1900000, "Actual Loops": 1,
             "Filter": "(status = 'open'::text)", "Rows Removed by Filter": 100000},
            {"Node Type": "Hash", "Parent Relationship": "Inner", "Plan Rows": 50000, "Plan Width": 8,
             "Actual Rows": 50000, "Actual Loops": 1, "Hash Batches": 1,
             "Plans": [{"Node Type": "Seq Scan", "Parent Relationship": "Outer", "Relation Name": "customers",
                        "Schema": "public", "Plan Rows": 50000, "Plan Width": 8, "Actual Rows": 50000,
                        "Actual Loops": 1}]},
        ]}]}}]

PG_NESTED_LOOPS = [{"Plan": {
    "Node Type": "Nested Loop", "Join Type": "Inner", "Plan Rows": 900000000, "Plan Width": 16,
    "Join Filter": "(a.ts < b.ts)",
    "Plans": [
        {"Node Type": "Seq Scan", "Relation Name": "a", "Schema": "public", "Plan Rows": 30000, "Plan Width": 8},
        {"Node Type": "Materialize", "Plan Rows": 90000, "Plan Width": 8,
         "Plans": [{"Node Type": "Seq Scan", "Relation Name": "b", "Schema": "public", "Plan Rows": 90000,
                    "Plan Width": 8}]},
    ]}}]

PG_CROSS = [{"Plan": {
    "Node Type": "Nested Loop", "Join Type": "Inner", "Plan Rows": 2700000000, "Plan Width": 16,
    "Plans": [
        {"Node Type": "Seq Scan", "Relation Name": "a", "Schema": "public", "Plan Rows": 30000, "Plan Width": 8},
        {"Node Type": "Seq Scan", "Relation Name": "b", "Schema": "public", "Plan Rows": 90000, "Plan Width": 8},
    ]}}]

PG_INDEXED_LOOP = [{"Plan": {
    "Node Type": "Nested Loop", "Join Type": "Inner", "Plan Rows": 30000, "Plan Width": 16,
    "Plans": [
        {"Node Type": "Seq Scan", "Relation Name": "a", "Schema": "public", "Plan Rows": 30000, "Plan Width": 8},
        {"Node Type": "Index Scan", "Relation Name": "b", "Schema": "public", "Index Name": "b_pkey",
         "Index Cond": "(id = a.b_id)", "Plan Rows": 1, "Plan Width": 8},
    ]}}]


def rules(found):
    return [f["rule"] for f in found]


def pg_findings(doc, infos=None, analyzed=False, work_mem=None):
    return plan.findings_from_plan(plan.normalize("postgres", doc), "postgres", infos, analyzed, work_mem)


def test_seq_scan_on_a_big_table_with_a_selective_filter():
    found = pg_findings(PG_SEQ_SCAN, {"orders": {"rows": 5_000_000}})
    assert rules(found) == ["GP001"]
    f = found[0]
    assert f["node"]["op"] == "Seq Scan" and f["node"]["table"] == "orders" and f["evidence"] == "estimated"
    assert "index" in f["next_step"]
    assert pg_findings(PG_SEQ_SCAN, {"orders": {"rows": 900}}) == []         # small table: scanning is fine


def test_analyzed_plan_reports_spill_and_misestimate_as_measured():
    found = pg_findings(PG_ANALYZED, analyzed=True)
    by_rule = {f["rule"]: f for f in found}
    assert set(by_rule) == {"GP002", "GP003"}
    assert by_rule["GP002"]["evidence"] == "measured" and "104,320 kB" in by_rule["GP002"]["message"]
    mis = by_rule["GP003"]
    assert mis["node"]["table"] == "orders" and mis["estimated_rows"] == 500 and mis["actual_rows"] == 1_900_000
    assert "ANALYZE" in mis["next_step"]


def test_estimated_sort_over_work_mem_is_only_info():
    doc = [{"Plan": {"Node Type": "Sort", "Plan Rows": 3_000_000, "Plan Width": 100, "Sort Key": ["x"],
                     "Plans": [{"Node Type": "Seq Scan", "Relation Name": "t", "Plan Rows": 3_000_000,
                                "Plan Width": 100}]}}]
    found = pg_findings(doc, work_mem=4 * 1024 * 1024)
    assert [(f["rule"], f["severity"], f["evidence"]) for f in found] == [("GP002", "info", "estimated")]
    assert pg_findings(doc, work_mem=1024**3) == []


def test_nested_loop_cross_join_and_indexed_loop():
    loop = pg_findings(PG_NESTED_LOOPS)
    assert rules(loop) == ["GP005"] and "a.ts < b.ts" in loop[0]["message"]
    cross = pg_findings(PG_CROSS)
    assert rules(cross) == ["GP004"] and cross[0]["severity"] == "error"
    assert pg_findings(PG_INDEXED_LOOP) == []           # the inner side is an index lookup: a healthy plan


def test_plan_output_is_bounded():
    wide = {"Node Type": "Append", "Plan Rows": 1, "Plan Width": 1,
            "Plans": [{"Node Type": "Seq Scan", "Relation Name": f"t{i}", "Plan Rows": 1, "Plan Width": 1}
                      for i in range(1000)]}
    nodes, omitted = plan.compact(plan.normalize("postgres", [{"Plan": wide}]))
    assert len(nodes) == plan.MAX_PLAN_NODES and omitted == 1001 - plan.MAX_PLAN_NODES


# -- DuckDB, for real ---------------------------------------------------------------------------------------
def test_explain_does_not_execute_by_default(settings):
    out = plan.explain(settings, "SELECT * FROM events e JOIN users u ON e.user_id < u.user_id")
    assert out["status"] in ("ok", "warn") and out["executed"] is False
    assert "analyze" not in out and "not executed" in out["plan_source"]
    found = {f["rule"]: f for f in out["findings"]}
    assert "GP005" in found
    assert found["GP005"]["related_lint"]["rule"] == "GV008"
    assert found["GP005"]["evidence"] == "estimated" and found["GP005"]["node"]["id"]
    assert out["plan"] and len(out["plan"]) <= plan.MAX_PLAN_NODES
    assert out["estimate"]["source"].startswith("duckdb")
    assert out["receipt_id"] and out["next_step"]


def test_explain_cross_join_is_gp004(settings):
    out = plan.explain(settings, "SELECT count(*) FROM events, users")
    f = next(f for f in out["findings"] if f["rule"] == "GP004")
    assert f["severity"] == "error" and f["related_lint"] == {"rule": "GV003", "name": "cartesian-join",
                                                              "found_in_this_sql": True}


def test_analyze_runs_inside_the_gate_and_says_so(settings):
    out = plan.explain(settings, "SELECT count(*) FROM events WHERE amount > 400", analyze=True)
    assert out["executed"] is True and out["analyze"]["ran"] is True
    assert "EXPLAIN ANALYZE" in out["plan_source"]
    assert any("actual_rows" in n for n in out["plan"])
    assert "preview" not in out and "rows" not in out          # a plan, never the data


def test_analyze_is_refused_when_run_would_be_refused(settings):
    tight = replace(settings, budget=replace(settings.budget, rehearse_over_bytes=1))
    out = plan.explain(tight, "SELECT event_type, sum(amount) FROM events GROUP BY 1", analyze=True)
    assert out["executed"] is False and out["analyze"]["ran"] is False
    assert "rehearse" in out["analyze"]["reason"]
    assert out["plan"] and all("actual_rows" not in n for n in out["plan"])
    assert "not executed" in out["plan_source"] or "estimates" in out["plan_source"]


def test_analyze_never_runs_a_write_or_blocked_sql(settings):
    out = plan.explain(settings, "DROP TABLE events", analyze=True)
    assert out["status"] == "block" and not out.get("executed")
    out = plan.explain(settings, "CREATE TABLE x AS SELECT * FROM events", analyze=True)
    assert not out.get("executed")
    con = duckdb.connect(settings.connection().params["path"], read_only=True)
    assert con.execute("select count(*) from duckdb_tables() where table_name = 'x'").fetchone()[0] == 0
    con.close()


def test_explain_cli_json_and_text(demo_db, state, capsys):
    assert main(["--dsn", demo_db, "explain", "SELECT count(*) FROM events, users", "--json"]) == 2   # block
    out = json.loads(capsys.readouterr().out)
    assert out["action"] == "explain" and "GP004" in rules(out["findings"])
    sql = "SELECT count(*) FROM events e JOIN users u ON e.user_id < u.user_id"
    assert main(["--dsn", demo_db, "explain", sql]) == 0
    text = capsys.readouterr().out
    assert "GP005" in text and "not executed" in text


def test_engine_without_plan_support_says_so(settings, monkeypatch):
    from gulliver.engines.base import PlanNotSupported
    from gulliver.engines.duckdb_engine import DuckDBEngine

    def no_plan(self, sql, analyze=False, timeout_s=None):
        raise PlanNotSupported("Query plans are read on DuckDB and Postgres only.")

    monkeypatch.setattr(DuckDBEngine, "plan", no_plan)
    out = plan.explain(settings, "SELECT count(*) FROM events")
    assert out["findings"] == [] and "DuckDB and Postgres" in json.dumps(out)


# -- index advisor ----------------------------------------------------------------------------------------------
BIG = {"orders": {"rows": 5_000_000, "columns": [{"name": c} for c in ("id", "customer_id", "status", "created_at")]},
       "customers": {"rows": 400_000, "columns": [{"name": c} for c in ("id", "country")]}}


def test_candidates_put_equality_before_range():
    out = indexadvisor.candidates(
        "SELECT id FROM orders WHERE created_at >= '2026-01-01' AND customer_id = 42 AND status = 'open'",
        "postgres", BIG)
    cand = out["candidates"][0]
    assert cand["columns"] == ["customer_id", "status", "created_at"] and cand["evidence"] == "heuristic"
    assert cand["ddl"] == "CREATE INDEX idx_orders_customer_id_status_created_at ON orders (customer_id, status, created_at)"


def test_candidates_from_join_and_order_columns():
    out = indexadvisor.candidates(
        "SELECT o.id FROM orders o JOIN customers c ON c.id = o.customer_id WHERE c.country = 'NL' "
        "ORDER BY o.created_at LIMIT 10", "postgres", BIG)
    by_table = {c["table"]: c["columns"] for c in out["candidates"]}
    assert by_table["orders"] == ["customer_id", "created_at"]
    assert by_table["customers"][0] == "country"


def test_small_tables_existing_indexes_and_wrapped_columns():
    small = {"orders": {**BIG["orders"], "rows": 500}}
    out = indexadvisor.candidates("SELECT id FROM orders WHERE customer_id = 1", "postgres", small)
    assert out["candidates"] == [] and "too small" in out["notes"][0]
    out = indexadvisor.candidates("SELECT id FROM orders WHERE customer_id = 1", "postgres", BIG,
                                  {"orders": [["customer_id", "created_at"]]})
    assert out["candidates"] == [] and "already has an index" in out["notes"][0]
    out = indexadvisor.candidates("SELECT id FROM orders WHERE lower(status) = 'open'", "postgres", BIG)
    assert out["candidates"] == [] and "GV005" in out["notes"][0]


def test_hostile_identifiers_are_quoted_in_the_ddl():
    out = indexadvisor.candidates('SELECT 1 FROM orders WHERE "x); DROP TABLE orders; --" = 1', "postgres",
                                  {"orders": {"rows": 5_000_000}})
    ddl = out["candidates"][0]["ddl"]
    assert '("x); DROP TABLE orders; --")' in ddl and ddl.count(";") == 2     # inside the quoted name only


def test_snowflake_and_bigquery_get_clustering_not_create_index():
    for dialect in ("snowflake", "bigquery"):
        cand = indexadvisor.candidates("SELECT id FROM orders WHERE customer_id = 1", dialect, BIG)["candidates"][0]
        assert cand["kind"] == "clustering" and "CREATE INDEX" not in cand.get("ddl", "")


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.description = None
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.log.append((sql, params))
        self.description = [("x",)]
        if "pg_extension" in sql:
            self.rows = [(1,)] if self.conn.hypopg else []
        elif sql.startswith("SELECT hypopg_reset"):
            self.conn.hypothetical = None
            self.rows = [(None,)]
        elif "hypopg_create_index" in sql:
            assert "%s" in sql and isinstance(params, list)       # the DDL is a bound parameter
            self.conn.hypothetical = params[0]
            self.rows = [("<13371>btree_orders_customer_id",)]
        elif sql.startswith("EXPLAIN"):
            assert "ANALYZE" not in sql
            if self.conn.hypothetical and self.conn.planner_uses_it:
                doc = [{"Plan": {"Node Type": "Index Scan", "Index Name": "<13371>btree_orders_customer_id",
                                 "Relation Name": "orders", "Total Cost": 8.5, "Plan Rows": 120, "Plan Width": 64}}]
            else:
                doc = PG_SEQ_SCAN
            self.rows = [(doc,)]
        else:
            self.rows = []

    def fetchall(self):
        return self.rows


class FakePg:
    def __init__(self, hypopg=True, planner_uses_it=True):
        self.hypopg, self.planner_uses_it = hypopg, planner_uses_it
        self.hypothetical = None
        self.log = []

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        pass


def fake_engine(**kwargs):
    conn = FakePg(**kwargs)
    return PostgresEngine(Connection("pg", "postgres", {"dsn": "postgresql://x"}), _conn=conn), conn


SQL = "SELECT id FROM orders WHERE customer_id = 42"


def test_hypopg_confirms_a_candidate_the_planner_uses():
    engine, conn = fake_engine()
    out = indexadvisor.advise(engine, SQL, "postgres", BIG)
    cand = out["candidates"][0]
    assert out["evidence"] == "hypopg" and cand["evidence"] == "confirmed" and cand["used_by_plan"] is True
    assert cand["planner_cost_before"] == 25480.0 and cand["planner_cost_after"] == 8.5
    assert cand["planner_cost_saved_pct"] > 99
    statements = [sql for sql, _ in conn.log]
    assert statements[-1] == "SELECT hypopg_reset()" and conn.hypothetical is None     # nothing is left behind
    assert not any(sql.upper().startswith("CREATE") for sql in statements)             # no real index, ever


def test_hypopg_says_not_confirmed_when_the_planner_ignores_it():
    engine, _ = fake_engine(planner_uses_it=False)
    cand = indexadvisor.advise(engine, SQL, "postgres", BIG)["candidates"][0]
    assert cand["evidence"] == "not_confirmed" and cand["used_by_plan"] is False


def test_without_hypopg_the_label_stays_heuristic():
    engine, conn = fake_engine(hypopg=False)
    out = indexadvisor.advise(engine, SQL, "postgres", BIG)
    assert out["evidence"] == "heuristic" and out["candidates"][0]["evidence"] == "heuristic"
    assert any("hypopg" in n for n in out["notes"])
    assert not any("hypopg_create_index" in sql for sql, _ in conn.log)


def test_workload_candidates_are_priced_from_history():
    engine, _ = fake_engine()
    items = [{"rank": 1, "sql": SQL, "calls": 900, "cost_usd": 12.0, "runtime_s": 300.0, "share_pct": 60.0,
              "tables": BIG},
             {"rank": 2, "sql": "SELECT status FROM orders WHERE customer_id = 7", "calls": 100, "cost_usd": 4.0,
              "runtime_s": 50.0, "share_pct": 20.0, "tables": BIG}]
    out = indexadvisor.for_workload(items, "postgres", engine, "cost", month_factor=30 / 7)
    cand = out["candidates"][0]
    assert cand["helps"] == [1, 2] and cand["evidence"] == "confirmed"
    priced = cand["priced"]
    assert priced["calls"] == 1000 and priced["workload_share_pct"] == 80.0
    assert priced["observed_cost_usd"] == 16.0 and priced["cost_per_month_usd"] == round(16.0 * 30 / 7, 2)
    assert "upper bound" in priced["basis"] and "heuristic" in priced["planner_saving_accuracy"]


def test_top_indexes_from_a_history_file(settings, tmp_path):
    from gulliver import workload

    history = tmp_path / "history.jsonl"
    rows = [{"query": f"SELECT event_id FROM events WHERE user_id = {i}", "calls": 50, "runtime_s": 4.0}
            for i in range(5)]
    rows.append({"query": "SELECT count(*) FROM users", "calls": 5, "runtime_s": 1.0})
    history.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    plain = workload.top(settings, source="file", path=str(history))
    assert "indexes" not in plain
    out = workload.top(settings, source="file", path=str(history), indexes=True)
    cand = out["indexes"]["candidates"][0]
    assert cand["table"] == "events" and cand["columns"] == ["user_id"] and cand["evidence"] == "heuristic"
    assert cand["helps"] == [1] and cand["priced"]["calls"] == 250
    assert cand["priced"]["workload_share_pct"] == pytest.approx(95.2, abs=0.1)
    assert "Index candidates" in workload.render_text(out)


def test_explain_prices_candidates_from_this_querys_history(settings):
    from gulliver import core

    sql = "SELECT event_id FROM events WHERE user_id = 17"
    first = plan.explain(settings, sql)
    assert first["indexes"]["history"]["found"] is False
    core.run(settings, sql)
    core.run(settings, "SELECT event_id FROM events WHERE user_id = 99")      # same shape, other literal
    again = plan.explain(settings, sql)
    assert again["indexes"]["history"]["found"] is True and again["indexes"]["history"]["calls"] == 2
    cand = again["indexes"]["candidates"][0]
    assert cand["columns"] == ["user_id"] and cand["evidence"] == "heuristic" and cand["priced"]["calls"] == 2
