import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from gulliver.cli import main, write_output_file
from gulliver.demo import MAX_EVENTS, build_demo
from gulliver.mcp_server import build_server, export_tools

TOOLS = {"gulliver_status", "gulliver_inspect", "gulliver_lint", "gulliver_preflight", "gulliver_rehearse",
         "gulliver_run", "gulliver_receipt", "gulliver_impact", "gulliver_drift", "gulliver_translate",
         "gulliver_diff", "gulliver_incremental", "gulliver_check", "gulliver_fix", "gulliver_top",
         "gulliver_review",
         "gulliver_migration_lint", "gulliver_test",
         "gulliver_explain", "gulliver_profile", "gulliver_query", "gulliver_verify_answer"}


def test_cli_status_json_after_command(demo_db, state, capsys):
    assert main(["--dsn", demo_db, "status", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "ok"


def test_cli_status_unknown_connection_refused(demo_db, state, capsys):
    assert main(["-c", "nosuch", "status", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "error"
    assert "Unknown connection 'nosuch'" in data["error"]
    assert "Known connections: default" in data["error"]


def test_cli_status_known_connection_ok(demo_db, state, capsys):
    assert main(["-c", "default", "status", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "ok"


def test_cli_exit_codes(demo_db, state, capsys):
    assert main(["lint", "select e.id from events e, users u"]) == 2
    assert main(["--dsn", demo_db, "preflight", "--json", "select count(*) from events"]) == 0
    assert main(["--dsn", demo_db, "run", "delete from events"]) == 2


@pytest.mark.parametrize("args", [
    ["lint", "SELECT 1"],
    ["fix", "SELECT 1"],
    ["lineage"],
    ["impact", "raw.users.id"],
    ["drift"],
    ["review"],
    ["top"],
])
@pytest.mark.parametrize("dialect", ["postgress", "oracle"])
@pytest.mark.parametrize("json_args", [[], ["--json"]])
def test_cli_refuses_unsupported_dialects(args, dialect, json_args, state, capsys):
    with pytest.raises(SystemExit) as exc:
        main([*json_args, *args, "--dialect", dialect])
    assert exc.value.code == 2
    out = capsys.readouterr()
    assert out.out == ""
    assert f"argument --dialect: invalid choice: '{dialect}'" in out.err
    assert "choose from bigquery, duckdb, postgres, snowflake" in out.err.replace("'", "")


def test_cli_review_and_drift_accept_valid_dialect(state, tmp_path, capsys):
    models = tmp_path / "models"
    models.mkdir()
    (models / "users.sql").write_text("SELECT id FROM raw.users", encoding="utf-8")

    assert main(["drift", "--models", str(models), "--dialect", "postgres", "--json"]) == 0
    drift_res = json.loads(capsys.readouterr().out)
    assert drift_res["status"] in ("ok", "warn")

    assert main(["review", "--models", str(models), "--dialect", "postgres", "--format", "json"]) in (0, 1, 2)


@pytest.mark.parametrize("command", ["lint", "fix", "lineage", "impact", "top"])
@pytest.mark.parametrize("dialect", ["duckdb", "postgres", "bigquery", "snowflake", None])
def test_cli_supported_and_default_dialects(command, dialect, state, tmp_path, capsys):
    models = tmp_path / "models"
    models.mkdir()
    (models / "users.sql").write_text("SELECT id FROM raw.users", encoding="utf-8")
    workload = tmp_path / "queries.jsonl"
    workload.write_text(json.dumps({"query": "SELECT 1", "calls": 2}) + "\n", encoding="utf-8")
    args = {
        "lint": ["SELECT 1"],
        "fix": ["SELECT 1"],
        "lineage": ["--models", str(models)],
        "impact": ["raw.users.id", "--models", str(models)],
        "top": ["--file", str(workload)],
    }[command]
    if dialect is not None:
        args += ["--dialect", dialect]
    assert main([command, *args, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] in ("ok", "warn")
    assert result["next_step"]
    if command in ("fix", "top"):
        assert result["dialect"] == (dialect or "duckdb")
    if command in ("lineage", "impact"):
        assert result["errors"] == {}


@pytest.mark.parametrize("limit", [-5, 0])
def test_cli_invalid_limit_returns_a_clean_error(state, capsys, limit):
    assert main(["fix", "--mode", "all", "--dialect", "duckdb", "--limit", str(limit),
                 "--json", "SELECT * FROM events"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "error"
    assert str(limit) in result["error"] and "limit" in result["error"]
    assert result["next_step"]


def test_cli_sql_from_file(demo_db, state, tmp_path, capsys):
    q = tmp_path / "q.sql"
    q.write_text("select country, count(*) from users group by 1")
    assert main(["--dsn", demo_db, "--json", "run", "-f", str(q)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["actual"]["rows"] == 8


@pytest.mark.parametrize(("command", "options"), [
    ("translate", ["--to", "bigquery"]),
    ("preflight", []),
    ("rehearse", []),
    ("run", []),
    ("incremental", ["--time-column", "ts", "--no-savings"]),
])
@pytest.mark.parametrize(("filename", "exists"), [("existing.sql", True), ("missing.SQL", False)])
def test_cli_rejects_positional_sql_filename(demo_db, state, tmp_path, command, options, filename, exists):
    sql_path = f"models/{filename}"
    if exists:
        file_path = tmp_path / sql_path
        file_path.parent.mkdir()
        file_path.write_text("SELECT 1\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-m", "gulliver.cli", "--dsn", demo_db, command, sql_path, *options],
        input="",
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert not any((state / "receipts").glob("*.json"))
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.strip() == (
        f'gulliver: "{sql_path}" looks like a file name, not SQL. '
        f"Use -f {sql_path} to read the SQL from a file."
    )


@pytest.mark.parametrize(("sql_args", "stdin", "expected"), [
    (["SELECT 1"], "", "SELECT 1"),
    (["SELECT\tproject.sql"], "", "SELECT project.sql"),
    (["-"], "SELECT 1\n", "SELECT 1"),
    ([], "SELECT 1\n", "SELECT 1"),
    (["-f", "query.sql"], "", "SELECT 2"),
])
def test_cli_translate_sql_input_modes(state, tmp_path, sql_args, stdin, expected):
    (tmp_path / "query.sql").write_text("SELECT 2\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-m", "gulliver.cli", "translate", "--to", "bigquery", "--json", *sql_args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["status"] == "ok"
    assert " ".join(data["sql"].split()) == expected


@pytest.mark.parametrize("command", ["lint", "fix"])
def test_cli_lint_and_fix_keep_sql_path_detection(state, capsys, command):
    # Quoted identifiers fall outside the existing file-mode heuristic.
    assert main([command, 'a."b".sql', "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "block"


def test_tool_export_formats():
    mcp_tools = export_tools("mcp")
    assert {t["name"] for t in mcp_tools} == TOOLS
    openai = export_tools("openai")
    assert all(t["type"] == "function" and t["function"]["parameters"]["type"] == "object" for t in openai)
    gemini = export_tools("gemini")
    text = json.dumps(gemini)
    assert "anyOf" not in text and "title" not in json.dumps(gemini["function_declarations"][0]["parameters"])


def test_mcp_server_lists_and_calls_tools(demo_db, state, monkeypatch):
    monkeypatch.setenv("GULLIVER_DSN", demo_db)
    server = build_server()
    tools = asyncio.run(server.list_tools())
    assert {t.name for t in tools} == TOOLS
    result = asyncio.run(server.call_tool("gulliver_lint", {"sql": "select * from events"}))
    text = json.dumps(result if isinstance(result, (dict, list)) else
                      (result.model_dump() if hasattr(result, "model_dump") else str(result)), default=str)
    assert "GV001" in text


def test_cli_receipt_output_file(demo_db, state, tmp_path, capsys):
    assert main(["--dsn", demo_db, "preflight", "select count(*) from events"]) == 0
    md = tmp_path / "receipt.md"
    assert main(["--dsn", demo_db, "receipt", "latest", "--format", "markdown", "-o", str(md)]) == 0
    assert "select count(*) from events" in md.read_text(encoding="utf-8").lower()
    js = tmp_path / "receipt.json"
    assert main(["--dsn", demo_db, "receipt", "latest", "--format", "json", "-o", str(js)]) == 0
    assert json.loads(js.read_text(encoding="utf-8"))["receipt_id"].startswith("gv-")


def test_cli_empty_check_explains_no_validation(demo_db, state, capsys):
    assert main(["--dsn", demo_db, "check", "users", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result.get("checks_requested") == 0
    assert "No checks were requested" in result["next_step"]


def test_cli_receipt_list_order_limit_and_status(demo_db, state, capsys):
    assert main(["--dsn", demo_db, "preflight", "select count(*) from events"]) == 0
    capsys.readouterr()
    assert main(["--dsn", demo_db, "preflight", "select count(*) from users"]) == 0
    capsys.readouterr()

    assert main(["--dsn", demo_db, "receipt", "--list", "--limit", "1"]) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line and not line.startswith("next:")]
    assert len(lines) == 1
    assert "select count(*) from users" in lines[0].lower()

    assert main(["--dsn", demo_db, "receipt", "--list", "--status", "ok"]) == 0
    output = capsys.readouterr().out
    assert "select count(*) from users" in output.lower()
    assert "select count(*) from events" in output.lower()


def test_cli_receipt_list_json_has_summary_only(demo_db, state, capsys):
    assert main(["--dsn", demo_db, "preflight", "select count(*) from events"]) == 0
    capsys.readouterr()
    assert main(["--dsn", demo_db, "receipt", "--list", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "ok"
    assert data["receipts"]
    assert {"receipt_id", "created_at", "action", "status", "connection", "sql_preview"} <= set(data["receipts"][0])
    assert "preview" not in data["receipts"][0]
    assert "next_step" in data


def test_cli_receipt_list_empty_store_messaging(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["receipt", "--list"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("No receipts yet.\n")
    assert "next: Run gulliver preflight, rehearse or run first; each writes a receipt." in out

    assert main(["receipt", "--list", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "ok"
    assert data["receipts"] == []
    assert data["message"] == "No receipts yet."
    assert data["next_step"] == "Run gulliver preflight, rehearse or run first; each writes a receipt."


def test_cli_receipt_list_unknown_status_lists_existing_statuses(demo_db, state, capsys):
    assert main(["--dsn", demo_db, "preflight", "select count(*) from events"]) == 0
    capsys.readouterr()

    assert main(["--dsn", demo_db, "receipt", "--list", "--status", "bogus"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("No receipts match --status 'bogus'.\n")
    assert "next: Statuses in your receipts: ok." in out

    assert main(["--dsn", demo_db, "receipt", "--list", "--status", "bogus", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "ok"
    assert data["receipts"] == []
    assert data["message"] == "No receipts match --status 'bogus'."
    assert data["next_step"] == "Statuses in your receipts: ok."


def test_cli_receipt_unknown_id_text_mode_is_plain_error(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["receipt", "nosuch"]) == 1
    out = capsys.readouterr().out
    assert out.startswith("error: No receipt 'nosuch'.\n")
    assert "next: Use the receipt_id returned by preflight, rehearse or run." in out
    assert '"status"' not in out

    assert main(["receipt", "nosuch", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "error"
    assert data["error"] == "No receipt 'nosuch'."


def test_cli_translate_output_file(tmp_path, capsys):
    out = tmp_path / "model.bq.sql"
    assert main(["translate", "--from", "duckdb", "--to", "bigquery", "-o", str(out), "--json",
                 "select my_udf(x), date_trunc('day', ts) from t"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["warnings"]  # still printed
    assert out.read_text(encoding="utf-8") == data["sql"]


@pytest.mark.parametrize("as_json", [True, False])
def test_cli_translate_output_path_is_a_folder(state, tmp_path, capsys, as_json):
    out = tmp_path / "report_dir"
    out.mkdir()
    args = ["translate", "--from", "duckdb", "--to", "bigquery", "-o", "report_dir", "select 1"]
    assert main([*args, "--json"] if as_json else args) == 1
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    if as_json:
        data = json.loads(captured.out)
        assert data["status"] == "error"
        assert "could not write the output file" in data["error"]
        assert "report_dir" in data["error"]
        assert "folder" in data["error"]
    else:
        assert "report_dir" in captured.out
    assert out.is_dir()


def test_write_output_file_survives_a_folder_that_cannot_be_searched(tmp_path, monkeypatch):
    """Python 3.10-3.13 raise PermissionError from is_dir()/exists() on such a path; it must still be a ValueError."""
    def denied(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "write_text", denied)
    monkeypatch.setattr(Path, "is_dir", denied)
    monkeypatch.setattr(Path, "exists", denied)
    out = tmp_path / "locked" / "model.sql"
    with pytest.raises(ValueError, match="could not write the output file") as caught:
        write_output_file(str(out), "select 1")
    assert str(out) in str(caught.value)
    assert "Permission denied" in str(caught.value)


@pytest.mark.parametrize("as_json", [True, False])
def test_cli_translate_output_folder_missing(state, tmp_path, capsys, as_json):
    out = tmp_path / "missing" / "model.bq.sql"
    args = ["translate", "--from", "duckdb", "--to", "bigquery", "-o", "missing/model.bq.sql", "select 1"]
    assert main([*args, "--json"] if as_json else args) == 1
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    if as_json:
        data = json.loads(captured.out)
        assert data["status"] == "error"
        assert "missing/model.bq.sql" in data["error"]
        assert "does not exist" in data["error"]
    else:
        assert "missing/model.bq.sql" in captured.out
    assert not out.parent.exists()



@pytest.mark.parametrize("extra, message", [
    (["--min-rows", "-5"], "min_rows"),
    (["--max-change", "-5"], "max_change"),
    (["--max-change", "nan"], "max_change"),
    (["--max-change", "inf"], "max_change"),
])
def test_check_refuses_invalid_thresholds(demo_db, capsys, extra, message):
    code = main(["--dsn", demo_db, "--json", "check", "events", "--not-null", "event_id", *extra])
    assert code == 1
    assert message in capsys.readouterr().out


def test_check_accepts_zero_min_rows(demo_db):
    assert main(["--dsn", demo_db, "--json", "check", "events", "--not-null", "event_id", "--min-rows", "0"]) == 0



@pytest.mark.parametrize("command", ["lint", "preflight", "rehearse", "run"])
@pytest.mark.parametrize("sql", ["SELECT 1 FROM", "SELECT a b c FROM t", "SELECT 'abc"])
def test_cli_syntax_errors_stay_blocked_with_actionable_advice(command, sql, demo_db, state, capsys):
    assert main(["--dsn", demo_db, command, "--json", sql]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "block"
    assert result["next_step"] == (
        "Fix the syntax error and try again. If the SQL is for another engine, set --dialect."
    )
    reason = result["statement"]["reason"]
    assert "line 1, column " in reason
    assert "<Token" not in reason and "TokenType" not in reason


@pytest.mark.parametrize("sql", ["DROP TABLE t", "SELECT 1; SELECT 2"])
def test_cli_non_syntax_blocks_keep_existing_advice(sql, demo_db, state, capsys):
    for command in ("lint", "preflight", "rehearse", "run"):
        assert main(["--dsn", demo_db, command, "--json", sql]) == 2
        result = json.loads(capsys.readouterr().out)
        if command == "lint":
            assert result["next_step"] == "Send a single SELECT (or CREATE/INSERT ... SELECT)."
        elif command == "rehearse":
            assert result["next_step"] == result["statement"]["reason"]
        else:
            assert result["next_step"] == (
                "Rewrite it as one SELECT (or CREATE/INSERT ... SELECT). " + result["statement"]["reason"]
            )



def test_mcp_check_by_name_and_status_checks(demo_db, state, tmp_path, monkeypatch):
    db_path = demo_db.replace("\\", "/")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "gulliver.toml").write_text(
        f'''default_connection = "demo"
[connections.demo]
engine = "duckdb"
path = "{db_path}"

[checks.ev]
target = "events"
unique = ["event_id"]
min_rows = 100
'''
    )
    server = build_server()
    # 1. Status lists configured checks
    status_res = asyncio.run(server.call_tool("gulliver_status", {}))
    st = status_res if isinstance(status_res, dict) else (
        status_res.model_dump() if hasattr(status_res, "model_dump") else json.loads(str(status_res))
    )
    # Extract dict if inside content
    data = st
    if hasattr(status_res, "structuredContent") and status_res.structuredContent:
        data = status_res.structuredContent
    elif isinstance(st, dict) and "checks" in st:
        data = st
    elif hasattr(status_res, "content") and status_res.content:
        data = json.loads(status_res.content[0].text)
    assert "ev" in data.get("checks", [])

    # 2. gulliver_check runs configured check by name
    check_res = asyncio.run(server.call_tool("gulliver_check", {"name": "ev"}))
    cr = check_res if isinstance(check_res, dict) else (
        check_res.model_dump() if hasattr(check_res, "model_dump") else json.loads(str(check_res))
    )
    if hasattr(check_res, "structuredContent") and check_res.structuredContent:
        cr_data = check_res.structuredContent
    elif isinstance(cr, dict) and "status" in cr:
        cr_data = cr
    elif hasattr(check_res, "content") and check_res.content:
        cr_data = json.loads(check_res.content[0].text)
    assert cr_data.get("status") == "ok"
    assert cr_data.get("target") == "events"

    # 3. Unknown check name returns error
    err_res = asyncio.run(server.call_tool("gulliver_check", {"name": "missing"}))
    if hasattr(err_res, "structuredContent") and err_res.structuredContent:
        err_data = err_res.structuredContent
    elif isinstance(err_res, dict) and "status" in err_res:
        err_data = err_res
    elif hasattr(err_res, "content") and err_res.content:
        err_data = json.loads(err_res.content[0].text)
    assert err_data.get("status") == "error"
    assert "Unknown configured check" in err_data.get("error", "")


def test_cli_run_refuses_negative_max_rows_and_allows_zero(demo_db, state, capsys):
    assert main(["--dsn", demo_db, "run", "--max-rows", "-5", "--json", "select count(*) from users"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "error" and "-5" in data["error"] and data["next_step"]

    assert main(["--dsn", demo_db, "run", "--max-rows", "-2", "select count(*) from users"]) == 1
    plain = capsys.readouterr().out
    assert plain.startswith("error: ") and "-2" in plain and '"status"' not in plain

    assert main(["--dsn", demo_db, "run", "--max-rows", "0", "--json", "select count(*) from users"]) == 0
    zero = json.loads(capsys.readouterr().out)
    assert zero["status"] == "ok" and zero["preview"] == [] and zero["actual"]["rows"] == 1


def test_build_demo_refuses_invalid_events_and_creates_no_file(tmp_path):
    for bad in (-5, 0):
        target = tmp_path / f"bad_{bad}.duckdb"
        res = build_demo(target, events=bad)
        assert res["status"] == "error"
        assert "--events" in res["error"] and res["next_step"]
        assert not target.exists()

    over = tmp_path / "over_limit.duckdb"
    res = build_demo(over, events=MAX_EVENTS + 1)
    assert res["status"] == "error"
    assert f"{MAX_EVENTS:,}" in res["error"] and res["next_step"]
    assert not over.exists()


def test_cli_demo_refuses_invalid_events(tmp_path, capsys):
    for bad in (-5, 0, MAX_EVENTS + 1):
        target = tmp_path / f"cli_{bad}.duckdb"
        assert main(["demo", str(target), "--events", str(bad), "--json"]) == 1
        data = json.loads(capsys.readouterr().out)
        assert data["status"] == "error" and "--events" in data["error"] and data["next_step"]
        assert not target.exists()

    plain_target = tmp_path / "cli_plain_bad.duckdb"
    assert main(["demo", str(plain_target), "--events", "-1"]) == 1
    plain_out = capsys.readouterr().out
    assert plain_out.startswith("error: ") and "--events" in plain_out and '"status"' not in plain_out
    assert not plain_target.exists()

    ok_target = tmp_path / "ok.duckdb"
    res = build_demo(ok_target, events=10, users=5)
    assert res["status"] == "ok" and res["created"] is True and res["tables"] == {"events": 10, "users": 5}
    assert ok_target.exists()


def test_cli_rehearse_options_validation(demo_db, state, capsys):
    # 1. Non-numeric --fractions names the option and format
    exit_code = main(["--dsn", demo_db, "rehearse", "--fractions", "abc", "select count(*) from events"])
    assert exit_code == 1
    out = capsys.readouterr().out
    assert "--fractions must be comma-separated numbers between 0 and 1" in out
    assert "(got 'abc')" in out

    # 2. Empty or malformed --fractions with --json
    exit_code = main(["--dsn", demo_db, "--json", "rehearse", "--fractions", "0.01,,0.1", "select count(*) from events"])
    assert exit_code == 1
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "error"
    assert "--fractions must be comma-separated numbers between 0 and 1" in data["error"]
    assert data["next_step"]

    # 3. Negative --seed refused with clear message
    exit_code = main(["--dsn", demo_db, "rehearse", "--seed", "-1", "select count(*) from events"])
    assert exit_code == 1
    out = capsys.readouterr().out
    assert "--seed must be 0 or more" in out

    # 4. Valid --fractions and --seed succeed
    exit_code = main(["--dsn", demo_db, "rehearse", "--fractions", "0.01,0.03", "--seed", "7", "select count(*) from events"])
    assert exit_code == 0


def test_cli_spend_refuses_a_huge_days_but_keeps_long_windows(demo_db, state, capsys):
    for days in ("36501", "1000000000", "99999999999"):
        assert main(["--dsn", demo_db, "spend", "--days", days, "--json"]) == 1
        data = json.loads(capsys.readouterr().out)
        assert data["status"] == "error" and "36500" in data["error"] and data["next_step"]
    assert main(["--dsn", demo_db, "spend", "--days", "400", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["days"] == 400


@pytest.mark.parametrize("command", ["lineage", "impact"])
def test_cli_names_a_model_file_that_is_not_utf8(command, state, tmp_path, capsys):
    models = tmp_path / "models"
    models.mkdir()
    (models / "a.sql").write_bytes(b"select 'caf\xe9' as x from raw.events\n")
    (models / "b.sql").write_text("select * from {{ ref('a') }}\n", encoding="utf-8")
    args = {"lineage": ["--models", str(models)], "impact": ["a", "--models", str(models)]}[command]
    assert main([command, *args, "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "error"
    assert result["error"] == f"{models / 'a.sql'} is not UTF-8 text (byte 0xe9 at position 11)"
    assert result["next_step"] == "Save the model file as UTF-8, then run the command again."


@pytest.mark.parametrize("command", ["lineage", "impact"])
def test_cli_skips_folders_named_like_sql_files(command, state, tmp_path, capsys):
    models = tmp_path / "models"
    (models / "archive.sql").mkdir(parents=True)
    (models / "archive.sql" / "old.sql").write_text("select 2 as y from raw.legacy", encoding="utf-8")
    (models / "nested" / "old.sql").mkdir(parents=True)
    (models / "a.sql").write_text("select 1 as x from raw.events", encoding="utf-8")
    args = {"lineage": ["--models", str(models)], "impact": ["raw.events.x", "--models", str(models)]}[command]
    assert main([command, *args, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] in ("ok", "warn")
    assert result["errors"] == {}
    if command == "lineage":
        assert sorted(m["name"] for m in result["models"]) == ["a", "old"]
