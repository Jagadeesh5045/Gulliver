"""gulliver test: a model on fixture rows in a private in-memory DuckDB."""

from __future__ import annotations

import asyncio
import json

import pytest

from gulliver import modeltest
from gulliver.cli import main
from gulliver.mcp_server import build_server

MODEL = """{{ config(materialized='table') }}
select u.country, count(*) as orders, sum(o.amount) as revenue, max(o.ts) as last_ts
from {{ ref('orders') }} o join {{ source('raw', 'users') }} u using (user_id)
where o.status = 'paid'
group by 1
"""
ORDERS = ("order_id,user_id,amount,status,ts\n1,1,10.5,paid,2026-01-01 10:00:00\n2,1,5,paid,2026-01-02\n"
          "3,2,7,open,2026-01-03\n4,3,,paid,2026-01-04\n")
USERS = "user_id,country\n1,NL\n2,DE\n3,DE\n"
EXPECTED = "country,orders,revenue,last_ts\nNL,2,15.50,2026-01-02 00:00:00\nDE,1,,2026-01-04\n"


@pytest.fixture
def files(tmp_path):
    (tmp_path / "model.sql").write_text(MODEL, encoding="utf-8")
    (tmp_path / "orders.csv").write_text(ORDERS, encoding="utf-8")
    (tmp_path / "users.csv").write_text(USERS, encoding="utf-8")
    (tmp_path / "expected.csv").write_text(EXPECTED, encoding="utf-8")
    return tmp_path


def run(given, expect=None, sql=MODEL, **kw):
    fixtures = [modeltest.parse_csv(text, name) for name, text in given.items()]
    expected = modeltest.parse_csv(expect, "expected") if expect is not None else None
    return modeltest.run_test(sql, fixtures, expected, **kw)


def test_pass_and_inferred_types():
    r = run({"orders": ORDERS, "raw.users": USERS}, EXPECTED)
    assert r["status"] == "ok" and r["passed"] is True and r["actual_rows"] == 2 and r["expected_rows"] == 2
    assert r["fixtures"]["orders"] == {"order_id": "BIGINT", "user_id": "BIGINT", "amount": "DOUBLE",
                                       "status": "VARCHAR", "ts": "TIMESTAMP"}
    assert [c["name"] for c in r["columns"]] == ["country", "orders", "revenue", "last_ts"]
    # the short name of a source table is enough, and row order in the expected file does not count
    lines = EXPECTED.splitlines()
    assert run({"orders": ORDERS, "users": USERS}, "\n".join([lines[0], lines[2], lines[1]]))["passed"] is True


def test_fail_lists_rows_and_changed_cells_by_key():
    wrong = "country,orders,revenue,last_ts\nNL,2,16,2026-01-02\nDE,1,,2026-01-04\nFR,1,1,2026-01-01\n"
    r = run({"orders": ORDERS, "users": USERS}, wrong, key=["country"])
    assert r["status"] == "fail" and r["diff"] == {"missing": 1, "unexpected": 0, "changed": 1}
    assert r["missing_rows"][0]["country"] == "FR"
    assert r["changed_rows"] == [{"key": {"country": "NL"},
                                  "differences": {"revenue": {"expected": "16.0", "actual": "15.5"}}}]
    plain = run({"orders": ORDERS, "users": USERS}, wrong)
    assert plain["diff"] == {"missing": 2, "unexpected": 1, "changed": 0}
    assert plain["unexpected_rows"][0]["revenue"] == "15.5" and "--key" in plain["next_step"]
    assert run({"orders": ORDERS, "users": USERS}, wrong, key=["nope"])["status"] == "error"


def test_a_decimal_expectation_is_not_rounded_to_fit_an_integer_result():
    sql = "select id, n from t"
    r = run({"t": "id,n\n1,16\n"}, "id,n\n1,15.5\n", sql=sql)
    assert r["status"] == "fail"
    assert run({"t": "id,n\n1,16\n"}, "id,n\n1,16.0\n", sql=sql)["status"] == "ok"   # 16 and 16.0 are equal


def test_duplicates_count_and_nulls_match():
    sql = "select a, b from t"
    given = {"t": "a,b\n1,\n1,\n2,x\n"}
    assert run(given, "a,b\n1,\n1,\n2,x\n", sql=sql)["passed"] is True
    r = run(given, "a,b\n1,\n2,x\n", sql=sql)
    assert r["status"] == "fail" and r["diff"]["unexpected"] == 1 and r["unexpected_rows"] == [{"a": "1", "b": None}]


def test_column_differences():
    r = run({"t": "a,b\n1,2\n"}, "a,c\n1,2\n", sql="select a, b from t")
    assert r["status"] == "fail"
    assert r["column_differences"] == {"missing_in_actual": ["c"], "not_expected": ["b"]}


def test_header_types_and_all_null_columns():
    sql = "select id, amount * 2 as double_amount, upper(name) as name, d + interval 1 day as next_day from t"
    given = {"t": 'id,"amount:DECIMAL(10,2)",name,d\n1,1.10,,\n2,,,\n'}
    r = run(given, "id,double_amount,name,next_day\n1,2.20,,\n2,,,\n", sql=sql)
    assert r["status"] == "ok", r
    assert r["fixtures"]["t"]["amount"] == "DECIMAL(10,2)" and r["fixtures"]["t"]["name"] == "VARCHAR"
    bad = modeltest.for_agent("select 1", given_rows={"t": [{"a:DROP TABLE x; --": 1}]})
    assert bad["status"] == "error" and "unreadable type" in bad["error"]


def test_values_that_only_look_numeric_stay_text():
    r = run({"t": "code,flag,n\n007,1,1e3\nA1,0,2\n"}, sql="select code, flag, n from t")
    assert r["fixtures"]["t"] == {"code": "VARCHAR", "flag": "BIGINT", "n": "DOUBLE"}
    assert run({"t": "d\n2026-02-30\n"}, sql="select d from t")["fixtures"]["t"] == {"d": "VARCHAR"}


def test_no_expectation_returns_actual_rows():
    r = run({"orders": ORDERS, "users": USERS})
    assert r["status"] == "ok" and "passed" not in r and r["truncated"] is False
    assert r["actual"] == [{"country": "DE", "orders": "1", "revenue": None, "last_ts": "2026-01-04 00:00:00"},
                           {"country": "NL", "orders": "2", "revenue": "15.5", "last_ts": "2026-01-02 00:00:00"}]
    assert "nothing was compared" in r["next_step"]


def test_errors_say_what_to_do():
    r = run({"orders": ORDERS})
    assert r["status"] == "error" and r["missing"] == ["raw.users"] and "--generate" in r["next_step"]
    assert "not a single SELECT" in run({}, sql="drop table x")["error"]
    assert "table function or a file" in run({}, sql="select * from read_csv('/etc/passwd')")["error"]
    assert "failed on the fixtures" in run({"t": "a\n1\n"}, sql="select nope from t")["error"]
    extra = run({"t": "a\n1\n", "other": "b\n2\n"}, sql="select a from t")
    assert extra["status"] == "ok" and "other" in extra["notes"][0]
    with pytest.raises(modeltest.FixtureError, match="line 3 has 1 cells"):
        modeltest.parse_csv("a,b\n1,2\n3\n", "t")
    with pytest.raises(modeltest.FixtureError, match="used twice"):
        modeltest.parse_csv("a,A\n1,2\n", "t")
    with pytest.raises(modeltest.FixtureError, match="empty"):
        modeltest.parse_csv("", "t")


def test_only_small_csv_files_are_read(tmp_path, monkeypatch):
    secret = tmp_path / "notes.txt"
    secret.write_text("a\n1\n", encoding="utf-8")
    r = modeltest.for_agent("select a from notes", given=[str(secret)])
    assert r["status"] == "error" and ".csv" in r["error"]
    missing = modeltest.for_agent("select a from t", given=[f"t={tmp_path / 'missing.csv'}"])
    assert missing["status"] == "error"
    monkeypatch.setattr(modeltest, "MAX_FIXTURE_BYTES", 10)
    big = tmp_path / "t.csv"
    big.write_text("a\n" + "1\n" * 50, encoding="utf-8")
    assert "larger than" in modeltest.for_agent("select a from t", given=[str(big)])["error"]
    twice = modeltest.for_agent("select a from t", given_rows={"t": [{"a": 1}], "T": [{"a": 2}]})
    assert twice["status"] == "error" and "twice" in twice["error"]


def test_other_dialects_are_translated_or_refused():
    r = run({"t": "a,ts\n1,2026-01-01 00:00:00\n"}, "a,d\n1,2026-01-01\n",
            sql="select a, date_trunc(ts, day) as d from `proj.ds.t`", dialect="bigquery")
    assert r["status"] == "ok", r
    assert "Translated from bigquery" in r["notes"][0]


def test_generate_is_deterministic_and_passes_its_own_test(tmp_path):
    a = modeltest.generate(MODEL, seed=3)
    b = modeltest.generate(MODEL, seed=3)
    assert a == b and a["status"] == "ok"
    assert set(a["files"]) == {"orders.csv", "raw.users.csv", "expected.csv"} and a["tables"]["raw.users"] == "raw.users.csv"
    assert all(len(text.splitlines()) <= 9 for name, text in a["files"].items() if name != "expected.csv")
    written = modeltest.write_generated(a, str(tmp_path / "fx"))
    assert len(written["written"]) == 3 and "files" not in written and "--expect" in written["command"]
    again = modeltest.for_agent(MODEL, given=[f"orders={tmp_path / 'fx' / 'orders.csv'}",
                                              f"raw.users={tmp_path / 'fx' / 'raw.users.csv'}"],
                                expect=str(tmp_path / "fx" / "expected.csv"))
    assert again["status"] == "ok" and again["passed"] is True
    assert modeltest.generate("select random() as r from t")["status"] == "error"


def test_cli(files, state, capsys):
    base = ["test", str(files / "model.sql"), "--given", str(files / "orders.csv"),
            "--given", f"raw.users={files / 'users.csv'}"]
    assert main([*base, "--expect", str(files / "expected.csv")]) == 0
    assert capsys.readouterr().out.startswith("PASS: 2 actual row(s), 2 expected")
    (files / "wrong.csv").write_text("country,orders,revenue,last_ts\nNL,3,15.5,2026-01-02\nDE,1,,2026-01-04\n",
                                     encoding="utf-8")
    assert main([*base, "--expect", str(files / "wrong.csv"), "--key", "country"]) == 4
    out = capsys.readouterr().out
    assert out.startswith("FAIL") and "changed [country=NL]: orders: expected 3, got 2" in out
    assert main([*base, "--expect", str(files / "wrong.csv"), "--json"]) == 4
    assert json.loads(capsys.readouterr().out)["status"] == "fail"
    assert main([*base, "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["actual"]) == 2
    out_dir = files / "generated"
    assert main(["test", str(files / "model.sql"), "--generate", str(out_dir), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert sorted(p.name for p in out_dir.iterdir()) == ["expected.csv", "orders.csv", "raw.users.csv"]
    assert len(data["written"]) == 3
    assert main(["test", str(files / "model.sql"), "--given", str(files / "orders.csv")]) == 1


def test_mcp_tool_with_inline_rows(state):
    async def call(args):
        result = await build_server().call_tool("gulliver_test", args)
        return json.loads(result[0].text) if isinstance(result, list) else result.structured_content

    args = {"sql": "select country, count(*) as n from {{ ref('users') }} group by 1",
            "given_rows": {"users": [{"id": 1, "country": "NL"}, {"id": 2, "country": "NL"}, {"id": 3, "country": None}]}}
    ok = asyncio.run(call({**args, "expect_rows": [{"country": "NL", "n": 2}, {"country": None, "n": 1}]}))
    assert ok["status"] == "ok" and ok["passed"] is True
    bad = asyncio.run(call({**args, "expect_rows": [{"country": "NL", "n": 3}], "key": ["country"]}))
    assert bad["status"] == "fail" and bad["changed_rows"][0]["differences"]["n"] == {"expected": "3", "actual": "2"}
    gen = asyncio.run(call({"sql": args["sql"], "generate": True}))
    assert gen["status"] == "ok" and "expected.csv" in gen["files"]
    assert asyncio.run(call({"sql": "select 1 as x", "expect_rows": []}))["status"] == "error"
