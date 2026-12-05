"""Migration lint: DDL that locks, rewrites or breaks (rules GM001+).

Scale lint (GV...) looks at reads. A migration is the opposite: a few short statements that can block every
writer of a big table, rewrite it, or break the readers. These rules look at the statements scale lint skips
as "not a read":

  GM001  add-not-null-without-default   ADD COLUMN ... NOT NULL without DEFAULT fails on a table with rows
  GM002  index-not-concurrent           CREATE / DROP INDEX without CONCURRENTLY blocks writes (Postgres)
  GM003  drop-column                    readers of the column break; the data is gone
  GM004  drop-table                     readers break; the data is gone
  GM005  column-type-change             rewrites the table under an exclusive lock, and may fail on old values
  GM006  not-idempotent                 no IF EXISTS / IF NOT EXISTS: a second run of the migration fails
  GM007  set-not-null                   scans the whole table under an exclusive lock (Postgres)
  GM008  constraint-validates-under-lock  FOREIGN KEY / CHECK without NOT VALID, UNIQUE / PRIMARY KEY that
                                        builds its index inside ALTER TABLE (Postgres)
  GM009  rename                         readers that use the old name break
  GM010  long-transaction               several locking statements, or DDL plus a backfill, in one transaction
  GM011  concurrently-in-transaction    CREATE / DROP INDEX CONCURRENTLY cannot run inside a transaction
  GM012  full-table-write               UPDATE / DELETE without WHERE, or TRUNCATE

A table the same migration creates is new and empty, so nothing on it locks or breaks anyone: the lock and
NOT NULL rules skip it. With table sizes (a connection's catalog metadata, free) the lock rules become errors
on big tables, info on small ones, and the findings are ranked by table size.

Off by default in `gulliver lint`: use `--migrations`, `[lint] migrations = "on"`, or a file that looks like a
migration (see `is_migration_path`; then nothing is reported above `warn`, so a lint run that passed still
passes). It never runs anything.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePath
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from .identifiers import TableRef

RULES = {
    "GM001": "add-not-null-without-default",
    "GM002": "index-not-concurrent",
    "GM003": "drop-column",
    "GM004": "drop-table",
    "GM005": "column-type-change",
    "GM006": "not-idempotent",
    "GM007": "set-not-null",
    "GM008": "constraint-validates-under-lock",
    "GM009": "rename",
    "GM010": "long-transaction",
    "GM011": "concurrently-in-transaction",
    "GM012": "full-table-write",
}
# id -> (default severity, what it means, how to fix)
RULE_DOCS: dict[str, tuple[str, str, str]] = {
    "GM001": ("error", "ADD COLUMN ... NOT NULL without a DEFAULT fails as soon as the table has rows.",
              "Add the column nullable (or with a DEFAULT), backfill it in batches, then set NOT NULL."),
    "GM002": ("warn", "CREATE INDEX / DROP INDEX without CONCURRENTLY blocks every write to the table until it "
                      "is done (Postgres).",
              "Use CREATE INDEX CONCURRENTLY / DROP INDEX CONCURRENTLY, outside a transaction."),
    "GM003": ("warn", "Dropping a column breaks every query, view and model that still reads it, and the data "
                      "is gone.",
              "Check the readers first (gulliver_impact table.column), stop writing the column, then drop it "
              "in a later release."),
    "GM004": ("warn", "Dropping a table (or schema) breaks every reader, and the data is gone.",
              "Check the readers first (gulliver_impact table); rename or archive before you drop."),
    "GM005": ("warn", "Changing a column's type rewrites the whole table under an exclusive lock on most "
                      "engines, and fails when an old value does not fit the new type.",
              "Add a new column with the new type, backfill it in batches, switch the readers, then drop the "
              "old column."),
    "GM006": ("info", "Without IF EXISTS / IF NOT EXISTS the statement fails when the migration runs a second "
                      "time (a retry after a half-applied run).",
              "Add IF EXISTS to DROP and IF NOT EXISTS to CREATE / ADD COLUMN."),
    "GM007": ("warn", "SET NOT NULL scans the whole table while it holds an exclusive lock (Postgres).",
              "Add CHECK (col IS NOT NULL) NOT VALID, VALIDATE CONSTRAINT it, then SET NOT NULL (Postgres 12+ "
              "skips the scan when a valid check exists)."),
    "GM008": ("warn", "Adding a FOREIGN KEY or CHECK without NOT VALID checks every row under a lock; adding "
                      "UNIQUE or PRIMARY KEY builds its index inside ALTER TABLE, blocking writes (Postgres).",
              "FOREIGN KEY / CHECK: add it NOT VALID, then VALIDATE CONSTRAINT in a second statement. UNIQUE / "
              "PRIMARY KEY: CREATE UNIQUE INDEX CONCURRENTLY first, then ADD CONSTRAINT ... USING INDEX."),
    "GM009": ("warn", "Renaming a table or column breaks every reader that still uses the old name.",
              "Add the new name next to the old one (a new column, or a view with the old name), move the "
              "readers, then remove the old name."),
    "GM010": ("warn", "One transaction takes locks on several existing tables, or mixes DDL with a data "
                      "backfill: every lock is held until COMMIT.",
              "Split the migration: one short transaction per table, and backfill data outside the DDL "
              "transaction, in batches."),
    "GM011": ("error", "CREATE INDEX CONCURRENTLY and DROP INDEX CONCURRENTLY cannot run inside a transaction "
                       "block (Postgres): the migration fails.",
              "Move the statement out of BEGIN ... COMMIT (most migration tools have a no-transaction mode)."),
    "GM012": ("warn", "UPDATE or DELETE without WHERE (or TRUNCATE) touches every row in one statement: a long "
                      "lock, a long transaction and a lot of write-ahead log.",
              "Backfill in batches with a WHERE on the key, or confirm the table is small."),
}
SEVERITY_ORDER = {"error": 0, "warn": 1, "info": 2}
SIZE_RULES = frozenset({"GM002", "GM005", "GM007", "GM008", "GM012"})  # how bad depends on the table size
NEW_TABLE_SKIPS = frozenset({"GM001", "GM002", "GM003", "GM005", "GM007", "GM008", "GM009", "GM012"})
POSTGRES_ONLY = frozenset({"GM002", "GM007", "GM008", "GM011"})
BIG_TABLE_ROWS = 1_000_000
SMALL_TABLE_ROWS = 10_000
MAX_FINDINGS = 200
MAX_STATEMENTS = 2_000
MODES = ("auto", "on", "off")

_DDL_START = re.compile(r"(?i)(?:ALTER|CREATE|DROP|TRUNCATE)\b")
# Flyway V1__init.sql / R__view.sql, numbered 0001_init.sql or 20240101120000_add_x.sql, *.up.sql / *.down.sql
_MIGRATION_FILE = re.compile(r"(?i)(?:[VUR]\d*(?:[._]\d+)*__\w[\w.\- ]*|\d{3,}[_\-]\w[\w.\- ]*|[\w.\- ]+\.(?:up|down))\.sql")
_MIGRATION_DIRS = frozenset({"migrations", "migration", "migrate", "db_migrations", "flyway", "alembic",
                             "liquibase", "changelogs", "schema_migrations"})


def rules() -> list[dict[str, Any]]:
    return [{"rule": rid, "name": name, "default_severity": RULE_DOCS[rid][0], "description": RULE_DOCS[rid][1],
             "fix": RULE_DOCS[rid][2], "autofix": "none"} for rid, name in RULES.items()]


def mode_from(value: Any) -> str:
    """`[lint] migrations`: "auto" (default), "on" or "off"; true and false also work."""
    if value is True:
        return "on"
    if value is False:
        return "off"
    text = str(value).strip().lower()
    if text not in MODES:
        raise ValueError(f"migrations = {value!r}: use \"auto\", \"on\" or \"off\"")
    return text


def is_migration_path(path: str | PurePath) -> bool:
    """True for a .sql file that is named or filed like a migration (a migrations/ folder, V1__x.sql,
    0001_x.sql, x.up.sql). Only the path is looked at."""
    p = PurePath(str(path))
    if p.suffix.lower() != ".sql":
        return False
    if any(part.lower() in _MIGRATION_DIRS for part in p.parts[:-1]):
        return True
    return bool(_MIGRATION_FILE.fullmatch(p.name))


@dataclass
class MigrationFinding:
    rule: str
    severity: str
    message: str
    statement: int                 # 1-based statement number
    table: str | None = None
    table_rows: int | None = None
    table_bytes: int | None = None

    @property
    def name(self) -> str:
        return RULES[self.rule]

    @property
    def fix(self) -> str:
        return RULE_DOCS[self.rule][2]

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"rule": self.rule, "name": self.name, "severity": self.severity,
                               "message": self.message, "fix": self.fix, "statement": self.statement}
        if self.table:
            out["table"] = self.table
        if self.table_rows is not None:
            out["table_rows"] = self.table_rows
        if self.table_bytes is not None:
            out["table_bytes"] = self.table_bytes
        return out


def _name(table: exp.Expression | None) -> str | None:
    if not isinstance(table, exp.Table) or not table.name:
        return None
    return ".".join(p for p in (table.catalog, table.db, table.name) if p).lower()


def _parse(sql: str, dialect: str) -> exp.Expression | None:
    logger = logging.getLogger("sqlglot")
    before = logger.disabled
    logger.disabled = True  # "falling back to Command" is expected for DDL sqlglot does not model
    try:
        return sqlglot.parse_one(sql, read=dialect)
    except (SqlglotError, ValueError, RecursionError):
        return None
    finally:
        logger.disabled = before


def _constraint_kinds(column: exp.ColumnDef) -> list[exp.Expression]:
    return [c.args.get("kind") for c in column.args.get("constraints") or [] if c.args.get("kind") is not None]


def _has_value_for_old_rows(column: exp.ColumnDef) -> bool:
    kinds = _constraint_kinds(column)
    if any(isinstance(k, (exp.DefaultColumnConstraint, exp.GeneratedAsIdentityColumnConstraint,
                          exp.AutoIncrementColumnConstraint, exp.ComputedColumnConstraint)) for k in kinds):
        return True
    dtype = column.args.get("kind")
    return dtype is not None and "SERIAL" in dtype.sql().upper()


def _is_not_null(column: exp.ColumnDef) -> bool:
    for kind in _constraint_kinds(column):
        if isinstance(kind, exp.PrimaryKeyColumnConstraint):
            return True
        if isinstance(kind, exp.NotNullColumnConstraint) and not kind.args.get("allow_null"):
            return True
    return False


def _statement(tree: exp.Expression, dialect: str, in_tx: bool) -> list[tuple[str, str, str | None]]:
    """(rule, message, table) for one parsed statement."""
    out: list[tuple[str, str, str | None]] = []
    if isinstance(tree, exp.Alter) and str(tree.args.get("kind") or "").upper() == "TABLE":
        table = _name(tree.this)
        shown = table or "the table"
        for action in tree.args.get("actions") or []:
            if isinstance(action, exp.ColumnDef):
                col = action.name
                if _is_not_null(action) and not _has_value_for_old_rows(action):
                    out.append(("GM001", f"{shown}: new column {col} is NOT NULL and has no DEFAULT, so the "
                                         "statement fails when the table has rows", table))
                if not action.args.get("exists"):
                    out.append(("GM006", f"{shown}: ADD COLUMN {col} has no IF NOT EXISTS", table))
            elif isinstance(action, exp.Drop):
                kind = str(action.args.get("kind") or "").upper()
                if kind == "COLUMN":
                    cols = ", ".join(c.name for c in action.args.get("tables") or [] if getattr(c, "name", ""))
                    out.append(("GM003", f"{shown}: drops column {cols or '(unnamed)'}", table))
                    if not action.args.get("exists"):
                        out.append(("GM006", f"{shown}: DROP COLUMN {cols} has no IF EXISTS", table))
            elif isinstance(action, exp.AlterColumn):
                col = action.name
                if action.args.get("dtype") is not None:
                    out.append(("GM005", f"{shown}: changes the type of {col} to "
                                         f"{action.args['dtype'].sql(dialect=dialect)}", table))
                elif action.args.get("allow_null") is False and not action.args.get("drop"):
                    out.append(("GM007", f"{shown}: SET NOT NULL on {col} scans every row under an exclusive "
                                         "lock", table))
            elif isinstance(action, exp.AddConstraint):
                kinds = {type(n) for n in action.find_all(exp.ForeignKey, exp.CheckColumnConstraint,
                                                          exp.UniqueColumnConstraint, exp.PrimaryKey)}
                validates = kinds & {exp.ForeignKey, exp.CheckColumnConstraint}
                if validates and not tree.args.get("not_valid"):
                    what = "FOREIGN KEY" if exp.ForeignKey in validates else "CHECK"
                    out.append(("GM008", f"{shown}: adds a {what} constraint without NOT VALID, so every row "
                                         "is checked under a lock", table))
                if kinds & {exp.UniqueColumnConstraint, exp.PrimaryKey}:
                    what = "PRIMARY KEY" if exp.PrimaryKey in kinds else "UNIQUE"
                    out.append(("GM008", f"{shown}: adds a {what} constraint, which builds its index while "
                                         "writes are blocked", table))
            elif isinstance(action, exp.RenameColumn):
                out.append(("GM009", f"{shown}: renames column {action.this.name} to "
                                     f"{action.args['to'].name}", table))
            elif isinstance(action, exp.AlterRename):
                out.append(("GM009", f"{shown}: renames the table to {_name(action.this) or '?'}", table))
    elif isinstance(tree, exp.Create):
        kind = str(tree.args.get("kind") or "").upper()
        if kind == "INDEX" and isinstance(tree.this, exp.Index):
            table = _name(tree.this.args.get("table"))
            index = tree.this.name or "(unnamed)"
            if tree.args.get("concurrently"):
                if in_tx:
                    out.append(("GM011", f"CREATE INDEX CONCURRENTLY {index} is inside a transaction block",
                                table))
            else:
                out.append(("GM002", f"{table or 'the table'}: CREATE INDEX {index} without CONCURRENTLY "
                                     "blocks writes while the index is built", table))
            if not tree.args.get("exists"):
                out.append(("GM006", f"CREATE INDEX {index} has no IF NOT EXISTS", table))
        elif kind == "TABLE" and not tree.args.get("exists") and not tree.args.get("replace"):
            target = tree.this.this if isinstance(tree.this, exp.Schema) else tree.this
            temporary = any(isinstance(p, exp.TemporaryProperty)
                            for p in (tree.args.get("properties").expressions if tree.args.get("properties") else []))
            if not temporary:
                out.append(("GM006", f"CREATE TABLE {_name(target) or '?'} has no IF NOT EXISTS", None))
    elif isinstance(tree, exp.Drop):
        kind = str(tree.args.get("kind") or "").upper()
        names = [n for n in (_name(t) for t in tree.args.get("tables") or [tree.this]) if n]
        shown = ", ".join(names) or "?"
        if kind in ("TABLE", "SCHEMA", "DATABASE"):
            for name in names or [None]:
                out.append(("GM004", f"drops {kind.lower()} {name or shown}"
                                     + (" with CASCADE: dependent objects go too" if tree.args.get("cascade") else ""),
                            name if kind == "TABLE" else None))
        elif kind == "INDEX":
            if tree.args.get("concurrently"):
                if in_tx:
                    out.append(("GM011", f"DROP INDEX CONCURRENTLY {shown} is inside a transaction block", None))
            else:
                out.append(("GM002", f"DROP INDEX {shown} without CONCURRENTLY blocks reads and writes of its "
                                     "table until it is done", None))
        if kind in ("TABLE", "SCHEMA", "DATABASE", "INDEX", "VIEW") and not tree.args.get("exists"):
            out.append(("GM006", f"DROP {kind} {shown} has no IF EXISTS", None))
    elif isinstance(tree, (exp.Update, exp.Delete)):
        if tree.args.get("where") is None:
            table = _name(tree.this)
            verb = "UPDATE" if isinstance(tree, exp.Update) else "DELETE"
            out.append(("GM012", f"{table or 'the table'}: {verb} without WHERE touches every row in one "
                                 "statement", table))
    elif isinstance(tree, exp.TruncateTable):
        for t in tree.expressions:
            out.append(("GM012", f"{_name(t) or 'the table'}: TRUNCATE removes every row and takes an exclusive "
                                 "lock", _name(t)))
    return out


def _transaction_edge(text: str) -> str | None:
    """"begin" or "end" for a statement that opens or closes a transaction, else None."""
    words = text.upper().split(None, 2)[:2]
    first, second = (words + ["", ""])[:2]
    if first == "START" and second == "TRANSACTION":
        return "begin"
    if first == "BEGIN" and second in ("", "TRANSACTION", "WORK", "ISOLATION", "READ", "DEFERRABLE", "NOT"):
        return "begin"
    if first == "COMMIT" or (first == "ROLLBACK" and second != "TO"):
        return "end"
    if first == "END" and second in ("", "TRANSACTION", "WORK"):
        return "end"
    return None


def _locked_tables(tree: exp.Expression) -> list[str]:
    """The existing tables a statement takes a schema lock on."""
    if isinstance(tree, exp.Alter) and str(tree.args.get("kind") or "").upper() == "TABLE":
        names = [_name(tree.this)]
    elif isinstance(tree, exp.Create) and isinstance(tree.this, exp.Index) and not tree.args.get("concurrently"):
        names = [_name(tree.this.args.get("table"))]
    elif isinstance(tree, exp.Drop) and str(tree.args.get("kind") or "").upper() == "TABLE":
        names = [_name(t) for t in tree.args.get("tables") or [tree.this]]
    elif isinstance(tree, exp.TruncateTable):
        names = [_name(t) for t in tree.expressions]
    else:
        names = []
    return [n for n in names if n]


def _created_table(tree: exp.Expression) -> str | None:
    if isinstance(tree, exp.Create) and str(tree.args.get("kind") or "").upper() == "TABLE":
        return _name(tree.this.this if isinstance(tree.this, exp.Schema) else tree.this)
    return None


def _matches(a: str, b: str) -> bool:
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def lint_statements(statements: list[tuple[int, str]], dialect: str = "postgres",
                    table_info: Callable[[list[str]], dict[str, dict] | None] | None = None,
                    ) -> tuple[list[MigrationFinding], list[dict[str, Any]], int]:
    """Check the statements of ONE migration, in order. `statements` is (number, sql) per statement.

    `table_info(refs)` returns catalog metadata per table ({"rows": ..., "bytes": ...}), as
    lint_files.Metadata.for_tables does. Returns (findings ranked worst first, statements that could not be
    analyzed, how many statements were DDL or data changes)."""
    dialect = dialect.lower()
    findings: list[MigrationFinding] = []
    unchecked: list[dict[str, Any]] = []
    created: set[str] = set()
    quoted: dict[str, str] = {}         # table as findings name it -> quoted reference, for names written in quotes
    checked = 0
    tx_start: int | None = None
    tx_locked: dict[str, int] = {}      # existing table -> first statement that locks it, in the open transaction
    tx_backfill: int | None = None

    def close_transaction() -> None:
        nonlocal tx_start, tx_backfill
        if tx_start is not None:
            if len(tx_locked) >= 2:
                findings.append(MigrationFinding(
                    "GM010", RULE_DOCS["GM010"][0],
                    f"the transaction that starts at statement {tx_start} takes locks on {len(tx_locked)} existing "
                    f"tables ({', '.join(sorted(tx_locked)[:5])}) and holds them all until COMMIT", tx_start))
            elif tx_locked and tx_backfill is not None:
                findings.append(MigrationFinding(
                    "GM010", RULE_DOCS["GM010"][0],
                    f"the transaction that starts at statement {tx_start} changes the schema of "
                    f"{next(iter(sorted(tx_locked)))} and rewrites data (statement {tx_backfill}): the schema "
                    "lock is held for the whole backfill", tx_start))
        tx_start, tx_backfill = None, None
        tx_locked.clear()

    for number, sql in statements[:MAX_STATEMENTS]:
        text = sql.strip()
        edge = _transaction_edge(text)
        if edge is not None:
            close_transaction()
            tx_start = number if edge == "begin" else None
            continue
        tree = _parse(text, dialect)
        if tree is None or isinstance(tree, exp.Command):
            if _DDL_START.match(text):
                checked += 1
                unchecked.append({"statement": number, "reason": "Gulliver does not model this DDL form; it was "
                                                                 "not checked"})
            continue
        if not isinstance(tree, (exp.Alter, exp.Create, exp.Drop, exp.Update, exp.Delete, exp.TruncateTable)):
            continue
        checked += 1
        for rule, message, table in _statement(tree, dialect, tx_start is not None):
            if rule in POSTGRES_ONLY and dialect != "postgres":
                continue
            is_new = table is not None and any(_matches(table, c) for c in created)
            if is_new and rule in NEW_TABLE_SKIPS:
                continue
            findings.append(MigrationFinding(rule, RULE_DOCS[rule][0], message, number, table))
        if tx_start is not None:
            for locked in _locked_tables(tree):
                if not any(_matches(locked, c) for c in created):
                    tx_locked.setdefault(locked, number)
        if tx_start is not None and isinstance(tree, (exp.Update, exp.Delete)):
            target = _name(tree.this)
            if not (target and any(_matches(target, c) for c in created)):
                tx_backfill = tx_backfill or number
        new = _created_table(tree)
        if new:
            created.add(new)
        for node in tree.find_all(exp.Table):
            plain = _name(node)
            if plain and plain not in quoted and any(
                    isinstance(node.args.get(k), exp.Identifier) and node.args[k].args.get("quoted")
                    for k in ("this", "db", "catalog")):
                quoted[plain] = TableRef(node, dialect).sql()
    close_transaction()

    if table_info is not None:
        refs = sorted({f.table for f in findings if f.table})
        try:
            # a name the migration writes in quotes ("Order", s."odd.name") is looked up quoted, so it is the
            # same table the statement changes (identifiers.py); plain names are looked up as before
            found = table_info([quoted.get(r, r) for r in refs]) or {}
            infos = {r: found.get(quoted.get(r, r).lower()) or found.get(r) for r in refs}
        except Exception:  # sizes are a bonus: a catalog problem must not hide the findings
            infos = {}
        for f in findings:
            info = infos.get(f.table or "")
            if not info:
                continue
            f.table_rows = info.get("rows") if isinstance(info.get("rows"), int) else None
            f.table_bytes = info.get("bytes") if isinstance(info.get("bytes"), int) else None
            if f.rule in SIZE_RULES and f.table_rows is not None:
                if f.table_rows >= BIG_TABLE_ROWS:
                    f.severity = "error"
                    f.message += f" ({f.table_rows:,} rows: this will block for a long time)"
                elif f.table_rows < SMALL_TABLE_ROWS:
                    f.severity = "info"
                    f.message += f" ({f.table_rows:,} rows: small, so the lock is short)"
    findings.sort(key=lambda f: (SEVERITY_ORDER[f.severity], -(f.table_rows or -1), f.statement, f.rule))
    return findings, unchecked, checked


def cap_severity(findings: list[MigrationFinding], ceiling: str = "warn") -> None:
    """Auto-detected migration files: report, but never above `ceiling` (a lint run that passed still passes)."""
    for f in findings:
        if SEVERITY_ORDER[f.severity] < SEVERITY_ORDER[ceiling]:
            f.severity = ceiling


def lint_sql(sql: str, dialect: str = "postgres",
             table_info: Callable[[list[str]], dict[str, dict] | None] | None = None) -> dict[str, Any]:
    """Lint the text of one migration (any number of statements). No database is needed; nothing runs."""
    from .lint_files import split_statements

    dialect = (dialect or "postgres").lower()
    try:
        chunks = split_statements(sql, dialect)
    except SqlglotError as exc:
        return {"status": "error", "action": "migration_lint", "error": f"Could not read the SQL for dialect "
                f"'{dialect}': {str(exc).splitlines()[0]}", "next_step": "Check the SQL and the dialect."}
    statements = [(c.index, c.text(sql)) for c in chunks]
    findings, unchecked, checked = lint_statements(statements, dialect, table_info)
    counts = {s: sum(1 for f in findings if f.severity == s) for s in ("error", "warn", "info")}
    status = "block" if counts["error"] else ("warn" if counts["warn"] or unchecked else "ok")
    if counts["error"]:
        step = "Fix the errors before this migration runs; each finding has a fix."
    elif counts["warn"]:
        step = "Read the warnings: each one is a lock, a rewrite or a breaking change. Each finding has a fix."
    elif not checked:
        step = "No DDL or data change found. For SELECT statements use gulliver_lint."
    else:
        step = "No risky migration pattern found."
    if table_info is None and any(f.rule in SIZE_RULES for f in findings):
        step += " Pass a connection to rank the findings by table size."
    out: dict[str, Any] = {"status": status, "action": "migration_lint", "dialect": dialect,
                           "statements": len(statements), "checked": checked, "counts": counts,
                           "findings": [f.as_dict() for f in findings[:MAX_FINDINGS]], "next_step": step}
    if len(findings) > MAX_FINDINGS:
        out["truncated"] = len(findings)
    if len(statements) > MAX_STATEMENTS:
        out["statements_checked"] = MAX_STATEMENTS
    if unchecked:
        out["unchecked"] = unchecked[:MAX_FINDINGS]
    return out


def lint_for_agent(settings: Any, sql: str, dialect: str | None = None,
                   connection: str | None = None) -> dict[str, Any]:
    """The MCP tool and `gulliver lint --migrations "SQL"`: with a connection, findings carry the table sizes
    from its catalog (metadata only) and are ranked by them."""
    if connection is None:
        return lint_sql(sql, dialect or "postgres")
    from .core import _engine
    from .engines import EngineError, dialect_for
    from .lint_files import Metadata

    conn = settings.connection(connection)
    engine_dialect = dialect_for(conn.engine)
    if dialect and dialect != engine_dialect:
        result = lint_sql(sql, dialect)
        result["notes"] = [f"Connection {conn.name} is {conn.engine}, not {dialect}: table sizes were not read."]
        return result
    try:
        with _engine(settings, conn.name) as (_, engine):
            metadata = Metadata(engine)
            result = lint_sql(sql, engine_dialect, metadata.for_tables)
    except EngineError as exc:
        result = lint_sql(sql, engine_dialect)
        result["notes"] = [f"Could not open connection {conn.name} for table sizes: {exc}"]
        return result
    result["connection"] = conn.name
    if metadata.notes:
        result["notes"] = metadata.notes[:20]
    return result


def render_text(result: dict[str, Any]) -> str:
    if result.get("status") == "error":
        return f"error: {result.get('error')}\n\nnext: {result.get('next_step', '')}"
    lines = []
    if not result["findings"]:
        lines.append("No risky migration pattern found.")
    for f in result["findings"]:
        size = f" [{f['table_rows']:,} rows]" if f.get("table_rows") is not None else ""
        lines.append(f"{f['severity']:5} {f['rule']} {f['name']} (statement {f['statement']}){size}: {f['message']}"
                     f"\n      fix: {f['fix']}")
    for u in result.get("unchecked") or []:
        lines.append(f"note: statement {u['statement']}: {u['reason']}")
    for note in result.get("notes") or []:
        lines.append(f"note: {note}")
    lines.append(f"\nnext: {result.get('next_step', '')}")
    return "\n".join(lines)
