"""Object search in gulliver_inspect (progressive disclosure, paged) and named, parameterized queries."""
import asyncio
import json

import duckdb
import pytest
from mcp import Client

from gulliver import queries, search
from gulliver.cli import main
from gulliver.config import ConfigError, load_settings
from gulliver.mcp_server import build_server


@pytest.fixture
def warehouse(tmp_path, state):
    db = tmp_path / "wh.duckdb"
    con = duckdb.connect(str(db))
    con.execute("create table orders as select i as order_id, i % 9 as customer_id, 'NL' as country, "
                "date '2026-01-01' + (i % 40)::int as day, i * 1.0 as amount from range(5000) t(i)")
    con.execute("create table order_items as select i as item_id, i % 5000 as order_id from range(20000) t(i)")
    con.execute("create table customers as select i as customer_id, 'a' || i || '@example.com' as email from range(9) t(i)")
    for i in range(12):
        con.execute(f"create table log_{i:02d} as select 1 as x")
    con.execute("create view v_orders as select * from orders")
    con.close()
    return db


def write_config(tmp_path, db, extra=""):
    path = str(db).replace("\\", "/")
    (tmp_path / "gulliver.toml").write_text(
        f'[connections.wh]\nengine = "duckdb"\npath = "{path}"\n{extra}\n', encoding="utf-8")
    return load_settings(config_path=tmp_path / "gulliver.toml")


def call(tool, args):
    async def go():
        async with Client(build_server()) as client:
            result = await client.call_tool(tool, args)
            return result.structured_content if hasattr(result, "structured_content") else result.structuredContent
    return asyncio.run(go())


# -- search --------------------------------------------------------------------------------------------------
def test_glob_match_has_no_backtracking_blowup():
    assert search.glob_match("ord*s", "orders") and search.glob_match("*_i?ems", "order_items")
    assert not search.glob_match("ord*x", "orders")
    assert not search.glob_match("*a" * 60 + "b", "a" * 2000)        # returns at once


def test_names_first_then_more_detail(tmp_path, warehouse):
    s = write_config(tmp_path, warehouse)
    names = search.search(s, search="order", detail="names")
    assert [t["name"] for t in names["tables"]] == ["order_items", "orders", "v_orders"]       # name matches, biggest first
    assert all(set(t) <= {"name", "matched_columns"} for t in names["tables"])
    summary = search.search(s, search="order", detail="summary")
    assert summary["tables"][0]["rows"] == 20000 and "columns" not in summary["tables"][0]
    columns = search.search(s, search="orders", detail="columns")
    first = columns["tables"][0]
    assert first["name"] == "orders"                                               # the exact name wins
    assert [c["name"] for c in first["columns"]][:2] == ["order_id", "customer_id"]
    assert "detail='summary'" in names["next_step"] and "preflight" in columns["next_step"]


def test_column_matches_come_after_name_matches(tmp_path, warehouse):
    s = write_config(tmp_path, warehouse)
    out = search.search(s, search="customer", detail="names")
    assert [t["name"] for t in out["tables"]] == ["customers", "orders"]
    assert out["tables"][1]["matched_columns"] == ["customer_id"]
    tagged = search.search(s, search="email", detail="columns")["tables"][0]
    email = next(c for c in tagged["columns"] if c["name"] == "email")
    assert email["sensitive"]["category"] == "email"                               # columns keep their policy tag


def test_search_is_paged(tmp_path, warehouse):
    s = write_config(tmp_path, warehouse)
    first = search.search(s, search="log_*", detail="names", limit=5)
    assert first["search"]["total"] == 12 and first["search"]["next_offset"] == 5 and len(first["tables"]) == 5
    assert "offset=5" in first["next_step"]
    seen = [t["name"] for t in first["tables"]]
    offset = first["search"]["next_offset"]
    while offset is not None:
        page = search.search(s, search="log_*", detail="names", limit=5, offset=offset)
        seen += [t["name"] for t in page["tables"]]
        offset = page["search"]["next_offset"]
    assert sorted(seen) == [f"log_{i:02d}" for i in range(12)] and len(set(seen)) == 12


def test_search_edges(tmp_path, warehouse):
    s = write_config(tmp_path, warehouse)
    none = search.search(s, search="nothing_like_this")
    assert none["status"] == "ok" and none["tables"] == [] and "wildcard" in none["next_step"]
    assert search.search(s, search="x", detail="everything")["status"] == "error"
    assert search.search(s, search="x", offset=-1)["status"] == "error"
    assert search.search(s, search="x" * 500)["status"] == "error"
    hostile = search.search(s, search="orders'; DROP TABLE orders; --")
    assert hostile["tables"] == []
    con = duckdb.connect(str(warehouse), read_only=True)
    assert con.execute("select count(*) from orders").fetchone()[0] == 5000
    con.close()


def test_inspect_without_search_is_unchanged(tmp_path, warehouse, capsys):
    write_config(tmp_path, warehouse)
    assert main(["inspect", "--json", "--limit", "3"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert "search" not in out and len(out["tables"]) == 3


def test_search_over_cli_and_mcp(tmp_path, warehouse, capsys):
    write_config(tmp_path, warehouse)
    assert main(["inspect", "--search", "order", "--detail", "names", "--json"]) == 0
    assert [t["name"] for t in json.loads(capsys.readouterr().out)["tables"]] == ["order_items", "orders", "v_orders"]
    out = call("gulliver_inspect", {"search": "log_*", "detail": "names", "limit": 4, "offset": 4})
    assert out["search"]["offset"] == 4 and out["search"]["next_offset"] == 8 and len(out["tables"]) == 4


# -- named queries -------------------------------------------------------------------------------------------
QUERIES = '''
[queries.orders_by_country]
description = "Orders per day for one country"
sql = """SELECT day, COUNT(*) AS orders FROM orders
WHERE country = :country AND day >= :since AND amount >= :min_amount GROUP BY day ORDER BY day"""
[queries.orders_by_country.params.country]
type = "string"
example = "NL"
[queries.orders_by_country.params.since]
type = "date"
default = "2026-01-01"
[queries.orders_by_country.params.min_amount]
type = "number"
default = 0
min = 0

[queries.all_customers]
sql = "SELECT customer_id, email FROM customers ORDER BY 1"
max_rows = 3

[queries.flagged]
sql = "SELECT COUNT(*) AS n FROM orders WHERE (amount > 100) = :big AND customer_id = :customer"
params = { big = "boolean", customer = "integer" }
'''


def test_list_shows_params_and_an_estimate(tmp_path, warehouse):
    s = write_config(tmp_path, warehouse, QUERIES)
    out = queries.list_queries(s)
    assert [q["name"] for q in out["queries"]] == ["all_customers", "flagged", "orders_by_country"]
    q = out["queries"][2]
    assert q["description"] == "Orders per day for one country"
    assert q["params"][0] == {"name": "country", "type": "string", "required": True, "example": "NL"}
    assert q["estimate"]["status"] in ("ok", "warn") and q["estimate"]["estimate"]["source"].startswith("duckdb")
    assert q["estimate"]["with_params"] == {"country": "NL", "since": "2026-01-01", "min_amount": 0}
    flagged = out["queries"][1]["estimate"]
    assert flagged["status"] == "unknown" and "default or an example" in flagged["reason"]
    page = queries.list_queries(s, limit=2)
    assert len(page["queries"]) == 2 and page["next_offset"] == 2


def test_run_binds_typed_literals_and_goes_through_the_gate(tmp_path, warehouse):
    s = write_config(tmp_path, warehouse, QUERIES)
    out = queries.run_query(s, "orders_by_country", {"country": "NL", "since": "2026-02-01"})
    assert out["status"] in ("ok", "warn") and out["action"] == "run"
    assert out["query"] == {"name": "orders_by_country",
                            "params": {"country": "NL", "since": "2026-02-01", "min_amount": 0}}
    assert "country = 'NL'" in out["sql"] and "CAST('2026-02-01' AS DATE)" in out["sql"]
    assert out["actual"]["rows"] == 9 and out["estimate"] and out["gate"]["status"] in ("ok", "warn")
    from gulliver import core

    receipt = core.get_receipt(s, out["receipt_id"], fmt="json")["receipt"]
    assert receipt["query"]["name"] == "orders_by_country"
    assert out.get("untrusted") is True


@pytest.mark.parametrize("value", [
    "NL' OR '1'='1",
    "NL'; DROP TABLE orders; --",
    "NL\\' OR 1=1 --",
    "' UNION SELECT email, 1 FROM customers --",
    ":since",
    "NL' /* */ OR country <> '",
])
def test_string_parameters_cannot_change_the_statement(tmp_path, warehouse, value):
    s = write_config(tmp_path, warehouse, QUERIES)
    out = queries.run_query(s, "orders_by_country", {"country": value})
    assert out["status"] in ("ok", "warn")
    assert out["actual"]["rows"] == 0                    # the text is compared as a value: no country has it
    assert out["statement"]["tables"] == ["orders"] and "example.com" not in json.dumps(out.get("preview"))
    con = duckdb.connect(str(warehouse), read_only=True)
    assert con.execute("select count(*) from orders").fetchone()[0] == 5000
    con.close()


def test_wrong_missing_and_unknown_parameters_are_errors(tmp_path, warehouse):
    s = write_config(tmp_path, warehouse, QUERIES)
    run = queries.run_query
    assert "Missing parameter country" in run(s, "orders_by_country", {})["error"]
    assert "Unknown parameter(s): nope" in run(s, "orders_by_country", {"country": "NL", "nope": 1})["error"]
    assert "must be a date" in run(s, "orders_by_country", {"country": "NL", "since": "2026-01-01' OR 1=1"})["error"]
    assert "must be a number" in run(s, "orders_by_country", {"country": "NL", "min_amount": "1 OR 1=1"})["error"]
    assert "at least 0" in run(s, "orders_by_country", {"country": "NL", "min_amount": -5})["error"]
    assert "must be a string" in run(s, "orders_by_country", {"country": 5})["error"]
    assert "whole number" in run(s, "flagged", {"big": True, "customer": "1; DROP TABLE orders"})["error"]
    assert "true or false" in run(s, "flagged", {"big": "yes", "customer": 1})["error"]
    assert "Unknown query" in run(s, "nope")["error"]
    ok = run(s, "flagged", {"big": "false", "customer": "3"})            # CLI strings are coerced
    assert ok["status"] in ("ok", "warn") and ok["query"]["params"] == {"big": False, "customer": 3}


def test_negative_numbers_and_max_rows(tmp_path, warehouse):
    s = write_config(tmp_path, warehouse, QUERIES.replace("min = 0\n", ""))
    out = queries.run_query(s, "orders_by_country", {"country": "NL", "min_amount": -1.5})
    assert out["status"] in ("ok", "warn") and out["actual"]["rows"] == 40
    out = queries.run_query(s, "all_customers")
    assert len(out["preview"]) == 3 and out["actual"]["rows"] == 9


def test_named_query_is_still_gated(tmp_path, warehouse):
    s = write_config(tmp_path, warehouse, QUERIES + "\n[budget]\nmax_bytes = 1\n")
    out = queries.run_query(s, "orders_by_country", {"country": "NL"})
    assert out["status"] == "block" and "preview" not in out and out["query"]["name"] == "orders_by_country"
    writes = QUERIES + '\n[queries.wipe]\nsql = "DELETE FROM orders WHERE country = :c"\nparams = { c = "string" }\n'
    out = queries.run_query(write_config(tmp_path, warehouse, writes), "wipe", {"c": "NL"})
    assert out["status"] == "block"


def test_config_mistakes_are_named(tmp_path, warehouse):
    for body, message in [
        ('[queries.q]\nsql = ""', "needs sql"),
        ('[queries.q]\nsql = "select 1"\nbogus = 1', "Unknown keys"),
        ('[queries.q]\nsql = "select :a"\nparams = { a = "uuid" }', "type must be one of"),
        ('[queries.q]\nsql = "select :a"\n[queries.q.params.a]\ntype = "integer"\ndefault = "x"', "whole number"),
        ('[queries."bad name"]\nsql = "select 1"', "query name"),
    ]:
        with pytest.raises(ConfigError, match=message):
            write_config(tmp_path, warehouse, body)
    s = write_config(tmp_path, warehouse, '[queries.q]\nsql = "select 1 where 1 = :a and 2 = :b"\nparams = { a = "integer" }')
    out = queries.run_query(s, "q", {"a": 1})
    assert out["status"] == "error" and ":b" in out["error"] and "gulliver.toml" in out["next_step"]
    s = write_config(tmp_path, warehouse, '[queries.q]\nsql = "select 1"\nparams = { a = "integer" }')
    assert "no :a placeholder" in queries.run_query(s, "q", {"a": 1})["error"]


def test_query_over_cli_and_mcp(tmp_path, warehouse, capsys):
    write_config(tmp_path, warehouse, QUERIES)
    assert main(["query", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["queries"]) == 3
    assert main(["query"]) == 0
    assert "orders_by_country(country:string" in capsys.readouterr().out
    assert main(["query", "orders_by_country", "-p", "country=NL", "--param", "since=2026-02-01", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["actual"]["rows"] == 9
    assert main(["query", "flagged", "--params-json", '{"big": false, "customer": 3}', "--json"]) == 0
    capsys.readouterr()
    assert main(["query", "orders_by_country", "-p", "country", "--json"]) == 1
    capsys.readouterr()
    listed = call("gulliver_query", {})
    assert [q["name"] for q in listed["queries"]] == ["all_customers", "flagged", "orders_by_country"]
    ran = call("gulliver_query", {"name": "orders_by_country", "params": {"country": "NL' OR '1'='1"}})
    assert ran["status"] in ("ok", "warn") and ran["actual"]["rows"] == 0
    bad = call("gulliver_query", {"name": "orders_by_country", "params": {"country": "NL", "x": 1}})
    assert bad["status"] == "error"


def test_new_tools_over_mcp(tmp_path, warehouse):
    write_config(tmp_path, warehouse)
    out = call("gulliver_explain", {"sql": "SELECT count(*) FROM orders o JOIN order_items i ON o.order_id < i.item_id"})
    assert out["action"] == "explain" and out["executed"] is False and "GP005" in [f["rule"] for f in out["findings"]]
    out = call("gulliver_profile", {"target": "orders", "columns": ["country", "amount"], "top_k": 1, "bins": 2})
    assert [c["name"] for c in out["columns"]] == ["country", "amount"] and out["rows"] == 5000
    out = call("gulliver_diff", {"left": "orders", "right": "select * replace (amount + 1 as amount) from orders",
                                 "key": ["order_id"], "columns": ["amount"], "values": 2, "profile": True})
    assert len(out["differences"]["changed"]["values"]) == 2 and "profile" in out
