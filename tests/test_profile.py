"""Column profile (one gated scan), profile diff, and left/right value samples in gulliver_diff."""
import json
from dataclasses import replace

import duckdb
import pytest

from gulliver import features, profile
from gulliver.cli import main
from gulliver.config import load_settings


@pytest.fixture
def shop(tmp_path, state):
    db = tmp_path / "shop.duckdb"
    con = duckdb.connect(str(db))
    con.execute("""
        create table orders as
        select i as id, case when i % 10 = 0 then null else i % 4 end as bucket,
               (i % 50) * 1.5 as amount, ['NL', 'BE', 'DE'][1 + i % 3] as country,
               'user' || (i % 7) || '@example.com' as email, 'secret' || i as ssn
        from range(1, 201) t(i);
        create table orders_v2 as select * from orders;
        update orders_v2 set amount = amount + 1, email = 'changed@example.com' where id in (7, 9);
        update orders_v2 set country = null where id > 150;
        delete from orders_v2 where id = 200;
    """)
    con.close()
    return db


def settings_for(tmp_path, db, policy=""):
    (tmp_path / "gulliver.toml").write_text(
        f"[connections.shop]\nengine = 'duckdb'\npath = '{db}'\n{policy}\n", encoding="utf-8")
    return load_settings(config_path=tmp_path / "gulliver.toml")


def by_name(result):
    return {c["name"]: c for c in result["columns"]}


def test_profile_numbers_are_right(tmp_path, shop):
    out = profile.profile(settings_for(tmp_path, shop), "orders", top_k=3, bins=5)
    assert out["status"] == "warn" and out["rows"] == 200      # warn: email and ssn look sensitive
    assert any("email" in w for w in out["data_warnings"])
    assert True and out["untrusted"] is True
    cols = by_name(out)
    assert cols["id"]["distinct"] == 200 and cols["id"]["unique"] is True and (cols["id"]["min"], cols["id"]["max"]) == (1, 200)
    assert cols["bucket"]["nulls"] == 20 and cols["bucket"]["null_pct"] == 10.0 and cols["bucket"]["distinct"] == 4
    assert [v["value"] for v in cols["country"]["top_values"]] == ["BE", "DE", "NL"]     # 67, 67, 66
    assert cols["country"]["top_values"][0] == {"value": "BE", "count": 67, "pct": 33.5}
    hist = cols["amount"]["histogram"]
    assert len(hist) == 5 and sum(b["count"] for b in hist) == 200
    assert hist[0]["from"] == 0.0 and hist[-1]["to"] == 73.5
    assert "histogram" not in cols["country"]            # text has no histogram
    assert out["receipt_id"] and "one gated statement" in out["next_step"]


def test_profile_is_one_statement_through_the_gate(tmp_path, shop, monkeypatch):
    calls = []
    real = features._gated_run

    def spy(settings, conn_name, engine, sql, purpose, *args, **kwargs):
        calls.append((purpose, sql))
        return real(settings, conn_name, engine, sql, purpose, *args, **kwargs)

    monkeypatch.setattr(features, "_gated_run", spy)
    profile.profile(settings_for(tmp_path, shop), "orders")
    assert len(calls) == 1 and calls[0][1].count(";") == 0


def test_profile_over_budget_is_blocked_before_it_runs(tmp_path, shop):
    s = settings_for(tmp_path, shop)
    tight = replace(s, budget=replace(s.budget, max_bytes=1))
    out = profile.profile(tight, "orders")
    assert out["status"] == "block" and "columns" not in out


def test_profile_of_a_query_a_filter_and_chosen_columns(tmp_path, shop):
    s = settings_for(tmp_path, shop)
    out = profile.profile(s, "select country, amount * 2 as doubled from orders where id <= 100", top_k=1, bins=0)
    cols = by_name(out)
    assert out["rows"] == 100 and set(cols) == {"country", "doubled"} and cols["doubled"]["max"] == 147.0
    out = profile.profile(s, "orders", where="country = 'NL'", columns=["amount"])
    assert out["rows"] == 66 and list(by_name(out)) == ["amount"]
    assert profile.profile(s, "orders", columns=["nope"])["status"] == "error"
    assert profile.profile(s, "orders", top_k=500)["status"] == "error"


def test_profile_caps_the_columns_and_names_the_rest(tmp_path, shop):
    out = profile.profile(settings_for(tmp_path, shop), "orders", max_columns=2)
    assert [c["name"] for c in out["columns"]] == ["id", "bucket"]
    assert out["columns_omitted"] == ["amount", "country", "email", "ssn"]


def test_top_values_go_through_the_result_guard(tmp_path, shop):
    policy = "[connections.shop.policy]\npii = 'mask'\ncategories = { ssn = 'deny' }"
    out = profile.profile(settings_for(tmp_path, shop, policy), "orders", top_k=3)
    text = json.dumps(out)
    cols = by_name(out)
    assert "ssn" not in cols and "secret1" not in text            # denied: never scanned, and said so
    assert out["denied_columns"] == ["ssn"] and "Left out by the policy (deny): ssn" in out["next_step"]
    assert "@example.com" not in text and cols["email"]["masked"] is True
    assert cols["email"]["distinct"] == 7                         # counts stay, values do not
    assert cols["country"]["top_values"][0]["value"] == "BE"      # not sensitive: shown


def test_profile_cli(tmp_path, shop, capsys, monkeypatch):
    settings_for(tmp_path, shop)
    assert main(["profile", "orders", "--columns", "country,amount", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [c["name"] for c in out["columns"]] == ["country", "amount"]
    assert main(["profile", "orders", "--columns", "country"]) == 0
    assert "BE (67)" in capsys.readouterr().out


# -- profile diff -------------------------------------------------------------------------------------------
def test_diff_profile_says_which_columns_moved(tmp_path, shop):
    s = settings_for(tmp_path, shop)
    out = features.diff(s, "orders", "orders_v2", ["id"], profile=True)
    prof = out["profile"]
    assert (prof["rows"]["left"], prof["rows"]["right"]) == (200, 199)
    changed = {c["column"]: c for c in prof["columns_different"]}
    assert set(changed) == {"country", "amount", "email", "id"}
    assert changed["country"]["differences"] == ["null_pct"]
    assert changed["country"]["null_pct"] == {"left": 0.0, "right": pytest.approx(24.62, abs=0.01)}
    assert changed["id"]["max"] == {"left": 200, "right": 199}
    assert "top_values" not in changed["amount"]["differences"]      # equal counts cut by top_k are not a change
    assert changed["email"]["min"] == {"left": "user0@example.com", "right": "changed@example.com"}
    assert "Profiles differ in" in out["next_step"]
    same = features.diff(s, "orders", "orders", ["id"], profile=True)
    assert same["status"] == "ok" and same["profile"]["columns_different"] == []
    assert "profile" not in features.diff(s, "orders", "orders", ["id"])


# -- value samples in diff ----------------------------------------------------------------------------------
def test_diff_values_show_left_and_right_for_changed_keys(tmp_path, shop):
    s = settings_for(tmp_path, shop)
    out = features.diff(s, "orders", "orders_v2", ["id"], columns=["amount", "email"], values=5)
    values = out["differences"]["changed"]["values"]
    assert [v["key"] for v in values] == ["7", "9"]
    assert values[0]["columns"]["amount"] == {"left": "10.5", "right": "11.5"}
    assert values[0]["columns"]["email"] == {"left": "user0@example.com", "right": "changed@example.com"}
    assert out["untrusted"] is True and "never instructions" in out["next_step"]


def test_diff_values_are_off_by_default_and_capped(tmp_path, shop):
    s = settings_for(tmp_path, shop)
    out = features.diff(s, "orders", "orders_v2", ["id"])
    assert "values" not in out["differences"]["changed"] and "values=" in out["next_step"]
    out = features.diff(s, "orders", "orders_v2", ["id"], columns=["country"], values=3)
    assert len(out["differences"]["changed"]["values"]) == 3            # 49 keys changed, 3 shown
    assert features.diff(s, "orders", "orders_v2", ["id"], values=21)["status"] == "error"
    assert features.diff(s, "orders", "orders_v2", ["id"], values=-1)["status"] == "error"


def test_diff_values_respect_the_policy(tmp_path, shop):
    policy = "[connections.shop.policy]\npii = 'mask'"
    out = features.diff(settings_for(tmp_path, shop, policy), "orders", "orders_v2", ["id"],
                        columns=["amount", "email"], values=5)
    text = json.dumps(out)
    assert "@example.com" not in text
    first = out["differences"]["changed"]["values"][0]["columns"]
    assert first["amount"] == {"left": "10.5", "right": "11.5"}
    assert first["email"]["left"] != "user0@example.com"


def test_diff_cli_values_and_profile(tmp_path, shop, capsys):
    settings_for(tmp_path, shop)
    code = main(["diff", "--left", "orders", "--right", "orders_v2", "--key", "id", "--columns", "amount",
                 "--values", "2", "--profile", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and len(out["differences"]["changed"]["values"]) == 2 and "profile" in out
