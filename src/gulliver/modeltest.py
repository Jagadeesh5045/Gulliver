"""Unit tests for a SQL model: fixture rows in, expected rows out.

    gulliver test model.sql --given events.csv --given users=fixtures/u.csv --expect expected.csv
    gulliver test model.sql --generate fixtures/

The model runs in a private in-memory DuckDB (the same sandbox as `gulliver fix --verify`: no external access,
no user data, nothing to budget). Each `--given` table is built from a CSV file, the model's result is compared
with the expected rows as a multiset (row order does not count, duplicates do), and every difference is
listed row by row; with `--key` a changed row shows the cells that differ.

Fixture files
  * CSV with a header. An empty cell is NULL. A header cell may give the type: `amount:DOUBLE`, or quoted
    when the type holds a comma: `"amount:DECIMAL(10,2)"`.
  * Without a type, the narrowest of BOOLEAN, BIGINT, DOUBLE, DATE, TIMESTAMP, VARCHAR that fits every value.
  * The table name is the file name without `.csv`, or `name=path`. `events` also serves `raw.events` and
    `{{ source('raw', 'events') }}`; `{{ ref('stg') }}` reads the fixture `stg`.

SQL from another dialect is translated to DuckDB first; when the translator warns, the test is not run
(testing a translation would test something else).

`--generate DIR` writes one edge-case CSV per table the model reads (NULLs, duplicates, boundary dates: the
`--verify` generator) and `expected.csv` with what the model returns on them today. That file is a snapshot of
the current behaviour, not a statement that it is right: read it before you commit it.
"""

from __future__ import annotations

import csv
import io
import itertools
import random
import re
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

import duckdb
import sqlglot
from sqlglot import exp

from . import cancel, lineage, verify
from .diffing import translate
from .identifiers import parse_table_ref
from .security import secret_file_reason
from .sqlsafety import base_tables, classify, table_ref

MAX_FIXTURE_BYTES = 5_000_000
MAX_FIXTURE_ROWS = 10_000
MAX_COLUMNS = 500
MAX_DIFF_ROWS = 20
MAX_ACTUAL_ROWS = 50
QUERY_TIMEOUT_S = 20.0
MAX_TYPE_TRIALS = 400
INFER_TYPES = ("BOOLEAN", "BIGINT", "DOUBLE", "DATE", "TIMESTAMP", "VARCHAR")
NULL_ONLY_TYPES = ("INTEGER", "VARCHAR", "DOUBLE", "TIMESTAMP", "DATE", "BOOLEAN")
_TYPE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_ ]{0,40}(?:\(\s*\d{1,4}(?:\s*,\s*\d{1,4})?\s*\))?")
_FILE_SAFE = re.compile(r"[^A-Za-z0-9_.\-]")


class FixtureError(ValueError):
    """A fixture that cannot be used; `next_step` says what to change."""

    def __init__(self, message: str, next_step: str = "Fix the fixture and run the test again."):
        super().__init__(message)
        self.next_step = next_step


class Fixture:
    def __init__(self, name: str, columns: list[str], types: list[str | None], rows: list[list[str | None]]):
        self.name = name.lower()
        self.columns = columns
        self.types = types          # declared in the header, else None (inferred)
        self.rows = rows


# -- reading fixtures -------------------------------------------------------------------------------------
def _header(cells: list[str], where: str) -> tuple[list[str], list[str | None]]:
    if not cells or all(not c.strip() for c in cells):
        raise FixtureError(f"{where}: the first line must name the columns")
    if len(cells) > MAX_COLUMNS:
        raise FixtureError(f"{where}: more than {MAX_COLUMNS} columns")
    names: list[str] = []
    types: list[str | None] = []
    for cell in cells:
        name, _, ctype = cell.strip().partition(":")
        name, ctype = name.strip(), ctype.strip()
        if not name:
            raise FixtureError(f"{where}: a header cell is empty")
        if ctype and not _TYPE_RE.fullmatch(ctype):
            raise FixtureError(f"{where}: column {name} has an unreadable type '{ctype[:40]}'",
                               "Write the header cell as name:TYPE, for example amount:DOUBLE; put the cell in double quotes "
                               "when the type holds a comma, as in \"amount:DECIMAL(10,2)\".")
        names.append(name)
        types.append(ctype.upper() or None)
    lowered = [n.lower() for n in names]
    if len(set(lowered)) != len(lowered):
        raise FixtureError(f"{where}: a column name is used twice")
    return names, types


def parse_csv(text: str, name: str, where: str | None = None) -> Fixture:
    where = where or name
    reader = csv.reader(io.StringIO(text.lstrip("﻿"), newline=""))
    try:
        lines = [row for row in reader if row]
    except csv.Error as exc:
        raise FixtureError(f"{where}: not readable as CSV ({exc})") from exc
    if not lines:
        raise FixtureError(f"{where}: the file is empty; it needs at least a header line")
    columns, types = _header(lines[0], where)
    if len(lines) - 1 > MAX_FIXTURE_ROWS:
        raise FixtureError(f"{where}: more than {MAX_FIXTURE_ROWS:,} rows; a unit test fixture should be small")
    rows: list[list[str | None]] = []
    for n, row in enumerate(lines[1:], start=2):
        if len(row) != len(columns):
            raise FixtureError(f"{where}: line {n} has {len(row)} cells, the header has {len(columns)}")
        rows.append([cell if cell != "" else None for cell in row])
    return Fixture(name, columns, types, rows)


def from_rows(rows: Any, name: str) -> Fixture:
    """Inline rows (the MCP form): a list of objects with the same keys."""
    where = f"rows for {name}"
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise FixtureError(f"{where}: give a list of objects, one per row")
    if len(rows) > MAX_FIXTURE_ROWS:
        raise FixtureError(f"{where}: more than {MAX_FIXTURE_ROWS:,} rows")
    cells: list[str] = []
    for row in rows:
        for key in row:
            if str(key) not in cells:
                cells.append(str(key))
    if not cells:
        raise FixtureError(f"{where}: give at least one row with its columns (an empty table needs a header: "
                           "use a CSV file with only the header line)")
    columns, types = _header(cells, where)
    out: list[list[str | None]] = []
    for row in rows:
        values: list[str | None] = []
        for key in cells:
            value = row.get(key)
            if isinstance(value, bool):
                values.append("true" if value else "false")
            elif value is None or isinstance(value, (dict, list)):
                if value is not None:
                    raise FixtureError(f"{where}: column {key} holds a nested value; use plain values")
                values.append(None)
            else:
                values.append(str(value))
        out.append(values)
    return Fixture(name, columns, types, out)


def read_fixture_file(path: str, name: str | None = None) -> Fixture:
    """A CSV file as a fixture. Only `.csv` files are read, and at most MAX_FIXTURE_BYTES of them."""
    p = Path(path)
    if p.suffix.lower() != ".csv":
        raise FixtureError(f"{path}: fixtures are .csv files", "Save the fixture as CSV with a header line.")
    why = secret_file_reason(p)
    if why:   # a .csv name that is a link to gulliver.toml, a key file, ...
        raise FixtureError(f"{path} is not read as a fixture: {why}",
                           "Give a CSV file with test rows; credentials and config files are never read.")
    table = table_name(name or p.stem)
    if table is None:
        raise FixtureError(f"{path}: '{name or p.stem}' is not a usable table name",
                           "Name the table explicitly: --given table_name=path.csv")
    with open(p, "rb") as fh:
        raw = fh.read(MAX_FIXTURE_BYTES + 1)
    if len(raw) > MAX_FIXTURE_BYTES:
        raise FixtureError(f"{path}: larger than {MAX_FIXTURE_BYTES // 1_000_000} MB; a unit test fixture should "
                           "be small")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FixtureError(f"{path}: not UTF-8 text", "Save the fixture as UTF-8.") from exc
    return parse_csv(text, table, str(path))


def table_name(text: str) -> str | None:
    """The table a fixture stands for, as the model's reference reads once its quotes are gone: `raw.events`,
    `"my table"` and `my table` are all usable (one parser for names: identifiers.py); `events x; drop` is not."""
    ref = parse_table_ref(str(text), "duckdb")
    if ref is None or ref.is_function:
        return None
    return ".".join(p for p in ref.parts() if p)


def parse_given(spec: str) -> Fixture:
    """`events.csv` (table events), `raw.events=fixtures/e.csv` or `"my table"=fixtures/t.csv`."""
    name, sep, path = spec.partition("=")
    if sep and path.strip() and table_name(name.strip()) is not None:
        return read_fixture_file(path.strip(), name.strip())
    return read_fixture_file(spec.strip())


# -- the private database ---------------------------------------------------------------------------------
def _connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(":memory:")
    con.execute("SET threads = 1")
    con.execute("SET TimeZone = 'UTC'")
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")
    return con


def _run(con: duckdb.DuckDBPyConnection, sql: str) -> list[tuple]:
    timer = threading.Timer(QUERY_TIMEOUT_S, con.interrupt)
    timer.start()
    try:
        return con.execute(sql).fetchall()
    finally:
        timer.cancel()


def _ident(name: str) -> str:
    return exp.to_identifier(name, quoted=True).sql(dialect="duckdb")


def _lit(value: str | None) -> str:
    return "NULL" if value is None else "'" + value.replace("'", "''") + "'"


_INT = re.compile(r"[+-]?\d{1,18}")
_FLOAT = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d{1,3})?")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?)?")


def _fits(con: duckdb.DuckDBPyConnection, values: list[str], ctype: str) -> bool:
    """True when every value is written as this type. The spelling decides, not what a cast would accept:
    DuckDB casts '10.5' to the integer 11 and '2026-01-01 10:00' to a date, and both would lose data."""
    if ctype == "VARCHAR":
        return True
    texts = [v.strip() for v in values]
    if ctype == "BOOLEAN":
        return all(v.lower() in ("true", "false") for v in texts)
    shape = {"BIGINT": _INT, "DOUBLE": _FLOAT, "DATE": _DATE, "TIMESTAMP": _STAMP}[ctype]
    if not all(len(v) <= 40 and shape.fullmatch(v) for v in texts):
        return False
    if ctype in ("BIGINT", "DOUBLE"):
        return True
    for start in range(0, len(values), 500):  # 2026-02-30 has the shape of a date and is not one
        chunk = ", ".join(f"({_lit(v)})" for v in values[start:start + 500])
        bad = con.execute(f"SELECT count(*) FROM (VALUES {chunk}) t(v) WHERE TRY_CAST(v AS {ctype}) IS NULL").fetchone()
        if bad and bad[0]:
            return False
    return True


def _column_types(con: duckdb.DuckDBPyConnection, fixture: Fixture) -> tuple[list[str], list[int]]:
    """A DuckDB type per column, and the positions of columns that hold only NULL and declare no type."""
    types: list[str] = []
    open_columns: list[int] = []
    for i, declared in enumerate(fixture.types):
        if declared:
            types.append(declared)
            continue
        values = [row[i] for row in fixture.rows if row[i] is not None]
        if not values:
            types.append(NULL_ONLY_TYPES[0])
            open_columns.append(i)
            continue
        types.append(next(t for t in INFER_TYPES if _fits(con, values, t)))
    return types, open_columns


def _create(con: duckdb.DuckDBPyConnection, table: str, fixture: Fixture, types: list[str]) -> None:
    cols = ", ".join(f"{_ident(c)} {t}" for c, t in zip(fixture.columns, types, strict=True))
    con.execute(f"CREATE OR REPLACE TABLE {table} ({cols})")
    for start in range(0, len(fixture.rows), 500):
        values = ", ".join("(" + ", ".join(_lit(v) for v in row) + ")" for row in fixture.rows[start:start + 500])
        try:
            con.execute(f"INSERT INTO {table} VALUES {values}")
        except duckdb.Error as exc:
            raise FixtureError(f"fixture {fixture.name}: a value does not fit its column type "
                               f"({str(exc).splitlines()[0]})",
                               "Fix the value, or give the column a type in the header (name:TYPE).") from exc


def _prepare(sql: str, dialect: str) -> tuple[str, dict[str, str]]:
    """The model as DuckDB SQL over private tables. Returns (sql, {table the model reads: private name})."""
    rendered = lineage.render(sql)[0]
    statement = classify(rendered, dialect)
    if statement.kind == "block" or statement.select is None:
        raise FixtureError(f"the model is not a single SELECT: {statement.reason or 'not a read'}",
                           "Give one SELECT statement (dbt Jinja ref/source/config is fine).")
    tree = statement.select.copy()
    names: dict[str, str] = {}
    for table in base_tables(tree, dialect):
        if not isinstance(table.this, exp.Identifier):
            raise FixtureError("the model reads a table function or a file; a unit test needs plain tables")
        ref = table_ref(table, dialect).lower().replace("`", "").replace('"', "")
        private = names.setdefault(ref, f"gv_t{len(names)}")
        if not table.alias:
            table.set("alias", exp.TableAlias(this=exp.to_identifier(table.name)))
        table.set("this", exp.to_identifier(private))
        table.set("db", None)
        table.set("catalog", None)
    for col in tree.find_all(exp.Column):
        if col.args.get("db") is not None or col.args.get("catalog") is not None:
            col.set("db", None)
            col.set("catalog", None)
    if dialect == "duckdb":
        return tree.sql(dialect="duckdb"), names
    out = translate(tree.sql(dialect=dialect), dialect, "duckdb")
    if out["warnings"]:
        raise FixtureError(f"translating the model from {dialect} to DuckDB warned ({out['warnings'][0]}); "
                           "the test was not run", "Test the model on its own engine, or simplify the expression.")
    return out["sql"], names


def _match(fixtures: list[Fixture], refs: dict[str, str]) -> tuple[dict[str, Fixture], list[str], list[str]]:
    """Which fixture serves which table of the model: an exact name first, then the last part of the name."""
    chosen: dict[str, Fixture] = {}
    used: set[str] = set()
    for ref in refs:
        exact = [f for f in fixtures if f.name == ref]
        loose = [f for f in fixtures if f.name.split(".")[-1] == ref.split(".")[-1]
                 and (ref.endswith("." + f.name) or f.name.endswith("." + ref))]
        pick = exact or loose
        if len(pick) > 1:
            raise FixtureError(f"more than one fixture fits table {ref}: {', '.join(f.name for f in pick)}",
                               "Name each fixture after the full table name (--given schema.table=path.csv).")
        if pick:
            chosen[ref] = pick[0]
            used.add(pick[0].name)
    missing = [ref for ref in refs if ref not in chosen]
    unused = [f.name for f in fixtures if f.name not in used]
    return chosen, missing, unused


def _load(con: duckdb.DuckDBPyConnection, model_sql: str, refs: dict[str, str],
          chosen: dict[str, Fixture]) -> dict[str, dict[str, str]]:
    """Create every fixture table; a column of only NULLs gets the first type the model binds with."""
    schema: dict[str, dict[str, str]] = {}
    open_columns: list[tuple[str, int]] = []
    typed: dict[str, list[str]] = {}
    for ref, fixture in chosen.items():
        types, unknown = _column_types(con, fixture)
        typed[ref] = types
        open_columns += [(ref, i) for i in unknown]
        _create(con, refs[ref], fixture, types)

    def binds() -> bool:
        try:
            con.execute(f"EXPLAIN {model_sql}")
            return True
        except duckdb.Error:
            return False

    if open_columns and not binds():
        # try type combinations for the NULL-only columns, a bounded number of them
        start = {ref: list(types) for ref, types in typed.items()}
        found = False
        for trial, combo in enumerate(itertools.product(NULL_ONLY_TYPES, repeat=min(len(open_columns), 4))):
            if trial >= MAX_TYPE_TRIALS:
                break
            for (ref, i), candidate in zip(open_columns, combo, strict=False):
                typed[ref][i] = candidate
            for ref in {ref for ref, _ in open_columns}:
                _create(con, refs[ref], chosen[ref], typed[ref])
            if binds():
                found = True
                break
        if not found:
            typed.update(start)
            for ref in {ref for ref, _ in open_columns}:
                _create(con, refs[ref], chosen[ref], typed[ref])
    for ref, fixture in chosen.items():
        schema[ref] = dict(zip(fixture.columns, typed[ref], strict=True))
    return schema


def _rows(con: duckdb.DuckDBPyConnection, relation: str, columns: list[str]) -> list[tuple]:
    cols = ", ".join(f"CAST({_ident(c)} AS VARCHAR)" for c in columns)
    return _run(con, f"SELECT {cols} FROM {relation}")


def _as_dicts(rows: list[tuple], columns: list[str], limit: int) -> list[dict[str, Any]]:
    ordered = sorted(rows, key=lambda r: [(v is None, v or "") for v in r])
    return [dict(zip(columns, r, strict=True)) for r in ordered[:limit]]


# -- the test ---------------------------------------------------------------------------------------------
def run_test(sql: str, given: list[Fixture], expect: Fixture | None = None, dialect: str = "duckdb",
             key: list[str] | None = None) -> dict[str, Any]:
    """Run the model on the fixtures. With `expect`: status ok when the rows match, fail when they differ.
    Without: status ok and the rows the model returns (`actual`), to write an expectation from."""
    started = time.monotonic()
    base: dict[str, Any] = {"action": "test", "engine": "duckdb", "dialect": dialect}
    con = None
    token = cancel.current()
    try:
        model_sql, refs = _prepare(sql, dialect)
        chosen, missing, unused = _match(given, refs)
        if missing:
            return {**base, "status": "error", "error": "No fixture for table(s) the model reads: "
                    + ", ".join(sorted(missing)), "missing": sorted(missing),
                    "next_step": "Add --given table=path.csv for each of them (MCP: given or given_rows), or "
                                 "write starter fixtures with --generate DIR."}
        con = _connect()
        if token is not None:   # an MCP client that cancels the call stops the model here too
            if token.cancelled:
                return {**base, "status": "error", "error": cancel.MESSAGE, "next_step": "Call again when needed."}
            token.attach(con)
        schema = _load(con, model_sql, refs, chosen)
        try:
            _run(con, f"CREATE TABLE gv_actual AS SELECT * FROM ({model_sql}) AS gv_model")
        except duckdb.InterruptException:
            if cancel.cancelled():
                return {**base, "status": "error", "error": cancel.MESSAGE, "next_step": "Call again when needed."}
            return {**base, "status": "error", "error": f"The model ran longer than {QUERY_TIMEOUT_S:g} s on "
                    "the fixtures.", "next_step": "Use smaller fixtures."}
        except duckdb.Error as exc:
            return {**base, "status": "error", "error": f"The model failed on the fixtures: "
                    f"{str(exc).splitlines()[0]}", "fixtures": schema,
                    "next_step": "Check the fixture columns and types against the model. A column with only "
                                 "empty cells has no type to infer: name it in the header (name:TYPE)."}
        described = con.execute("DESCRIBE gv_actual").fetchall()
        columns = [r[0] for r in described]
        actual_types = {r[0]: r[1] for r in described}
        actual = _rows(con, "gv_actual", columns)
        out: dict[str, Any] = {**base, "fixtures": schema, "columns": [{"name": c, "type": actual_types[c]}
                                                                         for c in columns],
                               "actual_rows": len(actual)}
        notes = []
        if unused:
            notes.append("Fixture(s) the model does not read: " + ", ".join(sorted(unused)) + ".")
        if dialect != "duckdb":
            notes.append(f"Translated from {dialect} to DuckDB for the test; the target engine may differ in details.")
        if notes:
            out["notes"] = notes
        if expect is None:
            out.update(status="ok", actual=_as_dicts(actual, columns, MAX_ACTUAL_ROWS),
                       truncated=len(actual) > MAX_ACTUAL_ROWS,
                       next_step="No expectation was given, so nothing was compared. Check `actual`, save it as "
                                 "the expected CSV and pass it with --expect (MCP: expect or expect_rows).")
        else:
            out.update(_compare(con, columns, actual_types, actual, expect, key))
        out["elapsed_s"] = round(time.monotonic() - started, 3)
        return out
    except FixtureError as exc:
        return {**base, "status": "error", "error": str(exc), "next_step": exc.next_step}
    except sqlglot.errors.SqlglotError as exc:
        return {**base, "status": "error", "error": f"Could not parse the model: {str(exc).splitlines()[0]}",
                "next_step": "Check the SQL and the dialect."}
    except duckdb.InterruptException:
        if not cancel.cancelled():
            raise
        return {**base, "status": "error", "error": cancel.MESSAGE, "next_step": "Call again when needed."}
    finally:
        if con is not None:
            if token is not None:
                token.detach(con)
            con.close()


def _compare(con: duckdb.DuckDBPyConnection, columns: list[str], actual_types: dict[str, str],
             actual: list[tuple], expect: Fixture, key: list[str] | None) -> dict[str, Any]:
    by_lower = {c.lower(): c for c in columns}
    wanted = [c.lower() for c in expect.columns]
    missing_cols = [c for c in expect.columns if c.lower() not in by_lower]
    extra_cols = [c for c in columns if c.lower() not in wanted]
    if missing_cols or extra_cols:
        return {"status": "fail", "passed": False, "expected_rows": len(expect.rows),
                "column_differences": {"missing_in_actual": missing_cols, "not_expected": extra_cols},
                "next_step": "The model's columns differ from the expected file: "
                             + "; ".join(x for x in (
                                 f"missing {', '.join(missing_cols)}" if missing_cols else "",
                                 f"not expected {', '.join(extra_cols)}" if extra_cols else "") if x)
                             + ". Fix the model or the expected header."}
    ordered = [by_lower[c] for c in wanted]          # the expected file's column order
    # Each expected column keeps the type its own values are written in (a NULL-only one takes the model's);
    # UNION ALL then lifts both sides to their common type, so 1 and 1.0 match and 15.5 never becomes 16.
    types, unknown = _column_types(con, expect)
    for i in unknown:
        types[i] = actual_types[ordered[i]]
    _create(con, "gv_expected", expect, types)
    names = ", ".join(_ident(c) for c in ordered)
    try:
        con.execute(f"CREATE TABLE gv_both AS SELECT 0 AS gv_side, {names} FROM gv_actual UNION ALL "
                    f"SELECT 1 AS gv_side, * FROM gv_expected")
    except duckdb.Error as exc:
        raise FixtureError("an expected column cannot be compared with the model's column of that name "
                           f"({str(exc).splitlines()[0]})",
                           "Write the expected values in the model's type; the types are in `columns`.") from exc
    actual = _rows(con, "(SELECT * FROM gv_both WHERE gv_side = 0)", ordered)
    expected = _rows(con, "(SELECT * FROM gv_both WHERE gv_side = 1)", ordered)
    a, e = Counter(actual), Counter(expected)
    only_actual = list((a - e).elements())
    only_expected = list((e - a).elements())
    out: dict[str, Any] = {"expected_rows": len(expected), "passed": not only_actual and not only_expected}
    if out["passed"]:
        out.update(status="ok", next_step=f"Passed: the model returns the {len(expected)} expected row(s).")
        return out
    out["status"] = "fail"
    changed: list[dict[str, Any]] = []
    if key:
        lowered = [k.lower() for k in key]
        unknown = [k for k in key if k.lower() not in wanted]
        if unknown:
            raise FixtureError(f"key column(s) not in the result: {', '.join(unknown)}",
                               "Pass --key with columns the model returns.")
        pos = [wanted.index(k) for k in lowered]

        def key_of(row: tuple) -> tuple:
            return tuple(row[p] for p in pos)

        left: dict[tuple, list[tuple]] = {}
        right: dict[tuple, list[tuple]] = {}
        for row in only_expected:
            left.setdefault(key_of(row), []).append(row)
        for row in only_actual:
            right.setdefault(key_of(row), []).append(row)
        paired_e: list[tuple] = []
        paired_a: list[tuple] = []
        for k in sorted(left, key=lambda t: [(v is None, v or "") for v in t]):
            if len(left[k]) == 1 and len(right.get(k, [])) == 1:  # one row each side: the same row, changed
                want, got = left[k][0], right[k][0]
                cells = {ordered[i]: {"expected": want[i], "actual": got[i]}
                         for i in range(len(ordered)) if want[i] != got[i]}
                changed.append({"key": dict(zip(key, k, strict=True)), "differences": cells})
                paired_e.append(want)
                paired_a.append(got)
        only_expected = list((Counter(only_expected) - Counter(paired_e)).elements())
        only_actual = list((Counter(only_actual) - Counter(paired_a)).elements())
    out["diff"] = {"missing": len(only_expected), "unexpected": len(only_actual), "changed": len(changed)}
    if only_expected:
        out["missing_rows"] = _as_dicts(only_expected, ordered, MAX_DIFF_ROWS)
    if only_actual:
        out["unexpected_rows"] = _as_dicts(only_actual, ordered, MAX_DIFF_ROWS)
    if changed:
        out["changed_rows"] = changed[:MAX_DIFF_ROWS]
    if max(len(only_expected), len(only_actual), len(changed)) > MAX_DIFF_ROWS:
        out["truncated"] = True
    parts = [f"{len(only_expected)} expected row(s) missing" if only_expected else "",
             f"{len(only_actual)} row(s) not expected" if only_actual else "",
             f"{len(changed)} row(s) with different values" if changed else ""]
    out["next_step"] = ("Failed: " + ", ".join(p for p in parts if p) + ". Fix the model, or the expected rows "
                        "when the new result is the right one."
                        + ("" if key or not (only_expected and only_actual)
                           else " Pass a key (--key id) to see which cells changed."))
    return out


# -- generating starter fixtures ----------------------------------------------------------------------------
def _csv_text(header: list[str], rows: list[list[str | None]]) -> str:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header)
    for row in rows:
        writer.writerow(["" if v is None else v for v in row])
    return buf.getvalue()


def generate(sql: str, dialect: str = "duckdb", seed: int = 0, rows: int = 8) -> dict[str, Any]:
    """Edge-case fixtures for every table the model reads, from the `--verify` generator, and the rows the model
    returns on them. Returns {"status", "files": {file name: csv text}, ...}; nothing is written here."""
    base: dict[str, Any] = {"action": "test_generate", "engine": "duckdb", "dialect": dialect, "seed": seed}
    rows = max(1, min(int(rows), 50))
    rendered = lineage.render(sql)[0]
    names: dict[str, str] = {}
    try:
        prepared, _ = verify._prepare(rendered, dialect, names)
    except verify.Unsupported as exc:
        return {**base, "status": "error", "error": f"Cannot generate fixtures for this model: {exc}",
                "next_step": "Write the fixtures by hand (CSV with a header line)."}
    except sqlglot.errors.SqlglotError as exc:
        return {**base, "status": "error", "error": f"Could not parse the model: {str(exc).splitlines()[0]}",
                "next_step": "Check the SQL and the dialect."}
    tree = sqlglot.parse_one(prepared, read="duckdb")
    schema, _ = verify._build_schema(names, [tree], None, dialect)
    runner = verify.Runner(schema, time.monotonic() + 20.0)
    try:
        try:
            valid = verify._fit_types(runner, schema, verify._group_types(schema), prepared)
        except (verify.Unsupported, verify._BadCase) as exc:
            return {**base, "status": "error", "error": f"Cannot generate fixtures for this model: {exc}",
                    "next_step": "Write the fixtures by hand (CSV with a header line)."}
        pools = verify._Pools(verify._anchors([tree]), False)
        rng = random.Random(seed)  # noqa: S311 - test data, not secrets
        best: verify.Case | None = None
        best_rows = -1
        for index in range(2, 60):  # the first two draws are the empty and the one-row case
            case = verify._draw(rng, schema, valid, pools, runner, index, "UTC")
            size = min((len(r) for r in case.rows.values()), default=0)
            if size == 0 or max(len(r) for r in case.rows.values()) > rows:
                continue
            try:
                result = runner.run(case, [prepared])[0]
            except verify._BadCase:
                continue
            if result[0] != "rows":
                continue
            produced = sum(result[1][1].values())
            if best is None or produced > best_rows:  # prefer data the model returns something for
                best, best_rows = case, produced
            if produced >= 2:
                break
    finally:
        runner.close()
    if best is None:
        return {**base, "status": "error", "error": "No generated data set ran the model successfully.",
                "next_step": "Write the fixtures by hand (CSV with a header line)."}
    files: dict[str, str] = {}
    fixtures: list[Fixture] = []
    tables: dict[str, str] = {}
    for gv in sorted(schema.tables):
        table = schema.tables[gv]
        cols = list(table.columns)
        header = [f"{c}:{best.types[(gv, c)]}" for c in cols]
        file_name = _FILE_SAFE.sub("_", table.ref) + ".csv"
        text = _csv_text(header, best.rows.get(gv) or [])
        files[file_name] = text
        tables[table.ref] = file_name
        fixtures.append(parse_csv(text, table.ref, file_name))
    result = run_test(sql, fixtures, None, dialect)
    if result.get("status") != "ok":
        return {**base, "status": "error", "error": "The model failed on the generated fixtures: "
                + str(result.get("error")), "next_step": "Write the fixtures by hand (CSV with a header line)."}
    con = _connect()
    try:  # the full result (not the capped preview) as expected.csv
        model_sql, refs = _prepare(sql, dialect)
        chosen, _, _ = _match(fixtures, refs)
        _load(con, model_sql, refs, chosen)
        con.execute(f"CREATE TABLE gv_actual AS SELECT * FROM ({model_sql}) AS gv_model")
        described = con.execute("DESCRIBE gv_actual").fetchall()
        out_cols = [r[0] for r in described]
        out_rows = sorted(_rows(con, "gv_actual", out_cols), key=lambda r: [(v is None, v or "") for v in r])
    finally:
        con.close()
    files["expected.csv"] = _csv_text([f"{r[0]}:{r[1]}" for r in described], [list(r) for r in out_rows])
    return {**base, "status": "ok", "tables": tables, "expected": "expected.csv", "expected_rows": len(out_rows),
            "files": files,
            "next_step": "Review the fixtures and expected.csv: expected.csv is what the model returns today, not "
                         "proof that it is right. Then run the test with --given for each table and --expect."}


def write_generated(result: dict[str, Any], folder: str) -> dict[str, Any]:
    """Write the generated files into an existing or new folder, and replace `files` by their paths."""
    from .lint_files import write_utf8_file

    if result.get("status") != "ok":
        return result
    root = Path(folder)
    root.mkdir(parents=True, exist_ok=True)
    written = []
    for name, text in result["files"].items():
        target = root / name
        write_utf8_file(target, text, label="fixture file", newline="")
        written.append(str(target))
    out = {k: v for k, v in result.items() if k != "files"}
    out["written"] = written
    given = " ".join(f"--given {ref}={root / name}" for ref, name in result["tables"].items())
    out["command"] = f"gulliver test MODEL.sql {given} --expect {root / 'expected.csv'}"
    return out


# -- CLI and MCP glue ---------------------------------------------------------------------------------------
def for_agent(sql: str, given: list[str] | None = None, given_rows: dict[str, Any] | None = None,
              expect: str | None = None, expect_rows: Any = None, key: list[str] | None = None,
              dialect: str = "duckdb", generate_dir: str | None = None, seed: int = 0,
              generate_inline: bool = False, settings: Any = None,
              connection: str | None = None) -> dict[str, Any]:
    """One entry point for the CLI and the MCP tool. `generate_dir` writes the starter fixtures there (CLI);
    `generate_inline` returns them as text in `files` (MCP: the tool itself writes nothing).

    The rows a test shows (actual, missing, unexpected, changed cells) pass the result guard with the policy of
    `settings` (the default connection's, or `connection`), or the built-in policy without settings."""
    return guard_rows(_for_agent(sql, given, given_rows, expect, expect_rows, key, dialect, generate_dir, seed,
                                 generate_inline), settings, connection)


def _guard_context(settings: Any, connection: str | None) -> tuple[Any, Any]:
    from .config import Budget, ConfigError, Connection, Settings

    if settings is not None:
        try:
            return settings, settings.connection(connection)
        except ConfigError:
            pass
    conn = Connection("test", "duckdb", {})
    return Settings(connections={"test": conn}, default_connection="test", budget=Budget(),
                    state_dir=Path(".gulliver")), conn


def guard_rows(result: dict[str, Any], settings: Any = None, connection: str | None = None) -> dict[str, Any]:
    """Send every row a test result shows through the result guard: secrets are masked, columns the policy
    masks or denies stay hidden (custom [policy.patterns] included), and the result is marked untrusted.
    Fixture rows are often copied from real tables, so they are data like any other."""
    from . import guard
    from .config import ConfigError

    lists = [k for k in ("actual", "missing_rows", "unexpected_rows") if result.get(k)]
    changed = result.get("changed_rows") or []
    if not lists and not changed:
        return result
    notes: dict[str, Any] = {}

    def protect(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, str]]:
        columns = list(dict.fromkeys(c for r in rows for c in r))
        full = [{c: r.get(c) for c in columns} for r in rows]
        out = guard.guard_preview(ctx_settings, conn, columns, full, {})
        for key in ("data_warnings", "sensitive_columns", "injection"):
            for item in out.get(key) or []:
                if item not in notes.setdefault(key, []):
                    notes[key].append(item)
        if out.get("truncated_by"):
            notes["truncated_by"] = out["truncated_by"]
        renamed = dict(zip(columns, out["columns"], strict=True))
        return [{renamed[c]: g.get(renamed[c]) for c in src} for src, g in zip(rows, out["preview"], strict=False)], renamed

    try:
        ctx_settings, conn = _guard_context(settings, connection)
        for key in lists:
            result[key], _ = protect(result[key])
        if changed:
            sides = {}
            for side in ("expected", "actual"):
                sides[side] = protect([{**row["key"], **{c: d[side] for c, d in row["differences"].items()}}
                                       for row in changed])
            (want, names), (got, _) = sides["expected"], sides["actual"]
            kept = []
            for row, w, g in zip(changed, want, got, strict=False):
                kept.append({"key": {names[k]: w.get(names[k]) for k in row["key"]},
                             "differences": {names[c]: {"expected": w.get(names[c]), "actual": g.get(names[c])}
                                             for c in row["differences"]}})
            result["changed_rows"] = kept
    except ConfigError as exc:   # a policy that cannot be read: show no rows rather than unguarded ones
        for key in (*lists, "changed_rows"):
            result.pop(key, None)
        result.setdefault("notes", []).append(f"Rows are not shown: the result policy could not be read ({exc}).")
        return result
    result.update(untrusted=True, data_notice=guard.DATA_NOTICE, **notes)
    return result


def _for_agent(sql: str, given: list[str] | None, given_rows: dict[str, Any] | None, expect: str | None,
               expect_rows: Any, key: list[str] | None, dialect: str, generate_dir: str | None, seed: int,
               generate_inline: bool) -> dict[str, Any]:
    try:
        if generate_inline:
            return generate(sql, dialect, seed)
        if generate_dir is not None:
            return write_generated(generate(sql, dialect, seed), generate_dir)
        fixtures = [parse_given(spec) for spec in given or []]
        for name, rows in (given_rows or {}).items():
            table = table_name(str(name))
            if table is None:
                raise FixtureError(f"'{name}' is not a usable table name")
            fixtures.append(from_rows(rows, table))
        names = [f.name for f in fixtures]
        if len(set(names)) != len(names):
            raise FixtureError("the same table is given twice")
        if expect and expect_rows is not None:
            raise FixtureError("give expect (a CSV file) or expect_rows, not both")
        expected = None
        if expect:
            expected = read_fixture_file(expect, "expected")
        elif expect_rows is not None:
            if isinstance(expect_rows, list) and not expect_rows:
                raise FixtureError("expect_rows is empty: to expect no rows, use a CSV file with only the header "
                                   "line (the columns are needed)")
            expected = from_rows(expect_rows, "expected")
        return run_test(sql, fixtures, expected, dialect, key)
    except FixtureError as exc:
        return {"status": "error", "action": "test", "error": str(exc), "next_step": exc.next_step}
    except (OSError, ValueError) as exc:
        return {"status": "error", "action": "test", "error": str(exc),
                "next_step": "Check the fixture paths (CSV files) and try again."}


def render_text(result: dict[str, Any]) -> str:
    lines: list[str] = []
    status = result.get("status")
    if status == "error":
        lines.append(f"error: {result.get('error')}")
    elif "written" in result:
        lines += ["Wrote:", *(f"  {p}" for p in result["written"]), "", result["command"]]
    elif "passed" in result:
        lines.append(("PASS" if result["passed"] else "FAIL")
                     + f": {result['actual_rows']} actual row(s), {result['expected_rows']} expected")
        if result.get("column_differences"):
            d = result["column_differences"]
            if d["missing_in_actual"]:
                lines.append("  columns missing in the result: " + ", ".join(d["missing_in_actual"]))
            if d["not_expected"]:
                lines.append("  columns not expected: " + ", ".join(d["not_expected"]))
        for label, key in (("missing (expected, not returned)", "missing_rows"),
                           ("unexpected (returned, not expected)", "unexpected_rows")):
            for row in result.get(key) or []:
                lines.append(f"  - {label}: " + ", ".join(f"{k}={v}" for k, v in row.items()))
        for row in result.get("changed_rows") or []:
            where = ", ".join(f"{k}={v}" for k, v in row["key"].items())
            cells = "; ".join(f"{c}: expected {d['expected']}, got {d['actual']}"
                              for c, d in row["differences"].items())
            lines.append(f"  - changed [{where}]: {cells}")
        if result.get("truncated"):
            lines.append(f"  ... only the first {MAX_DIFF_ROWS} of each kind are listed")
    else:
        cols = [c["name"] for c in result.get("columns") or []]
        lines.append(" | ".join(cols))
        for row in result.get("actual") or []:
            lines.append(" | ".join("" if row[c] is None else str(row[c]) for c in cols))
    for note in result.get("notes") or []:
        lines.append(f"note: {note}")
    lines.append(f"\nnext: {result.get('next_step', '')}")
    return "\n".join(lines)
