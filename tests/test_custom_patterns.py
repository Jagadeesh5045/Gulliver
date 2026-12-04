"""[policy.patterns] and deny_columns: the user's own recognizers feeding the result guard."""

import time

import duckdb
import pytest

from gulliver import core, custom_patterns, guard
from gulliver.config import ConfigError, Connection, load_settings

TICKET_KEY = "tk_live_" + "9f8e7d6c5b4a3210"       # built at runtime; only its shape matters


@pytest.fixture
def hr(tmp_path, state):
    db = tmp_path / "hr.duckdb"
    con = duckdb.connect(str(db))
    con.execute(f"""
        create table people as select * from (values
          (1, 'EMP-000123', 5200, 'see ticket {TICKET_KEY} please', 'ok'),
          (2, 'EMP-004567', 6100, 'nothing here', 'ok'),
          (3, 'EMP-089012', 4800, 'call me', 'ok')
        ) t(id, ref, salary, note, state)
    """)
    con.close()
    return db


def _settings(tmp_path, db, extra: str):
    (tmp_path / "gulliver.toml").write_text(
        f"[connections.hr]\nengine = 'duckdb'\npath = '{db.as_posix()}'\n{extra}\n", encoding="utf-8")
    return load_settings(config_path=tmp_path / "gulliver.toml")


def _policy(patterns=None, **more):
    return guard.policy_for(Connection("c", "duckdb", {"policy": {"patterns": patterns or {}, **more}}))


def test_a_pattern_tags_a_column_and_masks_it(tmp_path, hr):
    s = _settings(tmp_path, hr, "[policy.patterns.employee_id]\nregex = 'EMP-[0-9]{6}'\naction = 'mask'")
    res = core.run(s, "select id, ref, state from people order by id")
    assert [r["ref"] for r in res["preview"]] == ["[masked:pii:employee_id]"] * 3
    assert [r["state"] for r in res["preview"]] == ["ok"] * 3
    assert "EMP-000123" not in str(res)


def test_without_the_pattern_the_column_is_plain(tmp_path, hr):
    res = core.run(_settings(tmp_path, hr, ""), "select ref from people order by id")
    assert res["preview"][0]["ref"] == "EMP-000123"


def test_a_pattern_without_action_follows_its_kind(tmp_path, hr):
    s = _settings(tmp_path, hr, "[connections.hr.policy]\npii = 'hash'\n"
                                "[policy.patterns.employee_id]\nregex = 'EMP-[0-9]{6}'")
    res = core.run(s, "select ref from people order by id")
    assert all(r["ref"].startswith("hash:") for r in res["preview"])


def test_a_secret_pattern_is_masked_inside_longer_text(tmp_path, hr):
    s = _settings(tmp_path, hr, "[policy.patterns.ticket_key]\nregex = 'tk_live_[0-9a-f]{16}'\nkind = 'secret'")
    res = core.run(s, "select note from people order by id")
    assert TICKET_KEY not in str(res)
    assert res["preview"][0]["note"] == "see ticket [masked:secret:ticket_key] please"
    assert res["preview"][1]["note"] == "nothing here"


def test_deny_columns_blocks_the_query_and_keeps_aggregates(tmp_path, hr):
    s = _settings(tmp_path, hr, "[policy]\ndeny_columns = ['Salary']")
    for sql in ("select salary from people", "select * from people", "select salary + 1 as x from people"):
        assert core.run(s, sql)["status"] == "block", sql
    assert core.run(s, "select count(salary) as n from people")["status"] != "block"
    assert core.run(s, "select id from people")["status"] != "block"


def test_deny_list_wins_over_a_looser_column_entry():
    p = _policy(columns={"salary": "allow"}, deny_columns=["salary", "hr.people.ref"])
    assert p.columns == {"salary": "deny", "hr.people.ref": "deny"}


def test_connection_policy_and_global_policy_are_merged(tmp_path, hr):
    s = _settings(tmp_path, hr, "[connections.hr.policy]\ndeny_columns = ['salary']\n"
                                "[connections.hr.policy.patterns.employee_id]\nregex = 'EMP-[0-9]{6}'\n"
                                "action = 'deny'\n"
                                "[policy]\ndeny_columns = ['note']\n"
                                "[policy.patterns.employee_id]\nregex = 'never'\n"
                                "[policy.patterns.other]\nregex = 'X[0-9]{3}'")
    policy = guard.policy_for(s.connections["hr"])
    assert {p.name: p.regex.pattern for p in policy.patterns} == {"employee_id": "EMP-[0-9]{6}", "other": "X[0-9]{3}"}
    assert policy.columns == {"note": "deny", "salary": "deny"}
    assert policy.category_action("pii:employee_id")[0] == "deny"


def test_kind_and_category_of_a_custom_pattern():
    p = _policy({"badge": {"regex": "B[0-9]{4}", "kind": "secret"}, "ref": "R[0-9]{4}"})
    assert guard.category_from_value("B1234", p.patterns) == "secret:badge"
    assert guard.category_from_value("R1234", p.patterns) == "pii:ref"
    assert guard.category_from_value("xB1234", p.patterns) is None
    assert guard.kind_of("secret:badge") == "secret" and guard.kind_of("pii:ref") == "pii"
    assert guard.category_from_value("ann@example.com", p.patterns) == "email"       # built-ins still work
    assert ("secret:badge", p.patterns[0].regex) in p.secret_shapes


@pytest.mark.parametrize("regex", ["(a+)+$", "(x|x)*y", "([a-z]+)*[0-9]", "^(a|aa)+$", "(.*a){12}"])
def test_a_slow_regex_is_refused_at_config_load_and_quickly(tmp_path, hr, regex):
    started = time.perf_counter()
    with pytest.raises(ConfigError, match="too slow"):
        _settings(tmp_path, hr, f"[policy.patterns.bad]\nregex = '{regex}'")
    assert time.perf_counter() - started < 10


def test_a_slow_regex_in_a_connection_policy_is_also_refused_at_load(tmp_path, hr):
    with pytest.raises(ConfigError, match=r"connections\.hr\.policy\.patterns\.bad.*too slow"):
        _settings(tmp_path, hr, "[connections.hr.policy.patterns.bad]\nregex = '(a+)+$'")


@pytest.mark.parametrize("regex", ["EMP-[0-9]{6}", "[A-Z]{2}[0-9]{2}-[a-f0-9]{8,32}", "tk_live_[0-9a-f]{16}",
                                   r"NL[0-9]{9}B[0-9]{2}", r"\d{3}-\d{2}-\d{4}"])
def test_bounded_patterns_pass_the_probe(regex):
    assert custom_patterns.probe(custom_patterns._compile(regex)) is None


@pytest.mark.parametrize("extra, message", [
    ("[policy.patterns.bad]\nregex = '('", "does not compile"),
    ("[policy.patterns.bad]\nregex = 'a*'", "matches empty"),
    ("[policy.patterns.bad]\nregex = '" + "a" * 301 + "'", "limit is 300"),
    ("[policy.patterns.Bad-Name]\nregex = 'abc'", "name must be"),
    ("[policy.patterns.bad]\nregex = 'abc'\nkind = 'other'", "use pii or secret"),
    ("[policy.patterns.bad]\nregex = 'abc'\naction = 'encrypt'", "action"),
    ("[policy.patterns.bad]\nregex = 'abc'\nflags = 'i'", "Unknown keys"),
    ("[policy.patterns.bad]\nkind = 'pii'", "non-empty string"),
    ("[policy]\ndeny_columns = 'salary'", "list of column names"),
    ("[policy]\ndeny_columns = ['sal*']", "wildcards are not supported"),
    ("[policy]\npii = 'mask'", r"Unknown keys in \[policy\]"),
])
def test_bad_policy_config_is_a_config_error(tmp_path, hr, extra, message):
    with pytest.raises(ConfigError, match=message):
        _settings(tmp_path, hr, extra)


def test_inspect_sensitive_scan_uses_the_patterns(tmp_path, hr):
    s = _settings(tmp_path, hr, "[policy.patterns.employee_id]\nregex = 'EMP-[0-9]{6}'")
    res = guard.inspect_sensitive(s, table="people", scan_rows=10)
    assert "pii:employee_id" in str(res) and "EMP-000123" not in str(res)
