"""Anomaly checks over a check's own history: median/MAD band on volume, NULL rate and freshness."""

import json

import duckdb
import pytest

from gulliver import anomaly
from gulliver.checks import parse_check_config
from gulliver.cli import main
from gulliver.config import ConfigError, load_settings
from gulliver.features import check


def _runs(values, metric="volume"):
    return [{"at": f"2026-01-{i + 1:02d}T00:00:00Z", "metrics": {metric: v}} for i, v in enumerate(values)]


def _one(outcomes, name):
    return next(o for o in outcomes if o["check"] == name)


def test_a_value_inside_the_band_passes_and_one_outside_fails():
    runs = _runs([1000, 1010, 990, 1005, 995, 1002, 998])
    ok = _one(anomaly.detect(runs, {"volume": 1012.0}), "anomaly_volume")
    assert ok["passed"] and ok["low"] < 1000 < ok["high"] and ok["runs"] == 7
    low = _one(anomaly.detect(runs, {"volume": 400.0}), "anomaly_volume")
    assert not low["passed"] and "below the usual range" in low["message"]
    high = _one(anomaly.detect(runs, {"volume": 5000.0}), "anomaly_volume")
    assert not high["passed"] and "above" in high["message"]


def test_one_bad_day_in_the_history_does_not_move_the_band():
    clean = anomaly.band([1000, 1010, 990, 1005, 995, 1002, 998], "volume")
    dirty = anomaly.band([1000, 1010, 990, 1005, 995, 1002, 5], "volume")
    assert abs(clean["median"] - dirty["median"]) <= 5 and dirty["high"] < 1100


def test_too_little_history_is_learning_not_a_verdict():
    out = _one(anomaly.detect(_runs([10, 10, 10]), {"volume": 99999.0}), "anomaly_volume")
    assert out["passed"] and out["learning"] and out["runs"] == 3


def test_a_history_that_never_varied_still_has_a_band():
    runs = _runs([1000] * 10)
    assert _one(anomaly.detect(runs, {"volume": 1020.0}), "anomaly_volume")["passed"]       # within 1% x 3.5
    assert not _one(anomaly.detect(runs, {"volume": 1100.0}), "anomaly_volume")["passed"]


def test_null_rate_and_freshness_only_flag_the_bad_direction():
    nulls = _runs([2.0, 2.1, 1.9, 2.0, 2.2, 1.8], "null_rate:email")
    assert _one(anomaly.detect(nulls, {"null_rate:email": 0.0}), "anomaly_null_rate")["passed"]
    worse = _one(anomaly.detect(nulls, {"null_rate:email": 30.0}), "anomaly_null_rate")
    assert not worse["passed"] and worse["column"] == "email"
    age = _runs([1.0, 1.2, 0.9, 1.1, 1.0, 1.05], "freshness:ts")
    assert _one(anomaly.detect(age, {"freshness:ts": 0.1}), "anomaly_freshness")["passed"]
    assert not _one(anomaly.detect(age, {"freshness:ts": 30.0}), "anomaly_freshness")["passed"]


def test_detect_is_deterministic_and_ignores_damaged_history_values():
    runs = _runs([100, 101, 99, 100, 102, 98]) + [{"at": "x", "metrics": {"volume": "many"}},
                                                  {"at": "y", "metrics": {"volume": float("nan")}}]
    first = anomaly.detect(runs, {"volume": 100.0, "null_rate:a": 1.0})
    assert first == anomaly.detect(runs, {"volume": 100.0, "null_rate:a": 1.0})
    assert _one(first, "anomaly_volume")["runs"] == 6


def test_history_file_keeps_the_last_n_runs_and_survives_damage(tmp_path):
    path = tmp_path / "checks" / "k.history.json"
    runs = []
    for i in range(8):
        anomaly.save(path, runs, {"volume": float(i)}, f"t{i}", keep=5)
        runs = anomaly.load(path)
    assert [r["metrics"]["volume"] for r in runs] == [3.0, 4.0, 5.0, 6.0, 7.0]
    path.write_text("{not json", encoding="utf-8")
    assert anomaly.load(path) == []
    path.write_text(json.dumps({"runs": [1, {"metrics": 3}, {"metrics": {"volume": 1}}]}), encoding="utf-8")
    assert len(anomaly.load(path)) == 1


@pytest.mark.parametrize("data, message", [
    ({"anomaly": "yes"}, "anomaly must be true or false"),
    ({"anomaly": True, "anomaly_sensitivity": 0}, "anomaly_sensitivity"),
    ({"anomaly": True, "anomaly_min_runs": 1}, "anomaly_min_runs"),
    ({"anomaly": True, "anomaly_min_runs": 10, "anomaly_history": 5}, "anomaly_history"),
])
def test_config_refuses_bad_anomaly_settings(data, message):
    with pytest.raises(ConfigError, match=message):
        parse_check_config("events", {"target": "events", **data})


def test_config_accepts_anomaly_as_the_only_check():
    cfg = parse_check_config("events", {"target": "events", "anomaly": True, "anomaly_sensitivity": 4})
    assert cfg.anomaly.enabled and cfg.anomaly.sensitivity == 4.0 and cfg.spec.is_empty()
    assert not parse_check_config("e", {"target": "e", "min_rows": 1}).anomaly.enabled


@pytest.fixture
def events(tmp_path, state):
    path = tmp_path / "events.duckdb"
    con = duckdb.connect(str(path))
    con.execute("create table events as select i as id, case when i % 50 = 0 then null else 'a' end as email "
                "from range(1000) t(i)")
    con.close()
    return path


def _resize(path, sql):
    con = duckdb.connect(str(path))
    con.execute(sql)
    con.close()


def test_check_learns_then_flags_a_volume_drop_and_a_null_spike(events):
    settings = load_settings(dsn=str(events))
    for _ in range(5):
        result = check(settings, "events", max_null=["email=50"], anomaly=True)
        assert result["status"] == "ok"
    assert _one(result["checks"], "anomaly_volume")["learning"]
    steady = check(settings, "events", max_null=["email=50"], anomaly=True)
    assert steady["status"] == "ok" and steady["anomaly"]["runs"] == 5
    assert "low" in _one(steady["checks"], "anomaly_volume")

    _resize(events, "delete from events where id >= 300")
    dropped = check(settings, "events", max_null=["email=50"], anomaly=True)
    assert dropped["status"] == "fail" and "anomaly_volume" in dropped["next_step"]
    assert _one(dropped["checks"], "anomaly_null_rate")["passed"]

    _resize(events, "insert into events select i, null from range(300, 1000) t(i)")
    nulls = check(settings, "events", max_null=["email=90"], anomaly=True)
    failed = {o["check"] for o in nulls["checks"] if not o["passed"]}
    assert failed == {"anomaly_null_rate"}          # the fixed 90% rule passes; the history catches the jump


def test_history_is_recorded_without_the_flag_and_nothing_is_judged(events):
    settings = load_settings(dsn=str(events))
    for _ in range(6):
        result = check(settings, "events", not_null=["id"])
    assert "anomaly" not in result and all(not o["check"].startswith("anomaly") for o in result["checks"])
    _resize(events, "delete from events where id >= 100")
    assert check(settings, "events", not_null=["id"])["status"] == "ok"
    assert check(settings, "events", not_null=["id"], anomaly=True)["status"] == "fail"


def test_no_table_is_written_to_the_warehouse(events):
    settings = load_settings(dsn=str(events))
    for _ in range(7):
        check(settings, "events", anomaly=True)
    con = duckdb.connect(str(events))
    assert [r[0] for r in con.execute("select table_name from information_schema.tables").fetchall()] == ["events"]
    con.close()


def test_cli_flag_and_configured_check(events, tmp_path, capsys, monkeypatch):
    config = tmp_path / "gulliver.toml"
    config.write_text(f"[connections.main]\ndsn = '{events.as_posix()}'\n\n[checks.events]\ntarget = 'events'\n"
                      "anomaly = true\nanomaly_min_runs = 3\n", encoding="utf-8")
    for _ in range(4):
        capsys.readouterr()
        assert main(["--config", str(config), "--json", "check", "events"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["anomaly"]["min_runs"] == 3 and "low" in _one(out["checks"], "anomaly_volume")
    _resize(events, "delete from events where id >= 10")
    assert main(["--config", str(config), "--json", "check", "events"]) == 4
    capsys.readouterr()
    assert main(["--dsn", str(events), "--json", "check", "events", "--anomaly"]) in (0, 4)
