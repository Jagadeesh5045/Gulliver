"""Regression tests for the audited bugs: slow scans, credential files, diff, table names, MCP strictness."""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest
import sqlglot

from gulliver import cancel, core, features, guard, mcp_http, mcp_native, workload
from gulliver.cli import main
from gulliver.config import Connection, load_settings
from gulliver.engines.bigquery import BigQueryEngine
from gulliver.engines.postgres import PostgresEngine
from gulliver.engines.snowflake import SnowflakeEngine
from gulliver.identifiers import parse_table_ref, table_sql
from gulliver.lint import RULES
from gulliver.mcp_server import build_server, export_tools
from gulliver.security import SecurityPolicy, check_path
from gulliver.sqlsafety import classify

ROOT = Path(__file__).resolve().parents[1]


# -- 2. long cells are scanned in linear time ----------------------------------------------------------------
@pytest.mark.parametrize("cell", [
    "a" * 200_000,
    "a." * 100_000,
    "eyJaaaaaaaa-" * 16_000,
    "sk-" * 60_000,
    "a://b" * 40_000,
])
def test_secret_scan_is_fast_on_long_cells(cell):
    start = time.perf_counter()
    for _, rx in guard.SECRET_SHAPES:
        rx.search(cell)
    guard._mask_secrets_in_text(cell, "mask", b"")
    assert time.perf_counter() - start < 10   # was 30 s and more; now well under a second


def test_long_cell_run_is_fast_and_still_masks(settings):
    start = time.perf_counter()
    r = core.run(settings, "select repeat('a', 200000) || ' postgresql://admin:hunter2secret@db.internal/prod' as note")
    assert time.perf_counter() - start < 20
    assert r["status"] in ("ok", "warn") and r["cells_truncated"] == 1
    url = "postgresql://admin:hunter2secret@db.internal/prod"
    masked, found = guard._mask_secrets_in_text("x" * 50_000 + " " + url + " tail", "mask", b"")
    assert found == ["credential_url"] and "hunter2secret" not in masked


# -- 3. wide SELECTs ---------------------------------------------------------------------------------------
def test_output_columns_is_linear_for_wide_selects():
    names = [f"c{i}" for i in range(1500)]
    tree = sqlglot.parse_one("select " + ", ".join(names) + " from t", read="duckdb")
    start = time.perf_counter()
    out = guard.output_columns(tree, "duckdb")
    assert time.perf_counter() - start < 15   # was more than a minute
    assert [o["column"] for o in out] == names
    assert out[7] == {"column": "c7", "sources": ["t.c7"], "direct": True}


def test_wide_select_lint_cli_is_fast(state, capsys):
    sql = "select " + ", ".join(f"c{i}" for i in range(1000)) + " from events"
    start = time.perf_counter()
    assert main(["--json", "lint", sql]) == 0
    assert time.perf_counter() - start < 15
    assert json.loads(capsys.readouterr().out)["status"] in ("ok", "warn")


# -- 4. the config file and credential files cannot be read through DuckDB ------------------------------------
@pytest.fixture
def secret_project(tmp_path, state, monkeypatch):
    db = tmp_path / "t.duckdb"
    duckdb.connect(str(db)).execute("create table t as select 1 as id").close()
    password = "Sup3r" + "Secret" + "Value"
    (tmp_path / "gulliver.toml").write_text(
        f'[connections.default]\nengine = "duckdb"\npath = "{db.as_posix()}"\n'
        f'[connections.sf]\nengine = "snowflake"\naccount = "a"\nuser = "u"\npassword = "{password}"\n',
        encoding="utf-8")
    (tmp_path / "prod.env").write_text(f"DB_PASSWORD={password}\n", encoding="utf-8")
    (tmp_path / "data.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    return load_settings(), password


@pytest.mark.parametrize("sql", [
    "select * from read_csv('gulliver.toml', header=false, sep='|', columns={'l': 'varchar'})",
    "select * from read_csv('./sub/../gulliver.toml')",
    "select * from read_csv('GULLIVER.TOML')",
    "select * from read_csv('gulliver.tom?')",
    "select * from read_csv('*.toml')",
    "select * from read_csv(['data.csv', 'gulliver.toml'])",
    "select * from read_csv_auto('prod.env')",
    "select * from read_json('prod.env')",
    "select * from read_parquet('sub/../prod.env')",
    "select content from read_text('gulliver.toml')",
    "select * from read_blob('prod.env')",
])
def test_credential_files_are_refused(secret_project, sql):
    settings, password = secret_project
    r = core.run(settings, sql)
    assert r["status"] == "block", r
    assert r["statement"]["code"] == "GS004"
    assert password not in json.dumps(r)


def test_data_files_next_to_the_config_still_read(secret_project):
    settings, _ = secret_project
    r = core.run(settings, "select * from read_csv('data.csv')")
    assert r["status"] in ("ok", "warn") and r["actual"]["rows"] == 1


def test_config_under_another_name_and_offline_names(tmp_path, state, monkeypatch):
    other = tmp_path / "settings.txt"
    other.write_text('[connections.default]\nengine = "duckdb"\npath = ":memory:"\n', encoding="utf-8")
    load_settings(config_path=str(other))
    policy = SecurityPolicy(allowed_paths=(str(tmp_path),), base_dir=str(tmp_path))
    hit = check_path("settings.txt", policy)
    assert hit is not None and hit.code == "GS004" and "config file" in hit.reason
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")
    assert check_path("notes.txt", policy) is None
    # offline lint has no folder list: the name alone is enough
    assert classify("select * from read_csv('conf/gulliver.toml')", "duckdb").kind == "block"
    assert classify("select * from read_csv('conf/orders.csv')", "duckdb").kind == "read"


# -- 5. diff: column sets and types -------------------------------------------------------------------------
def test_diff_extra_column_is_not_identical(settings):
    r = features.diff(settings, "select 1 as id, 2 as v, 3 as extra", "select 1 as id, 2 as v", key=["id"])
    assert r["status"] == "warn" and r["identical"] is False
    assert r["column_differences"] == {"only_in_left": ["extra"], "only_in_right": []}
    assert r["shared_columns_identical"] is True and "extra" in r["next_step"]
    # the caller picked the columns: comparing only those is what was asked
    r = features.diff(settings, "select 1 as id, 2 as v, 3 as extra", "select 1 as id, 2 as v", key=["id"],
                      columns=["v"])
    assert r["status"] == "ok" and r["identical"] is True


def test_diff_notes_type_differences(settings):
    r = features.diff(settings, "select 1 as id, 1 as v, true as b", "select 1 as id, '1' as v, 'true' as b",
                      key=["id"])
    assert r["status"] == "warn"
    assert {d["column"]: (d["left"], d["right"]) for d in r["type_differences"]} == {
        "v": ("INTEGER", "VARCHAR"), "b": ("BOOLEAN", "VARCHAR")}
    assert any("compared as text" in n for n in r["notes"]) and "types differ" in r["next_step"]
    same = features.diff(settings, "select 1 as id, 1 as v", "select 1 as id, 1 as v", key=["id"])
    assert same["status"] == "ok" and same["identical"] is True and "type_differences" not in same


# -- 6 and 10. table names ----------------------------------------------------------------------------------
@pytest.fixture
def odd_db(tmp_path, state):
    db = tmp_path / "odd.duckdb"
    con = duckdb.connect(str(db))
    con.execute('create table events as select range as id from range(10)')
    con.execute('create table "my table" as select range as id from range(500)')
    con.execute('create table "order" as select range as id from range(7)')
    con.execute("create schema s2")
    con.execute("create table s2.events as select range as id from range(77)")
    con.execute('create view v as select id, id * 2 as total from "my table"')
    con.close()
    return load_settings(dsn=str(db))


@pytest.mark.parametrize("name,rows", [('"my table"', 500), ("my table", 500), ("order", 7), ('"order"', 7),
                                       ("events", 10), ("main.events", 10), ("s2.events", 77), ('"Events"', 10)])
def test_inspect_names_that_need_quoting(odd_db, name, rows):
    r = core.inspect(odd_db, table=name)
    assert r["status"] == "ok" and r["table"]["rows"] == rows


def test_inspect_view(odd_db):
    r = core.inspect(odd_db, table="v")
    assert r["status"] == "ok" and r["table"]["kind"] == "view"
    assert [c["name"] for c in r["table"]["columns"]] == ["id", "total"]


@pytest.mark.parametrize("name", ["events x", "events;drop", '"events;drop"', '"events x"', 'ev"ents',
                                  "events where 1=1", "events, v", "events -- x\n;drop", "(" * 2000 + "x"])
def test_inspect_refuses_garbage_names(odd_db, name):
    r = core.inspect(odd_db, table=name)
    assert r["status"] == "error" and "not found" in r["error"]


@pytest.mark.parametrize("name", ['"my table"', "my table", "order", "v"])
def test_check_and_diff_with_names_that_need_quoting(odd_db, name):
    r = features.check(odd_db, name, unique=["id"])
    assert r["status"] == "ok", r
    d = features.diff(odd_db, name, name, key=["id"])
    assert d["status"] == "ok" and d["identical"] is True


def test_check_history_key_is_unchanged_for_plain_names(odd_db):
    first = features.check(odd_db, "events", max_change_pct=50)
    second = features.check(odd_db, "events", max_change_pct=50)
    assert first["status"] == second["status"] == "ok"
    assert any(o.get("previous_rows") == 10 or o.get("previous") == 10 for o in second["checks"]) or \
        "10" in json.dumps(second["checks"])


def test_table_ref_parsing_per_dialect():
    for dialect in ("duckdb", "postgres", "snowflake", "bigquery"):
        assert parse_table_ref("events x", dialect).parts() == (None, None, "events x")
        for bad in ("events;drop", 'ev"ents', "events where 1=1", "a, b", "", "x" * 1001):
            assert parse_table_ref(bad, dialect) is None, (dialect, bad)
        assert table_sql("select 1", dialect) is None and table_sql("(select 1)", dialect) is None
    assert parse_table_ref("Sales.Orders", "postgres").parts("lower") == (None, "sales", "orders")
    assert parse_table_ref('"Sales"."Orders"', "postgres").parts("lower") == (None, "Sales", "Orders")
    assert parse_table_ref("sales.orders", "snowflake").parts("upper") == (None, "SALES", "ORDERS")
    assert parse_table_ref('db.sales."my orders"', "snowflake").parts("upper") == ("DB", "SALES", "my orders")
    assert parse_table_ref("`my-proj.ds.tbl`", "bigquery").parts() == ("my-proj", "ds", "tbl")
    assert table_sql("Orders", "postgres") == '"orders"'
    assert table_sql('"Orders"', "postgres") == '"Orders"'
    assert table_sql("my table", "postgres") == '"my table"'
    assert table_sql("order", "snowflake") == '"ORDER"'
    assert table_sql("sales.orders", "snowflake") == '"SALES"."ORDERS"'
    assert table_sql("my table", "bigquery") == "`my table`"
    assert table_sql("ds.tbl", "bigquery") == "`ds`.`tbl`"
    assert table_sql('we"ird', "duckdb") is None


class _Recorder:
    """An engine whose metadata query is recorded instead of sent."""

    def __init__(self):
        self.calls: list[tuple[str, list]] = []

    def run(self, sql, params=None):
        self.calls.append((sql, list(params or [])))
        return []


def test_postgres_and_snowflake_lookups_fold_and_refuse(monkeypatch):
    rec = _Recorder()
    pg = PostgresEngine.__new__(PostgresEngine)
    monkeypatch.setattr(pg, "_run", rec.run, raising=False)
    assert pg.table_info("Orders") is None and rec.calls[-1][1] == ["orders", "public"]
    assert pg.table_info('"My Orders"') is None and rec.calls[-1][1] == ["My Orders", "public"]
    assert pg.table_info("my orders") is None and rec.calls[-1][1] == ["my orders", "public"]
    assert pg.table_info('Sales."Orders"') is None and rec.calls[-1][1] == ["Orders", "sales"]
    seen = len(rec.calls)
    for bad in ("orders;drop", 'or"ders', "orders where 1=1"):
        assert pg.table_info(bad) is None
    assert len(rec.calls) == seen   # no query at all for a name that is not a table name

    rec = _Recorder()
    sf = SnowflakeEngine(Connection("sf", "snowflake", {}), _conn=object())
    monkeypatch.setattr(sf, "_run", rec.run)
    assert sf.table_info("sales.orders") is None and rec.calls[-1][1] == ["ORDERS", "SALES"]
    assert sf.table_info('"my orders"') is None and rec.calls[-1][1] == ["my orders"]
    seen = len(rec.calls)
    assert sf.table_info("orders;drop") is None and sf.table_info('or"ders') is None
    assert len(rec.calls) == seen


def test_bigquery_lookup_strips_backticks_and_refuses_garbage():
    asked: list[str] = []

    def get_table(name):
        asked.append(name)
        return SimpleNamespace(num_rows=1, num_bytes=2, schema=[], table_type="TABLE")

    eng = BigQueryEngine(Connection("bq", "bigquery", {"project": "p"}), _client=SimpleNamespace(get_table=get_table))
    assert eng.table_info("`my-proj.ds.tbl`").rows == 1 and asked[-1] == "my-proj.ds.tbl"
    assert eng.table_info("`my-proj`.`ds`.`tbl`") is not None and asked[-1] == "my-proj.ds.tbl"
    assert eng.table_info("ds.tbl") is not None and asked[-1] == "ds.tbl"
    seen = len(asked)
    assert eng.table_info("ds.tbl;drop") is None and eng.table_info("ds.tbl x y") is None
    assert len(asked) == seen


# -- 7. -f with a byte order mark -----------------------------------------------------------------------------
def test_sql_file_with_bom(tmp_path, state, capsys):
    path = tmp_path / "q.sql"
    path.write_bytes(b"\xef\xbb\xbfselect id from events where id = 1\n")
    assert main(["--json", "lint", "-f", str(path)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] in ("ok", "warn") and out["statement"]["tables"] == ["events"]


# -- 9. deeply nested SQL ---------------------------------------------------------------------------------
@pytest.mark.parametrize("command", ["lint", "fix"])
def test_deeply_nested_sql_gives_a_structured_result(tmp_path, state, capsys, command):
    path = tmp_path / "deep.sql"
    path.write_text("select " + "(" * 400 + "1" + ")" * 400, encoding="utf-8")
    assert main(["--json", command, "-f", str(path)]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "block" and "nested too deeply" in out["statement"]["reason"]


def test_deeply_nested_sql_preflight(settings):
    r = core.preflight(settings, "select * from " + "(select * from " * 300 + "events" + ")" * 300)
    assert r["status"] == "block" and "nested too deeply" in r["statement"]["reason"]


# -- 8. HTTP off loopback -----------------------------------------------------------------------------------
def test_http_off_loopback_needs_token_or_allowed_host():
    token = "t" * 20
    assert mcp_http.check_access("127.0.0.1", None, []) == []
    assert mcp_http.check_access("localhost", None, []) == []
    assert mcp_http.check_access("::1", None, []) == []
    with pytest.raises(mcp_http.HttpAccessError, match="GULLIVER_MCP_TOKEN"):
        mcp_http.check_access("0.0.0.0", None, [])
    with pytest.raises(mcp_http.HttpAccessError):
        mcp_http.check_access("192.168.1.5", None, [])
    with pytest.raises(mcp_http.HttpAccessError, match="at least 16"):
        mcp_http.check_access("0.0.0.0", "short", [])
    assert len(mcp_http.check_access("0.0.0.0", token, [])) == 1
    warnings = mcp_http.check_access("0.0.0.0", None, ["gulliver.internal"])
    assert len(warnings) == 2 and "not authentication" in warnings[1]
    assert mcp_http.normalize_hosts(["A.example:8765, b.example", "b.example"]) == ["a.example:8765", "b.example"]
    with pytest.raises(mcp_http.HttpAccessError):
        mcp_http.normalize_hosts(["http://x/"])


def test_gulliver_mcp_refuses_open_server(demo_db, state, monkeypatch, capsys):
    from gulliver import mcp_server

    monkeypatch.setattr(mcp_server, "_ARGS", dict(mcp_server._ARGS))   # main() stores --dsn there
    monkeypatch.delenv("GULLIVER_MCP_TOKEN", raising=False)
    with pytest.raises(SystemExit) as exc:
        mcp_server.main(["--dsn", demo_db, "--http", "--host", "0.0.0.0", "--port", "0"])
    assert exc.value.code == 2 and "reachable from the network" in capsys.readouterr().err

    served: list[tuple] = []
    monkeypatch.setattr(mcp_http, "serve", lambda server, host, port, token, hosts: served.append((host, token, hosts)))
    monkeypatch.setenv("GULLIVER_MCP_TOKEN", "x" * 24)
    mcp_server.main(["--dsn", demo_db, "--http", "--host", "0.0.0.0", "--port", "0", "--allowed-host", "gv.internal"])
    assert served == [("0.0.0.0", "x" * 24, ["gv.internal"])]
    assert "warning" in capsys.readouterr().err


def _asgi(app, headers: dict[str, str]) -> tuple[int, bool]:
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request", "body": b""}

    scope = {"type": "http", "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
    asyncio.run(app(scope, receive, send))
    return sent[0]["status"], sent[0]["status"] == 200


def test_access_middleware_token_and_host():
    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    token = "s3cret-token-0123456789"
    app = mcp_http.AccessMiddleware(inner, token, ["gv.internal", "other.internal:9000"])
    good = {"Host": "gv.internal:8765", "Authorization": f"Bearer {token}"}
    assert _asgi(app, good)[0] == 200
    assert _asgi(app, {**good, "Host": "GV.internal"})[0] == 200
    assert _asgi(app, {**good, "Host": "other.internal:9000"})[0] == 200
    assert _asgi(app, {**good, "Host": "other.internal:9001"})[0] == 421
    assert _asgi(app, {**good, "Host": "evil.example"})[0] == 421
    assert _asgi(app, {"Authorization": f"Bearer {token}"})[0] == 421
    assert _asgi(app, {"Host": "gv.internal"})[0] == 401
    assert _asgi(app, {**good, "Authorization": "Bearer wrong"})[0] == 401
    assert _asgi(app, {**good, "Authorization": f"Basic {token}"})[0] == 401
    assert _asgi(app, {**good, "Authorization": f"Bearer {token}x"})[0] == 401
    assert _asgi(mcp_http.AccessMiddleware(inner, token), {"Host": "anything", "Authorization": f"bearer {token}"})[0] == 200


# -- 11 and 12. MCP: unknown arguments, isError ------------------------------------------------------------
def _call(server, name, args):
    from mcp.client import Client

    async def go():
        async with Client(server) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


@pytest.fixture
def mcp_server(demo_db, state, monkeypatch):
    monkeypatch.setenv("GULLIVER_DSN", demo_db)
    return build_server()


def test_mcp_refuses_unknown_arguments(mcp_server):
    pytest.importorskip("mcp.client")
    res = _call(mcp_server, "gulliver_inspect", {"tabel": "events", "conection": "x"})
    data = res.structured_content
    assert res.is_error is True and data["status"] == "error"
    assert "conection, tabel" in data["error"] and "table, connection" in data["error"]
    assert data["valid_arguments"] == ["table", "connection", "limit", "sensitive", "scan_rows", "search", "detail",
                                       "offset"]
    assert json.loads(res.content[0].text) == data
    ok = _call(mcp_server, "gulliver_inspect", {"table": "events", "connection": None, "limit": 5})
    assert ok.is_error is False and ok.structured_content["status"] == "ok"


def test_every_input_schema_is_closed(mcp_server):
    tools = asyncio.run(mcp_server.list_tools())
    assert tools and all(t.input_schema.get("additionalProperties") is False for t in tools)
    assert all(t["inputSchema"]["additionalProperties"] is False for t in export_tools("mcp"))
    assert "additionalProperties" not in json.dumps(export_tools("gemini"))   # not part of Gemini's schema


def test_mcp_is_error_only_for_hard_failures(mcp_server):
    pytest.importorskip("mcp.client")
    missing = _call(mcp_server, "gulliver_inspect", {"table": "no_such_table"})
    assert missing.structured_content["status"] == "error" and missing.is_error is True
    blocked = _call(mcp_server, "gulliver_run", {"sql": "drop table events"})
    assert blocked.structured_content["status"] == "block" and blocked.is_error is False
    deep = _call(mcp_server, "gulliver_lint", {"sql": "select " + "(" * 400 + "1" + ")" * 400})
    assert deep.structured_content["status"] == "block" and deep.is_error is False


# -- 13. top: quoted identifiers, negative numbers ------------------------------------------------------------
def test_top_keeps_the_case_of_quoted_identifiers():
    for dialect in ("duckdb", "postgres", "snowflake"):
        upper = workload.fingerprint('select * from "Events" where id = 1', dialect)
        lower = workload.fingerprint('select * from "events" where id = 2', dialect)
        assert upper != lower
        assert workload.fingerprint('SELECT * FROM "Events" WHERE ID = 9', dialect) == upper
        assert workload.fingerprint("select A from T where x = 'Y'", dialect) == \
            workload.fingerprint("SELECT a FROM t WHERE X = 'z'", dialect)
    assert workload.normalize('select "Id" from "Events"') == 'select "Id" from "Events"'
    assert workload.normalize('select "id" from "events" where x = 1') == 'select "id" from "events" where x = ?'


def test_top_skips_negative_numbers_with_a_note(settings, tmp_path):
    path = tmp_path / "history.csv"
    path.write_text('query,calls,cost_usd\n"select * from events",5,1.5\n"select * from events",-3,-9\n'
                    '"select 1",2,-0.1\n"select 2",2,0.25\n', encoding="utf-8")
    r = workload.top(settings, path=str(path), analyze=0)
    assert r["status"] in ("ok", "warn")
    assert any("2 row(s) skipped: negative" in n for n in r["notes"])
    text = json.dumps(r)
    assert '"calls": 7' in text and "-9" not in text and "-3" not in text
    path.write_text('query,calls\n"select 1",-1\n', encoding="utf-8")
    bad = workload.top(settings, path=str(path))
    assert bad["status"] == "error" and "negative" in bad["error"]


# -- 14. cancelling a run stops the DuckDB query ---------------------------------------------------------------
LONG = "select count(*) from range(200000000000) t(i) where i % 7 = 3"


def test_cancel_token_interrupts_a_running_duckdb_query(settings):
    token = cancel.CancelToken()
    result: dict = {}

    def work():
        marker = cancel.use(token)
        try:
            result.update(core.run(settings, LONG))
        finally:
            cancel.reset(marker)

    thread = threading.Thread(target=work, daemon=True)
    start = time.perf_counter()
    thread.start()
    time.sleep(1.0)
    token.cancel()
    thread.join(timeout=30)
    assert not thread.is_alive(), "the query kept running after the cancel"
    assert time.perf_counter() - start < 30
    assert result["status"] == "error" and "Cancelled by the client" in result["error"]
    # a call that is already cancelled does not open the database at all
    marker = cancel.use(token)
    try:
        again = core.inspect(settings)
    finally:
        cancel.reset(marker)
    assert again["status"] == "error" and "Cancelled" in again["error"]


def test_cancelled_mcp_run_stops_the_query(settings):
    import anyio

    done = threading.Event()
    seen: dict = {}

    def guard_fn(fn, *args, **kwargs):
        try:
            seen.update(fn(settings, *args, **kwargs))
        finally:
            done.set()
        return seen

    async def go():
        with anyio.move_on_after(1.0) as scope:   # what the server does on notifications/cancelled
            await mcp_native.run_tool(guard_fn, None, sql=LONG)
        return scope.cancelled_caught

    start = time.perf_counter()
    assert anyio.run(go) is True
    assert done.wait(timeout=30), "the worker thread kept running the query"
    assert time.perf_counter() - start < 30
    assert seen["status"] == "error" and "Cancelled by the client" in seen["error"]


# -- 15. numbers in the README ---------------------------------------------------------------------------------
def test_readme_rule_count_matches_the_rules():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    counts = re.findall(r"\*\*scale lint\*\* \((\d+) rules\)", readme)
    assert counts == [str(len(RULES))]
