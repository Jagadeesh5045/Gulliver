"""Migration lint (GM001+): DDL that locks, rewrites or breaks; off unless asked for or a migration file."""

from __future__ import annotations

import asyncio
import json

import duckdb
import pytest

from gulliver import migrations
from gulliver.cli import main
from gulliver.config import ConfigError, load_settings
from gulliver.lint_files import LintConfig, lint_config_from_mapping, lint_paths
from gulliver.lint_report import render
from gulliver.mcp_server import build_server


def rules_of(sql, dialect="postgres", **kw):
    result = migrations.lint_sql(sql, dialect, **kw)
    return [(f["rule"], f["severity"]) for f in result["findings"]], result


@pytest.mark.parametrize("sql, rule, severity", [
    ("ALTER TABLE t ADD COLUMN IF NOT EXISTS x int NOT NULL", "GM001", "error"),
    ("ALTER TABLE t ADD COLUMN IF NOT EXISTS x int PRIMARY KEY", "GM001", "error"),
    ("CREATE INDEX IF NOT EXISTS i ON t (a)", "GM002", "warn"),
    ("DROP INDEX IF EXISTS i", "GM002", "warn"),
    ("ALTER TABLE t DROP COLUMN IF EXISTS a", "GM003", "warn"),
    ("DROP TABLE IF EXISTS t", "GM004", "warn"),
    ("DROP SCHEMA IF EXISTS s CASCADE", "GM004", "warn"),
    ("ALTER TABLE t ALTER COLUMN a TYPE bigint", "GM005", "warn"),
    ("ALTER TABLE t ALTER COLUMN a SET DATA TYPE text USING a::text", "GM005", "warn"),
    ("DROP TABLE t", "GM006", "info"),
    ("CREATE TABLE t (a int)", "GM006", "info"),
    ("ALTER TABLE t ADD COLUMN a int", "GM006", "info"),
    ("ALTER TABLE t ALTER COLUMN a SET NOT NULL", "GM007", "warn"),
    ("ALTER TABLE t ADD CONSTRAINT fk FOREIGN KEY (a) REFERENCES u (id)", "GM008", "warn"),
    ("ALTER TABLE t ADD CONSTRAINT c CHECK (a > 0)", "GM008", "warn"),
    ("ALTER TABLE t ADD CONSTRAINT u UNIQUE (a)", "GM008", "warn"),
    ("ALTER TABLE t ADD PRIMARY KEY (a)", "GM008", "warn"),
    ("ALTER TABLE t RENAME COLUMN a TO b", "GM009", "warn"),
    ("ALTER TABLE t RENAME TO u", "GM009", "warn"),
    ("UPDATE t SET a = 1", "GM012", "warn"),
    ("DELETE FROM t", "GM012", "warn"),
    ("TRUNCATE t", "GM012", "warn"),
])
def test_each_rule_fires(sql, rule, severity):
    found, result = rules_of(sql)
    assert (rule, severity) in found, found
    assert result["checked"] == 1 and result["findings"][0]["statement"] == 1
    assert all(f["fix"] and f["name"] == migrations.RULES[f["rule"]] for f in result["findings"])


@pytest.mark.parametrize("sql", [
    "ALTER TABLE t ADD COLUMN IF NOT EXISTS x int NOT NULL DEFAULT 0",
    "ALTER TABLE t ADD COLUMN IF NOT EXISTS x int",
    "ALTER TABLE t ADD COLUMN IF NOT EXISTS x int GENERATED ALWAYS AS IDENTITY NOT NULL",
    "ALTER TABLE t ADD COLUMN IF NOT EXISTS id serial PRIMARY KEY",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS i ON t (a)",
    "DROP INDEX CONCURRENTLY IF EXISTS i",
    "ALTER TABLE t ADD CONSTRAINT fk FOREIGN KEY (a) REFERENCES u (id) NOT VALID",
    "ALTER TABLE t ALTER COLUMN a DROP NOT NULL",
    "CREATE TABLE IF NOT EXISTS t (a int NOT NULL)",
    "CREATE OR REPLACE TABLE t (a int)",
    "CREATE TEMP TABLE scratch (a int)",
    "UPDATE t SET a = 1 WHERE id BETWEEN 1 AND 1000",
    "DELETE FROM t WHERE id < 10",
    "SELECT * FROM t",
    "SET lock_timeout = '5s'",
])
def test_safe_forms_are_clean(sql):
    found, result = rules_of(sql)
    assert found == [] and result["status"] == "ok"


def test_new_table_in_the_same_migration_is_not_locked():
    found, _ = rules_of("CREATE TABLE IF NOT EXISTS app.n (a int); CREATE INDEX IF NOT EXISTS i ON app.n (a); "
                        "ALTER TABLE app.n ADD COLUMN IF NOT EXISTS b int NOT NULL; UPDATE app.n SET b = 1; "
                        "ALTER TABLE app.n ALTER COLUMN a TYPE bigint")
    assert found == []
    found, _ = rules_of("CREATE TABLE IF NOT EXISTS n (a int); CREATE INDEX IF NOT EXISTS i ON other (a)")
    assert found == [("GM002", "warn")]


def test_lock_rules_are_postgres_only():
    sql = "CREATE INDEX IF NOT EXISTS i ON t (a); ALTER TABLE t ALTER COLUMN a SET NOT NULL; ALTER TABLE t DROP COLUMN b"
    assert [r for r, _ in rules_of(sql, "postgres")[0]] == ["GM002", "GM007", "GM003", "GM006"]
    assert [r for r, _ in rules_of(sql, "snowflake")[0]] == ["GM003", "GM006"]
    assert [r for r, _ in rules_of(sql, "bigquery")[0]] == ["GM003", "GM006"]


def test_transactions():
    found, result = rules_of("BEGIN; ALTER TABLE a ADD COLUMN IF NOT EXISTS x int; "
                             "ALTER TABLE b ADD COLUMN IF NOT EXISTS y int; COMMIT")
    assert found == [("GM010", "warn")] and "2 existing tables (a, b)" in result["findings"][0]["message"]
    assert result["findings"][0]["statement"] == 1
    found, result = rules_of("START TRANSACTION; ALTER TABLE a ADD COLUMN IF NOT EXISTS x int; "
                             "UPDATE a SET x = 1 WHERE id < 5; COMMIT;")
    assert found == [("GM010", "warn")] and "rewrites data (statement 3)" in result["findings"][0]["message"]
    # one table, no backfill: a short transaction
    assert rules_of("BEGIN; ALTER TABLE a ADD COLUMN IF NOT EXISTS x int; COMMIT")[0] == []
    # the same statements without a transaction, and a transaction that never closes
    assert rules_of("ALTER TABLE a ADD COLUMN IF NOT EXISTS x int; ALTER TABLE b ADD COLUMN IF NOT EXISTS y int")[0] == []
    assert rules_of("BEGIN; ALTER TABLE a ADD COLUMN IF NOT EXISTS x int; "
                    "ALTER TABLE b ADD COLUMN IF NOT EXISTS y int")[0] == [("GM010", "warn")]
    found, _ = rules_of("BEGIN; CREATE INDEX CONCURRENTLY IF NOT EXISTS i ON t (a); COMMIT")
    assert found == [("GM011", "error")]
    assert rules_of("BEGIN; ROLLBACK TO SAVEPOINT s; COMMIT")[0] == []


def test_table_sizes_rank_and_escalate():
    sizes = {"big": {"rows": 50_000_000, "bytes": 9_000_000_000}, "small": {"rows": 12}, "mid": {"rows": 400_000}}
    asked = []

    def info(refs):
        asked.extend(refs)
        return {r: sizes[r] for r in refs if r in sizes}

    sql = ("CREATE INDEX IF NOT EXISTS i1 ON small (a); CREATE INDEX IF NOT EXISTS i2 ON mid (a); "
           "CREATE INDEX IF NOT EXISTS i3 ON big (a); CREATE INDEX IF NOT EXISTS i4 ON unknown_t (a)")
    result = migrations.lint_sql(sql, "postgres", info)
    got = [(f["table"], f["severity"], f.get("table_rows")) for f in result["findings"]]
    assert got == [("big", "error", 50_000_000), ("mid", "warn", 400_000), ("unknown_t", "warn", None),
                   ("small", "info", 12)]
    assert result["findings"][0]["table_bytes"] == 9_000_000_000 and result["status"] == "block"
    assert "50,000,000 rows" in result["findings"][0]["message"]
    assert sorted(set(asked)) == ["big", "mid", "small", "unknown_t"]
    assert "rank" not in result["next_step"]
    assert "Pass a connection to rank" in migrations.lint_sql(sql)["next_step"]

    def broken(refs):
        raise RuntimeError("catalog down")

    assert [f["severity"] for f in migrations.lint_sql(sql, "postgres", broken)["findings"]] == ["warn"] * 4


def test_unmodelled_ddl_is_reported_not_guessed():
    result = migrations.lint_sql("ALTER TABLE t VALIDATE CONSTRAINT c; VACUUM t")
    assert result["findings"] == [] and result["status"] == "warn"
    assert result["unchecked"] == [{"statement": 1, "reason": "Gulliver does not model this DDL form; it was not checked"}]
    assert migrations.lint_sql("select 'unterminated", "postgres")["status"] == "error"
    assert "No DDL" in migrations.lint_sql("select 1")["next_step"]


def test_many_findings_are_capped():
    sql = ";".join(f"DROP TABLE t{i}" for i in range(150))
    result = migrations.lint_sql(sql)
    assert len(result["findings"]) == migrations.MAX_FINDINGS and result["truncated"] == 300


@pytest.mark.parametrize("path, expected", [
    ("migrations/add_x.sql", True), ("db/Migrations/001.sql", True), ("V2__add_users.sql", True),
    ("sql/V1_1__init.sql", True), ("0001_init.sql", True), ("20240101120000_add_index.sql", True),
    ("schema/users.up.sql", True), ("users.down.sql", True), ("R__view.sql", True),
    ("models/orders.sql", False), ("models/stg_2024.sql", False), ("migrations/readme.md", False),
    ("v2_orders.sql", False), ("01_x.sql", False),
])
def test_migration_file_detection(path, expected):
    assert migrations.is_migration_path(path) is expected


# -- file lint ------------------------------------------------------------------------------------------------
MIGRATION = ("BEGIN;\nALTER TABLE orders ADD COLUMN x int NOT NULL;\n"
             "CREATE INDEX i ON orders (x); -- gulliver: ignore GM002 GM006 small table\nCOMMIT;\n"
             "select * from orders;\n")


def test_file_lint_is_unchanged_for_other_files(tmp_path, state, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "ddl.sql").write_text(MIGRATION, encoding="utf-8")
    result = lint_paths(["models"])
    assert sorted(f["rule"] for f in result["findings"]) == ["GV001", "GV002"]
    assert result["skipped_statements"] == 4 and result["status"] == "warn"


def test_file_lint_detects_a_migration_file_and_never_goes_above_warn(tmp_path, state, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "0001_add_x.sql").write_text(MIGRATION, encoding="utf-8")
    result = lint_paths(["migrations"], dialect="postgres")
    got = [(f["rule"], f["severity"], f["position"]["line"]) for f in result["findings"]]
    assert sorted(got) == [("GM001", "warn", 2), ("GM006", "info", 2), ("GV001", "warn", 5), ("GV002", "warn", 5)]
    assert result["status"] == "warn" and result["failing"] == 0   # an error-level rule, capped: still passes
    assert [f["rule"] for f in result["ignored_findings"]] == ["GM002", "GM006"]
    off = lint_paths(["migrations"], dialect="postgres", config=LintConfig(migrations="off"))
    assert sorted(f["rule"] for f in off["findings"]) == ["GV001", "GV002"]


def test_file_lint_asked_for_uses_full_severity_and_config(tmp_path, state, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "ddl.sql").write_text(MIGRATION, encoding="utf-8")
    on = lint_paths(["ddl.sql"], config=LintConfig(migrations="on"))
    assert ("GM001", "error") in [(f["rule"], f["severity"]) for f in on["findings"]] and on["status"] == "block"
    config = lint_config_from_mapping({"migrations": True, "disable": ["GM001", "not-idempotent"],
                                       "severity": {"GM012": "error"}})
    assert config.migrations == "on" and config.disable == {"GM001", "GM006"}
    assert not [f for f in lint_paths(["ddl.sql"], config=config)["findings"] if f["rule"].startswith("GM")]
    with pytest.raises(ConfigError, match="migrations"):
        lint_config_from_mapping({"migrations": "sometimes"})
    with pytest.raises(ConfigError, match="unknown rule"):
        lint_config_from_mapping({"disable": ["GM099"]})
    sarif = json.loads(render(on, "sarif"))
    rule = next(r for r in sarif["runs"][0]["tool"]["driver"]["rules"] if r["id"] == "GM001")
    assert rule["name"] == "add-not-null-without-default" and "DEFAULT" in rule["fullDescription"]["text"]


def test_cli(tmp_path, state, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["lint", "--migrations", "--dialect", "postgres", "--json",
                 "ALTER TABLE t ADD COLUMN x int NOT NULL; DROP TABLE old"]) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["action"] == "migration_lint" and data["statements"] == 2 and data["counts"]["error"] == 1
    assert main(["lint", "--migrations", "CREATE INDEX CONCURRENTLY IF NOT EXISTS i ON t (a)"]) == 0
    assert "No risky migration pattern found." in capsys.readouterr().out
    (tmp_path / "ddl.sql").write_text(MIGRATION, encoding="utf-8")
    assert main(["lint", "--migrations", "ddl.sql", "--json"]) == 2
    assert "GM001" in {f["rule"] for f in json.loads(capsys.readouterr().out)["findings"]}
    assert main(["lint", "ddl.sql", "--json"]) == 0          # not asked for, not a migration file: as before
    assert {f["rule"] for f in json.loads(capsys.readouterr().out)["findings"]} == {"GV001", "GV002"}
    # without the flag a DDL string is refused exactly as before
    assert main(["lint", "--json", "DROP TABLE t"]) == 2
    assert json.loads(capsys.readouterr().out)["lint"] == []
    assert main(["rules", "--family", "migration", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)["rules"]
    assert [r["rule"] for r in listed] == sorted(migrations.RULES) and len(listed) == 12
    assert main(["rules", "--family", "all", "--format", "markdown"]) == 0
    out = capsys.readouterr().out
    assert "| GV001 |" in out and "| GM012 | full-table-write | warn |" in out and "| GP001 |" in out


def test_connection_gives_sizes(tmp_path, state, capsys):
    db = tmp_path / "wh.duckdb"
    con = duckdb.connect(str(db))
    con.execute("create table big as select i as a from range(1200000) t(i)")
    con.execute("create table small as select 1 as a")
    con.close()
    settings = load_settings(dsn=str(db))
    result = migrations.lint_for_agent(settings, "UPDATE small SET a = 2; UPDATE big SET a = 2; UPDATE nope SET a = 1",
                                       None, "default")
    assert [(f["table"], f["severity"]) for f in result["findings"]] == [("big", "error"), ("nope", "warn"),
                                                                        ("small", "info")]
    assert result["connection"] == "default" and result["dialect"] == "duckdb"
    other = migrations.lint_for_agent(settings, "UPDATE big SET a = 2", "postgres", "default")
    assert other["findings"][0]["severity"] == "warn" and "table sizes were not read" in other["notes"][0]
    assert main(["--dsn", str(db), "lint", "--migrations", "--metadata", "--json", "DELETE FROM big"]) == 2
    assert json.loads(capsys.readouterr().out)["findings"][0]["table_rows"] == 1_200_000


def test_mcp_tool(state):
    async def call(args):
        result = await build_server().call_tool("gulliver_migration_lint", args)
        return json.loads(result[0].text) if isinstance(result, list) else result.structured_content

    data = asyncio.run(call({"sql": "ALTER TABLE t ADD COLUMN x int NOT NULL"}))
    assert data["status"] == "block" and data["dialect"] == "postgres" and data["findings"][0]["rule"] == "GM001"
    assert asyncio.run(call({"sql": "CREATE INDEX IF NOT EXISTS i ON t (a)", "dialect": "snowflake"}))["status"] == "ok"
