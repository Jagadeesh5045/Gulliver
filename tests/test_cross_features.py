"""Features that meet: strict MCP arguments, table names that need quoting, the credentials-file block, the
result guard with custom patterns, and cancelling, for explain, profile, named queries, model tests and
migration lint."""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from pathlib import Path

import duckdb
import pytest

from gulliver import dbt_render, dbt_rules, features, guard, mcp_native, migrations, modeltest, plan, profile, queries, search
from gulliver.answer_check import RULES as ANSWER_RULES
from gulliver.cli import main
from gulliver.config import load_settings
from gulliver.lint import RULES as SCALE_RULES
from gulliver.mcp_native import CORE_TOOLS, PIPELINE_TOOLS
from gulliver.mcp_server import build_server
from gulliver.security import secret_file_reason

ROOT = Path(__file__).resolve().parents[1]
SECRET = "sk-ant-api03-" + "aB3dE5gH7jK9mN1pQ3sT5vW7yZ" * 2
POLICY = """
[policy.patterns.badge]
regex = 'EMP-[0-9]{6}'
kind = 'pii'
action = 'mask'
[policy.patterns.ticket]
regex = 'tk_live_[0-9a-f]{16}'
kind = 'secret'
"""
QUERIES = """
[queries.badges]
description = "Badges of one group"
sql = "SELECT id, badge, note FROM \\"my table\\" WHERE g = :g ORDER BY id"
[queries.badges.params.g]
type = "integer"
default = 1
[queries.slow]
sql = "select count(*) from range(200000000000) t(i) where i % 7 = 3"
"""


@pytest.fixture
def odd(tmp_path, state):
    """A database whose table names need quoting, with a custom-pattern column and a secret in free text."""
    db = tmp_path / "odd.duckdb"
    con = duckdb.connect(str(db))
    con.execute("create table \"my table\" as select i as id, i % 3 as g, 'EMP-' || lpad((i % 4)::varchar, 6, '0') "
                "as badge, case when i % 2 = 0 then 'call tk_live_0123456789abcdef now' else 'plain' end as note "
                "from range(300) t(i)")
    con.execute("create table \"Order\" as select i as \"user id\", i % 5 as g from range(200000) t(i)")
    con.execute("create schema s2")
    con.execute("create table s2.\"odd.name\" as select i as a from range(7) t(i)")
    con.execute("create table events as select i as id, i % 7 as k from range(1000) t(i)")
    con.execute("create view \"my view\" as select id as \"view col\" from \"my table\"")
    con.close()
    path = str(db).replace("\\", "/")
    (tmp_path / "gulliver.toml").write_text(
        f'[connections.odd]\nengine = "duckdb"\npath = "{path}"\n{POLICY}{QUERIES}', encoding="utf-8")
    return load_settings(config_path=tmp_path / "gulliver.toml")


def call(server, tool, args):
    from mcp.client import Client

    async def go():
        async with Client(server) as client:
            return await client.call_tool(tool, args)

    return asyncio.run(go())


@pytest.fixture
def server(odd, tmp_path, monkeypatch):
    from gulliver import mcp_server

    monkeypatch.setitem(mcp_server._ARGS, "config", str(tmp_path / "gulliver.toml"))
    monkeypatch.setitem(mcp_server._ARGS, "dsn", None)
    return build_server()


NEW_TOOLS = {"gulliver_migration_lint", "gulliver_test", "gulliver_explain", "gulliver_profile", "gulliver_query",
             "gulliver_verify_answer"}


# -- strict MCP arguments know every tool and argument ---------------------------------------------------------
def test_tool_counts_and_toolsets():
    tools = {t.name for t in asyncio.run(build_server().list_tools())}
    assert len(tools) == 22
    assert tools >= NEW_TOOLS
    assert set(CORE_TOOLS) <= tools and set(PIPELINE_TOOLS) <= tools
    assert len(asyncio.run(build_server("core").list_tools())) == len(CORE_TOOLS) == 8
    assert len(asyncio.run(build_server("pipeline").list_tools())) == len(PIPELINE_TOOLS) == 13


def test_every_tool_is_closed_and_typed():
    for tool in asyncio.run(build_server().list_tools()):
        assert tool.input_schema.get("additionalProperties") is False, tool.name
        out = tool.output_schema
        assert out and out["type"] == "object", tool.name
        if tool.name in NEW_TOOLS:
            assert {"status", "next_step"} <= set(out["properties"]), tool.name


VALID_CALLS = [
    ("gulliver_explain", {"sql": "select count(*) from events where k = 3", "analyze": False, "indexes": True}),
    ("gulliver_profile", {"target": "events", "top_k": 2, "bins": 0, "max_columns": 5, "columns": ["k"]}),
    ("gulliver_query", {"name": "badges", "params": {"g": 2}, "max_rows": 3}),
    ("gulliver_query", {"limit": 5, "offset": 0}),
    ("gulliver_migration_lint", {"sql": "ALTER TABLE events ADD COLUMN x INT", "dialect": "duckdb",
                                 "connection": "odd"}),
    ("gulliver_test", {"sql": "select id from t", "given_rows": {"t": [{"id": 1}]}, "expect_rows": [{"id": 1}],
                       "key": ["id"], "seed": 1, "generate": False}),
    ("gulliver_inspect", {"search": "event*", "detail": "names", "offset": 0, "limit": 5}),
    ("gulliver_diff", {"left": "events", "right": "select id, k + 1 as k from events", "key": ["id"], "values": 2,
                       "profile": True}),
    ("gulliver_check", {"target": "events", "unique": ["id"], "anomaly": True}),
    ("gulliver_verify_answer", {"sql": "select e.k, count(*) as n from events e join events f on f.id = e.id "
                                       "group by e.k", "grain": ["k"], "total_column": "n", "expect_total": 1000,
                                "tolerance": 0, "max_checks": 4}),
]


@pytest.mark.parametrize("tool,args", VALID_CALLS, ids=[f"{t}-{i}" for i, (t, _) in enumerate(VALID_CALLS)])
def test_new_tools_and_arguments_through_mcp(server, tool, args):
    ok = call(server, tool, args)
    data = ok.structured_content
    assert ok.is_error is False and data["status"] in ("ok", "warn"), data
    assert data["next_step"]
    bad = call(server, tool, {**args, "conection": "odd"})
    refused = bad.structured_content
    assert bad.is_error is True and refused["status"] == "error"
    assert "Unknown argument(s)" in refused["error"] and "conection" in refused["error"]
    assert set(args) <= set(refused["valid_arguments"])


def test_file_arguments_through_mcp(server, tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    (models / "stg.sql").write_text("select id, k from events", encoding="utf-8")
    (models / "mart.sql").write_text("select id from {{ ref('stg') }}", encoding="utf-8")
    compiled = tmp_path / "target"
    compiled.mkdir()
    args = {"models_dir": str(models), "format": "openlineage", "namespace": "warehouse", "compiled": str(compiled)}
    out = call(server, "gulliver_impact", args)
    assert out.is_error is False and out.structured_content["status"] == "ok"
    assert all(e["job"]["namespace"] == "warehouse" for e in out.structured_content["events"])
    bad = call(server, "gulliver_impact", {**args, "name_space": "x"})
    assert bad.is_error is True and "namespace" in bad.structured_content["valid_arguments"]
    history = tmp_path / "history.csv"
    history.write_text('query,calls,bytes\n"select * from events where k = 3",50,1000000\n', encoding="utf-8")
    top = call(server, "gulliver_top", {"path": str(history), "indexes": True})
    assert top.is_error is False and top.structured_content["status"] in ("ok", "warn")
    assert call(server, "gulliver_top", {"path": str(history), "indexs": True}).is_error is True


def test_status_error_of_a_new_tool_is_an_mcp_error(server):
    res = call(server, "gulliver_query", {"name": "no_such_query"})
    assert res.is_error is True and res.structured_content["status"] == "error"
    blocked = call(server, "gulliver_profile", {"target": "select * from read_csv('gulliver.toml')"})
    assert blocked.is_error is False and blocked.structured_content["status"] == "block"   # an answer, not an error


# -- rule ids: every family has its own prefix -----------------------------------------------------------------
def test_rule_families_do_not_share_ids():
    families = {"GV": set(SCALE_RULES), "GM": set(migrations.RULES), "GP": set(dbt_rules.RULES),
                "GX": set(plan.PLAN_RULES), "GA": set(ANSWER_RULES)}
    for prefix, ids in families.items():
        assert ids and all(i.startswith(prefix) for i in ids), prefix
    assert sorted(plan.PLAN_RULES) == ["GX001", "GX002", "GX003", "GX004", "GX005"]
    assert sorted(dbt_rules.RULES) == ["GP001", "GP002", "GP003", "GP004"]
    explain_doc = (ROOT / "docs" / "features" / "explain.md").read_text(encoding="utf-8")
    assert "GX001" in explain_doc and not re.search(r"\bGP\d{3}\b", explain_doc)
    for name in ("README.md", "AGENTS.md", "llms.txt", "skills/gulliver/SKILL.md"):
        for line in (ROOT / name).read_text(encoding="utf-8").splitlines():
            if "gulliver_explain" in line or "gulliver explain" in line:
                assert not re.search(r"\bGP\d{3}\b", line), f"{name}: {line[:80]}"


def test_docs_tool_count_matches_the_server():
    count = len(asyncio.run(build_server().list_tools()))
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert re.findall(r"All (\d+) tool schemas", readme) == [str(count)]
    assert re.findall(r"\| (\d+) tools, [\d.]+ KB; `--toolset core`", readme) == [str(count)]
    native = (ROOT / "docs" / "features" / "mcp-native.md").read_text(encoding="utf-8")
    assert re.findall(r"All (\d+) tool schemas", native) == [str(count)]
    assert re.findall(r"all (\d+) tools [\d.]+ KB, `core`\s+\((\d+) tools\) [\d.]+ KB,\s+`pipeline` \((\d+) tools\)",
                      native) == [(str(count), str(len(CORE_TOOLS)), str(len(PIPELINE_TOOLS)))]


# -- table names that need quoting ---------------------------------------------------------------------------------
@pytest.mark.parametrize("name,rows", [("my table", 300), ('"my table"', 300), ('"Order"', 200000),
                                       ("order", 200000), ('s2."odd.name"', 7), ("events", 1000)])
def test_profile_takes_names_that_need_quoting(odd, name, rows):
    out = profile.profile(odd, name, top_k=1, bins=0)
    assert out["status"] in ("ok", "warn"), out
    assert out["rows"] == rows


@pytest.mark.parametrize("name", ["events x", "events;drop table events", 'ev"ents'])
def test_profile_refuses_a_name_with_garbage(odd, name):
    out = profile.profile(odd, name)
    assert out["status"] in ("error", "block") and "rows" not in out


def test_search_reads_columns_of_a_view_whose_name_needs_quoting(odd):
    out = search.search(odd, search="user id", detail="names")
    assert out["tables"] == [{"name": "Order", "matched_columns": ["user id"]}]
    cols = search.search(odd, search="my*", detail="columns")
    assert {t["name"]: t["column_count"] for t in cols["tables"]} == {"my table": 4, "my view": 1}
    assert [c["name"] for t in cols["tables"] if t["name"] == "my view" for c in t["columns"]] == ["view col"]


def test_migration_lint_sizes_for_quoted_names(odd):
    sql = ('ALTER TABLE "Order" ADD COLUMN x INT NOT NULL; ALTER TABLE s2."odd.name" DROP COLUMN a; '
           'ALTER TABLE "my table" DROP COLUMN note; ALTER TABLE events DROP COLUMN k')
    out = migrations.lint_for_agent(odd, sql, None, "odd")
    rows = {f["table"]: f.get("table_rows") for f in out["findings"]}
    assert rows == {"order": 200000, "s2.odd.name": 7, "my table": 300, "events": 1000}


def test_model_test_fixture_for_a_quoted_table(tmp_path):
    fixture = tmp_path / "t.csv"
    fixture.write_text("id,v\n1,a\n2,b\n", encoding="utf-8")
    sql = 'select id from "my table" where v = \'a\''
    out = modeltest.for_agent(sql, given=[f'"my table"={fixture}'], expect_rows=[{"id": 1}])
    assert out["status"] == "ok" and out["passed"] is True
    plain = modeltest.for_agent(sql, given=[f"my table={fixture}"], expect_rows=[{"id": 1}])
    assert plain["status"] == "ok"
    inline = modeltest.for_agent(sql, given_rows={'"my table"': [{"id": 1, "v": "a"}]}, expect_rows=[{"id": 1}])
    assert inline["status"] == "ok"
    bad = modeltest.for_agent(sql, given_rows={"t; drop table x": [{"id": 1}]})
    assert bad["status"] == "error" and "not a usable table name" in bad["error"]


def test_check_with_anomaly_on_a_quoted_table(odd):
    for _ in range(2):
        out = features.check(odd, "my table", unique=["id"], anomaly=True)
        assert out["status"] in ("ok", "warn"), out


# -- credential files are not read as input ----------------------------------------------------------------------
def _link(target: Path, link: Path) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")


def test_fixture_that_is_a_link_to_the_config_is_refused(odd, tmp_path):
    link = tmp_path / "t.csv"
    _link(tmp_path / "gulliver.toml", link)
    assert secret_file_reason(link)
    out = modeltest.for_agent("select * from t", given=[str(link)])
    assert out["status"] == "error" and "not read as a fixture" in out["error"]
    assert "duckdb" not in json.dumps(out) and "connections" not in json.dumps(out)
    expect = modeltest.for_agent("select 1 as id", expect=str(link))
    assert expect["status"] == "error" and "not read as a fixture" in expect["error"]
    key = tmp_path / "id_rsa"
    key.write_text("id\n1\n", encoding="utf-8")
    other = tmp_path / "rows.csv"
    _link(key, other)
    assert modeltest.for_agent("select * from rows", given=[str(other)])["status"] == "error"


def test_missing_fixture_is_reported_as_before(tmp_path):
    assert secret_file_reason(tmp_path / "nothing.csv") is None
    out = modeltest.for_agent("select * from t", given=[str(tmp_path / "t.csv")])
    assert out["status"] == "error" and "not read as a fixture" not in out["error"]


def test_compiled_twin_that_is_a_link_to_the_config_is_not_read(odd, tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    model = models / "m.sql"
    model.write_text("select id from events", encoding="utf-8")
    compiled = tmp_path / "compiled" / "proj" / "models"
    compiled.mkdir(parents=True)
    (compiled / "m.sql").write_text("select id, k from events", encoding="utf-8")
    assert dbt_render.read_compiled(tmp_path / "compiled", model) == "select id, k from events"
    (compiled / "m.sql").unlink()
    _link(tmp_path / "gulliver.toml", compiled / "m.sql")
    assert dbt_render.read_compiled(tmp_path / "compiled", model) is None


@pytest.mark.parametrize("sql", ["select * from read_csv('gulliver.toml')",
                                 "select * from read_text('gulliver.toml')"])
def test_new_query_paths_cannot_read_the_config(odd, tmp_path, sql):
    for out in (profile.profile(odd, sql), plan.explain(odd, sql),
                profile.profile(odd, "events", where=f"id in (select 1 from ({sql}))")):
        assert out["status"] == "block", out
        assert "GS004" in json.dumps(out)
    (tmp_path / "gulliver.toml").write_text(
        (tmp_path / "gulliver.toml").read_text(encoding="utf-8")
        + f'[queries.leak]\nsql = "{sql}"\n', encoding="utf-8")
    again = load_settings(config_path=tmp_path / "gulliver.toml")
    run = queries.run_query(again, "leak")
    assert run["status"] == "block" and "preview" not in run
    listed = queries.list_queries(again)
    leak = next(q for q in listed["queries"] if q["name"] == "leak")
    assert leak["estimate"]["status"] == "block"


# -- the result guard, with the custom patterns ---------------------------------------------------------------------
def _no_raw_values(result) -> None:
    text = json.dumps(result, default=str)
    assert not re.search(r"EMP-\d{6}", text), "a custom-pattern value was shown"
    assert "tk_live_0123456789abcdef" not in text and SECRET not in text, "a secret was shown"


def test_profile_top_values_follow_custom_patterns(odd):
    out = profile.profile(odd, "my table", top_k=5)
    cols = {c["name"]: c for c in out["columns"]}
    assert cols["badge"]["masked"] is True and all("masked" in str(t["value"]) for t in cols["badge"]["top_values"])
    assert out["untrusted"] is True
    _no_raw_values({k: v for k, v in out.items() if k != "sql"})


def test_diff_values_and_profile_follow_custom_patterns(odd):
    out = features.diff(odd, "my table", "select id, g, 'EMP-999999' as badge, note from \"my table\"", ["id"],
                        values=3, profile=True)
    assert out["status"] == "warn" and out["differences"]["changed"]["values"]
    _no_raw_values(out["differences"])
    _no_raw_values(out["profile"])


def test_named_query_result_follows_custom_patterns(odd):
    out = queries.run_query(odd, "badges", params={"g": 0})
    assert out["status"] in ("ok", "warn") and out["preview"]
    assert out["query"] == {"name": "badges", "params": {"g": 0}}
    _no_raw_values(out["preview"])


def test_model_test_rows_follow_custom_patterns(odd):
    rows = [{"id": 1, "badge": "EMP-000001", "note": "use tk_live_0123456789abcdef"},
            {"id": 2, "badge": "EMP-000002", "note": f"key {SECRET}"}]
    expected = [{"id": 1, "badge": "EMP-000009", "note": "use tk_live_0123456789abcdef"},
                {"id": 3, "badge": "EMP-000003", "note": "x"}]
    out = modeltest.for_agent("select id, badge, note from t", given_rows={"t": rows}, expect_rows=expected,
                              key=["id"], settings=odd)
    assert out["status"] == "fail" and out["diff"] == {"missing": 1, "unexpected": 1, "changed": 1}
    assert out["untrusted"] is True and out["changed_rows"][0]["key"] == {"id": "1"}
    _no_raw_values(out)
    assert "badge" in out["changed_rows"][0]["differences"]
    actual = modeltest.for_agent("select id, badge, note from t", given_rows={"t": rows}, settings=odd)
    assert actual["status"] == "ok" and len(actual["actual"]) == 2
    _no_raw_values(actual)
    # without settings the built-in policy still masks built-in secrets
    bare = modeltest.for_agent("select id, note from t", given_rows={"t": rows})
    assert SECRET not in json.dumps(bare)
    assert "EMP-000001" not in modeltest.render_text(out)


def test_model_test_cli_masks_rows(odd, tmp_path, capsys):
    (tmp_path / "t.csv").write_text("id,badge\n1,EMP-000001\n", encoding="utf-8")
    (tmp_path / "m.sql").write_text("select id, badge from t", encoding="utf-8")
    assert main(["--json", "test", str(tmp_path / "m.sql"), "--given", str(tmp_path / "t.csv")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok" and out["actual"]
    _no_raw_values(out)


def test_explain_masks_secret_shaped_text_in_the_plan(odd):
    sql = f"select id from \"my table\" where note <> '{SECRET}' and note <> 'tk_live_0123456789abcdef' and g = 1"
    out = plan.explain(odd, sql)
    assert out["status"] in ("ok", "warn") and out["plan"]
    shown = {k: v for k, v in out.items() if k not in ("sql", "statement")}   # the caller's own SQL is echoed as is
    _no_raw_values(shown)
    # the plan fields that quote SQL text, as Postgres writes them
    nodes = [{"id": "0", "op": "Seq Scan", "filter": f"((note <> '{SECRET}'::text) AND (g = 1))",
              "sort_by": ["id", "(note || 'tk_live_0123456789abcdef'::text)"], "est_rows": 5}]
    found = guard.mask_plan_text(odd, odd.connection(None), nodes, plan._PLAN_TEXT)
    assert found and "ticket" in " ".join(found)
    _no_raw_values(nodes)
    assert "(g = 1)" in nodes[0]["filter"] and nodes[0]["sort_by"][0] == "id" and nodes[0]["est_rows"] == 5


# -- cancelling ------------------------------------------------------------------------------------------------
LONG = "select count(*) as n from range(200000000000) t(i) where i % 7 = 3"


def _cancelled(settings, fn, *args, **kwargs) -> dict:
    import anyio

    done = threading.Event()
    seen: dict = {}

    def guard_fn(inner, *a, **kw):
        try:
            seen.update(inner(settings, *a, **kw) if settings is not None else inner(*a, **kw))
        finally:
            done.set()
        return seen

    async def go():
        with anyio.move_on_after(1.0) as scope:   # what the server does on notifications/cancelled
            await mcp_native.cancellable(guard_fn, fn, *args, **kwargs)
        return scope.cancelled_caught

    start = time.perf_counter()
    assert anyio.run(go) is True
    assert done.wait(timeout=30), "the worker thread kept running the query"
    assert time.perf_counter() - start < 30
    return seen


def test_cancelled_profile_stops_the_query(odd):
    seen = _cancelled(odd, profile.profile, LONG.replace("count(*) as n", "i"), top_k=0, bins=0)
    assert seen["status"] == "error" and "Cancelled by the client" in seen["error"]


def test_cancelled_named_query_stops_the_query(odd):
    seen = _cancelled(odd, queries.run_query, "slow")
    assert seen["status"] == "error" and "Cancelled by the client" in seen["error"]


def test_cancelled_explain_analyze_stops_the_query(odd):
    seen = _cancelled(odd, plan.explain, LONG, analyze=True)
    assert seen["status"] == "error" and "Cancelled by the client" in seen["error"]


def test_cancelled_model_test_stops_the_model(monkeypatch):
    monkeypatch.setattr(modeltest, "QUERY_TIMEOUT_S", 120.0)
    rows = [{"id": i} for i in range(3000)]
    seen = _cancelled(None, modeltest.for_agent, "select count(*) as n from t a, t b, t c "
                                                 "where (a.id * b.id + c.id) % 7 = 3", given_rows={"t": rows})
    assert seen["status"] == "error" and "Cancelled by the client" in seen["error"]
