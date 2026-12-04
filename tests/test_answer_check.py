"""gulliver verify-answer / gulliver_verify_answer: silent traps in an answer, measured on a realistic shop.

The fixture is built in code with known counts, so every number the check reports can be asserted exactly:

  customers    2,000 rows, region EU/US/APAC
  orders      20,000 rows; customer_id NULL for every 97th order, an unknown customer for every 101st
  order_items  1-4 lines per order (order_id % 4 + 1), so 15,000 orders have more than one line
  payments     two payments for every 5th order
  prices       two price periods per product (valid_from / valid_to): unique per product and day
"""
from __future__ import annotations

import asyncio
import json

import duckdb
import pytest

from gulliver import answer_check
from gulliver.answer_check import RULES, analyze, qualified, verify_answer
from gulliver.cli import main
from gulliver.config import load_settings

FAN = ("select c.region, sum(o.amount) as revenue from orders o "
       "join order_items i on i.order_id = o.order_id "
       "join customers c on c.customer_id = o.customer_id group by c.region")
FIXED = ("with items as (select order_id, sum(qty) as units from order_items group by order_id) "
         "select c.region, sum(o.amount) as revenue, sum(i.units) as units from orders o "
         "join items i on i.order_id = o.order_id "
         "left join customers c on c.customer_id = o.customer_id group by c.region")


@pytest.fixture(scope="module")
def shop_db(tmp_path_factory):
    path = tmp_path_factory.mktemp("shop") / "shop.duckdb"
    con = duckdb.connect(str(path))
    con.execute("create table customers as select i as customer_id, ['EU','US','APAC'][1 + i % 3] as region, "
                "'c' || i as name from range(1, 2001) t(i)")
    con.execute("create table orders as select i as order_id, "
                "case when i % 97 = 0 then null when i % 101 = 0 then 9000 + i else 1 + i % 2000 end as customer_id, "
                "round(10 + (i * 37 % 500) / 3.0, 2) as amount, date '2026-01-01' + (i % 300)::int as day, "
                "case when i % 10 = 0 then 'refunded' else 'paid' end as status from range(1, 20001) t(i)")
    con.execute("create table order_items as select row_number() over () as item_id, o.order_id, "
                "1 + (o.order_id * 7 + k) % 40 as product_id, 1 + k as qty, o.day "
                "from orders o, range(0, 4) r(k) where k < 1 + o.order_id % 4")
    con.execute("create table payments as select row_number() over () as payment_id, order_id, "
                "amount / (1 + (order_id % 5 = 0)::int) as paid from orders, range(0, 2) r(k) "
                "where k = 0 or order_id % 5 = 0")
    con.execute("create table prices as select p as product_id, d0 as valid_from, d1 as valid_to, price "
                "from range(1, 41) t(p), (values (date '2025-01-01', date '2026-06-01', 1.0), "
                "(date '2026-06-01', date '2027-01-01', 1.5)) v(d0, d1, price)")
    con.execute("create table blocked_customers as select customer_id from customers where customer_id % 50 = 0 "
                "union all select null")
    con.execute("create table people as select i as id, 'p' || i as name, 1000 + i as salary from range(10) t(i)")
    con.close()
    return path


@pytest.fixture
def shop(shop_db, tmp_path, state):
    return _settings(tmp_path, shop_db)


def _settings(tmp_path, db, extra=""):
    path = str(db).replace("\\", "/")
    (tmp_path / "gulliver.toml").write_text(f'[connections.shop]\nengine = "duckdb"\npath = "{path}"\n{extra}\n',
                                            encoding="utf-8")
    return load_settings(config_path=tmp_path / "gulliver.toml")


def _rules(result, severity=None):
    return [f["rule"] for f in result["findings"] if severity is None or f["severity"] == severity]


# -- GA001 fan-out and GA003 rows left out: exact numbers ------------------------------------------------------
def test_fan_out_is_measured_with_exact_counts(shop):
    out = verify_answer(shop, FAN)
    assert out["status"] == "fail", out
    fan = next(f for f in out["findings"] if f["rule"] == "GA001")
    assert fan["severity"] == "fail" and fan["name"] == "join-fan-out"
    m = fan["measured"]
    assert (m["near_rows"], m["repeated_rows"], m["max_matches_per_row"], m["extra_rows"]) == (20000, 15000, 4, 30000)
    assert "SUM(o.amount)" in fan["message"] and "order_items" in fan["message"]
    assert "Aggregate order_items i to one row per join value" in fan["fix"] and "EXISTS" in fan["fix"]
    assert answer_check._pct(99994, 100000) == ">99.9%" and answer_check._pct(1, 100000) == "<0.1%"
    dropped = next(f for f in out["findings"] if f["rule"] == "GA003")
    # 206 orders with a NULL customer_id + 196 with an unknown customer (2 of the 198 are also NULL)
    assert dropped["measured"]["unmatched_rows"] == 402 and dropped["measured"]["null_join_value_rows"] == 206
    assert out["queries_run"] == 2 and out["receipt_id"] and out["cost_usd"] == 0
    assert any(line.startswith("GA001 15,000 of 20,000 orders o rows") for line in out["evidence"])
    assert "Do not present this number" in out["next_step"]


def test_the_fixed_query_passes_and_reconciles_with_an_independent_query(shop):
    out = verify_answer(shop, FIXED, grain=["region"], total_column="revenue", against="select sum(amount) from orders")
    assert "GA001" not in _rules(out) and "GA007" not in _rules(out), out["findings"]
    total = next(c for c in out["checks"] if c["check"] == "total")
    assert total["result"] == "match" and total["measured"]["answer_total"] == pytest.approx(1863333.2)
    grain = next(c for c in out["checks"] if c["check"] == "grain")
    assert grain["result"] == "holds" and grain["measured"]["rows"] == 4
    # the LEFT JOIN keeps the orders without a customer: they form a NULL region, which is a warning to explain
    assert _rules(out) == ["GA006"] and out["findings"][0]["severity"] == "warn"
    assert out["findings"][0]["measured"]["rows_with_null_grain"] == 1
    assert out["status"] == "warn"
    assert any("counts each row once" in line for line in out["evidence"])


def test_a_clean_answer_is_ok(shop):
    sql = ("select o.order_id, sum(p.paid) as paid from orders o join payments p on p.order_id = o.order_id "
           "group by o.order_id")
    out = verify_answer(shop, sql, grain=["order_id"], total_column="paid", expect_total=1863333.2, tolerance=1e-6)
    assert out["status"] == "ok", out
    assert out["findings"] == [] and out["not_checked"] == []
    assert "Every measured check passed" in out["verdict"]
    assert any(line.startswith("Grain (order_id): 20,000 rows") for line in out["evidence"])


def test_group_by_the_far_tables_key_is_not_a_fan_out(shop):
    sql = ("select i.item_id, sum(o.amount) as amount from orders o join order_items i on i.order_id = o.order_id "
           "group by i.item_id")
    out = verify_answer(shop, sql)
    assert "GA001" not in _rules(out), out["findings"]
    assert any("per group" in line for line in out["evidence"])


def test_extra_join_conditions_count_for_validity_ranges(shop):
    by_product = ("select sum(i.qty * p.price) as value from order_items i join prices p "
                  "on p.product_id = i.product_id")
    out = verify_answer(shop, by_product)
    assert out["status"] == "ok"   # i.qty * p.price spans both tables: the join is the measure's own grain
    sql = ("select sum(i.qty) as units, sum(p.price) as price_sum from order_items i join prices p "
           "on p.product_id = i.product_id")
    out = verify_answer(shop, sql)
    fan = next(f for f in out["findings"] if f["rule"] == "GA001")
    assert fan["measured"]["max_matches_per_row"] == 2 and "SUM(i.qty)" in fan["message"]
    ranged = sql + " and i.day >= p.valid_from and i.day < p.valid_to"
    out = verify_answer(shop, ranged)
    # each item meets exactly one price period now; a price row still meets many items, so SUM(p.price) repeats
    fans = [f["message"] for f in out["findings"] if f["rule"] == "GA001"]
    assert len(fans) == 1 and "SUM(p.price)" in fans[0] and "SUM(i.qty)" not in fans[0]
    assert any("order_items i rows meets at most one prices p row, so SUM(i.qty) counts each row once" in line
               for line in out["evidence"])


def test_fan_out_inside_a_cte_names_the_cte(shop):
    sql = ("with per_customer as (select o.customer_id, sum(o.amount) as spend from orders o "
           "join payments p on p.order_id = o.order_id group by o.customer_id) "
           "select avg(spend) as avg_spend from per_customer")
    out = verify_answer(shop, sql)
    fan = next(f for f in out["findings"] if f["rule"] == "GA001")
    assert fan["scope"] == "CTE per_customer" and fan["measured"]["repeated_rows"] == 4000


def test_nothing_to_measure_is_said_plainly(shop):
    for sql in ("select status, sum(amount) as revenue from orders group by 1",
                "select max(o.amount) as top from orders o join order_items i on i.order_id = o.order_id",
                "select o.order_id, c.name from orders o join customers c on o.customer_id > c.customer_id limit 5"):
        out = verify_answer(shop, sql)
        assert out["status"] == "ok" and out["queries_run"] == 0, (sql, out)
        assert out["verdict"].startswith("Nothing to measure") and out["findings"] == []


# -- GA002 COUNT(*) ------------------------------------------------------------------------------------------------
def test_count_star_names_what_it_counts_and_fails_on_a_chasm(shop):
    one_to_many = "select count(*) as n from orders o join order_items i on i.order_id = o.order_id"
    out = verify_answer(shop, one_to_many)
    assert out["status"] == "ok"
    assert any("COUNT(*) in the main query counts rows of order_items i" in line for line in out["evidence"])
    chasm = one_to_many + " join payments p on p.order_id = o.order_id"
    out = verify_answer(shop, chasm)
    assert out["status"] == "fail" and _rules(out, "fail") == ["GA002"]
    assert "chasm trap" in out["findings"][0]["message"]


# -- GA004 and GA005 ------------------------------------------------------------------------------------------------
def test_where_on_the_optional_side_makes_a_left_join_inner(shop):
    sql = ("select c.region, sum(o.amount) as revenue from customers c left join orders o "
           "on o.customer_id = c.customer_id where o.status = 'paid' group by 1")
    out = verify_answer(shop, sql)
    assert "GA004" in _rules(out, "warn")
    assert "o.status = 'paid'" in next(f for f in out["findings"] if f["rule"] == "GA004")["message"]
    in_on = sql.replace(" where o.status = 'paid'", " and o.status = 'paid'")
    assert "GA004" not in _rules(verify_answer(shop, in_on))
    anti = ("select count(*) as n from customers c left join orders o on o.customer_id = c.customer_id "
            "where o.order_id is null")
    assert "GA004" not in _rules(verify_answer(shop, anti))


def test_not_in_over_a_subquery_with_null_fails(shop):
    sql = "select sum(amount) as total from orders where customer_id not in (select customer_id from blocked_customers)"
    out = verify_answer(shop, sql)
    assert out["status"] == "fail" and _rules(out) == ["GA005"]
    assert out["findings"][0]["measured"]["null_values"] == 1
    assert "customer_id NOT IN (SELECT customer_id FROM blocked_customers)" in out["findings"][0]["message"]
    clean = sql.replace("from blocked_customers", "from blocked_customers where customer_id is not null")
    out = verify_answer(shop, clean)
    assert out["status"] == "ok" and any("returns no NULL" in line for line in out["evidence"])


# -- GA006 grain and GA007 totals -----------------------------------------------------------------------------------
def test_grain_violation_is_counted(shop):
    sql = ("select o.customer_id, i.product_id, sum(i.qty) as units from orders o "
           "join order_items i on i.order_id = o.order_id group by 1, 2")
    out = verify_answer(shop, sql, grain=["customer_id"])
    bad = next(f for f in out["findings"] if f["rule"] == "GA006" and f["severity"] == "fail")
    assert bad["measured"]["repeated_grain_values"] > 0 and bad["measured"]["max_rows_per_grain_value"] > 1
    assert out["status"] == "fail"


def test_total_mismatch_and_tolerance(shop):
    sql = "select status, sum(amount) as revenue from orders where status = 'paid' group by 1"
    out = verify_answer(shop, sql, total_column="revenue", against="select sum(amount) from orders")
    miss = next(f for f in out["findings"] if f["rule"] == "GA007")
    assert miss["measured"]["difference"] < 0 and out["status"] == "fail"
    assert "the against query" in miss["message"]
    paid = verify_answer(shop, sql, total_column="REVENUE", expect_total=1675000.0, tolerance=0.01)
    assert "GA007" not in _rules(paid), paid["findings"]


# -- what cannot be measured is said, not guessed ------------------------------------------------------------------
def test_unverifiable_join_and_max_checks(shop):
    out = verify_answer(shop, "select sum(o.amount) as a from orders o join customers c on o.customer_id > c.customer_id")
    assert "GA008" in _rules(out, "warn") and out["status"] == "warn"
    out = verify_answer(shop, FAN, max_checks=0)
    assert out["queries_run"] == 0 and out["status"] == "warn"
    assert {n["reason"].split(" (")[0] for n in out["not_checked"]} == {"max_checks"}


def test_a_check_over_budget_is_listed_not_run(shop_db, tmp_path, state):
    s = _settings(tmp_path, shop_db, "[budget]\nmax_bytes = 1")
    out = verify_answer(s, FAN)
    assert out["queries_run"] == 0 and out["status"] == "warn"
    assert out["not_checked"] and all(n["status"] == "block" for n in out["not_checked"])


def test_policy_protected_total_is_refused(shop_db, tmp_path, state):
    s = _settings(tmp_path, shop_db, "[policy]\ndeny_columns = ['salary']")
    out = verify_answer(s, "select name, salary from people", total_column="salary", expect_total=1)
    assert out["status"] == "block" and "salary" in out["error"]


@pytest.mark.parametrize("kwargs,needle", [
    ({"grain": "region"}, "grain must be a list"),
    ({"total_column": "revenue"}, "needs expect_total"),
    ({"expect_total": 3}, "need total_column"),
    ({"total_column": "revenue", "expect_total": 1, "against": "select 1"}, "not both"),
    ({"tolerance": 2}, "tolerance"),
    ({"max_checks": 21}, "max_checks"),
    ({"total_column": "revenue", "expect_total": float("nan")}, "finite"),
    ({"grain": ["nope"]}, "Not an output column"),
])
def test_bad_arguments_are_errors(shop, kwargs, needle):
    out = verify_answer(shop, FIXED, **kwargs)
    assert out["status"] == "error" and needle in out["error"]


def test_writes_and_unsafe_reads_are_refused(shop):
    assert verify_answer(shop, "delete from orders")["status"] in ("error", "block")
    blocked = verify_answer(shop, "select * from read_csv('gulliver.toml')")
    assert blocked["status"] == "block"
    assert verify_answer(shop, "  ")["status"] == "error"


# -- analysis without a database ------------------------------------------------------------------------------------
def test_analysis_finds_joins_and_measures():
    from sqlglot import parse_one

    tree, why = qualified(parse_one(FAN, read="duckdb"), "duckdb", {})
    assert tree is not None, why
    (scope,) = analyze(tree, "duckdb")
    assert [(j.prior, j.joined) for j in scope.joins] == [("o", "i"), ("o", "c")]
    assert [(m.text, m.kind) for m in scope.measures] == [("SUM(o.amount)", "values")]
    sql = answer_check.join_sql(scope, scope.joins[0], True, [], None, "duckdb", unmatched=True)
    assert "gv_fan" in sql and "NOT EXISTS" in sql
    assert set(RULES) == {f"GA00{i}" for i in range(1, 9)}


# -- CLI and MCP ----------------------------------------------------------------------------------------------------
def test_cli_text_json_and_exit_codes(shop_db, tmp_path, state, capsys):
    _settings(tmp_path, shop_db)
    cfg = str(tmp_path / "gulliver.toml")
    assert main(["--config", cfg, "verify-answer", FAN]) == 4
    text = capsys.readouterr().out
    assert text.startswith("fail: Do not trust this answer yet") and "fix (GA001)" in text
    assert main(["--config", cfg, "verify-answer", FIXED, "--grain", "region", "--total", "revenue",
                 "--against", "select sum(amount) from orders", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "warn" and data["total"]["column"] == "revenue"
    sql_file = tmp_path / "answer.sql"
    sql_file.write_text(FAN, encoding="utf-8")
    assert main(["--config", cfg, "verify-answer", "-f", str(sql_file), "--max-checks", "0", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["queries_run"] == 0


def test_mcp_tool_and_prompt(shop_db, tmp_path, state, monkeypatch):
    from mcp import Client

    from gulliver import mcp_server

    _settings(tmp_path, shop_db)
    monkeypatch.setitem(mcp_server._ARGS, "config", str(tmp_path / "gulliver.toml"))
    monkeypatch.setitem(mcp_server._ARGS, "dsn", None)

    async def go():
        async with Client(mcp_server.build_server()) as client:
            res = await client.call_tool("gulliver_verify_answer", {"sql": FAN, "grain": ["region"]})
            bad = await client.call_tool("gulliver_verify_answer", {"sql": FAN, "totl": "x"})
            prompt = await client.get_prompt("verified-answer", {"question": "Revenue per region?",
                                                                 "grain": "region"})
            return res, bad, prompt.messages[0].content.text

    res, bad, text = asyncio.run(go())
    data = res.structured_content
    assert res.is_error is False and data["status"] == "fail" and "GA001" in _rules(data)
    assert bad.is_error is True and "total_column" in bad.structured_content["valid_arguments"]
    assert "gulliver_verify_answer with the same SQL with grain = [region]" in text


@pytest.mark.parametrize("dialect", ["duckdb", "postgres", "bigquery", "snowflake"])
def test_measuring_sql_is_valid_in_every_dialect(dialect):
    import sqlglot

    sql = ("with recent as (select * from orders where day > date '2026-01-01') select c.region, sum(o.amount) as "
           "revenue from recent o join order_items i on i.order_id = o.order_id and i.day >= o.day join customers c "
           "on c.customer_id = o.customer_id where c.region <> 'EU' group by c.region")
    source = sqlglot.transpile(sql, read="duckdb", write=dialect)[0]
    tree, why = qualified(sqlglot.parse_one(source, read=dialect), dialect, {})
    assert tree is not None, why
    (scope,) = [s for s in analyze(tree, dialect) if s.name == "main query"]
    root = tree.args.get("with_") or tree.args.get("with")
    ctes = [c.sql(dialect=dialect) for c in root.expressions]
    assert len(scope.joins) == 2 and len(scope.joins[0].cross) == 1      # i.day >= o.day stays in the check
    for jn in scope.joins:
        for near_is_prior in (True, False):
            generated = answer_check.join_sql(scope, jn, near_is_prior, ctes, root, dialect, unmatched=True)
            assert sqlglot.parse_one(generated, read=dialect) is not None
