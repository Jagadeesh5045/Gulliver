"""Table names as people and agents type them: `events`, `main.events`, `"my table"`, `my table`.

One parser for every engine, so a name that needs quoting works and a name with garbage after it
(`events x`, `events;drop`) is refused instead of silently resolving to its first word."""

from __future__ import annotations

import re
from dataclasses import dataclass

import sqlglot
from sqlglot import exp

# args of a parsed table that mean "more than a name" (sqlsafety.table_ref strips the same ones)
_NOT_A_NAME = ("alias", "joins", "laterals", "pivots", "sample", "hints")
# a whole name that only needs quotes around it: words, spaces, dashes and dollar signs (no dots, no quotes)
_PLAIN_NAME = re.compile(r"\w[\w $-]{0,254}")
MAX_REF_CHARS = 1_000
# how each engine stores a name written without quotes (DuckDB and BigQuery keep it as written)
FOLD = {"postgres": "lower", "snowflake": "upper"}


@dataclass(frozen=True)
class TableRef:
    """A parsed table reference. `node.this` is an Identifier, or a table function (DuckDB read_parquet(...))."""

    node: exp.Table
    dialect: str

    @property
    def is_function(self) -> bool:
        return not isinstance(self.node.this, exp.Identifier)

    def _part(self, key: str, fold: str | None) -> str | None:
        ident = self.node.args.get(key)
        if not isinstance(ident, exp.Identifier):
            return None
        text = str(ident.this)
        if fold is None or ident.args.get("quoted"):
            return text
        return text.lower() if fold == "lower" else text.upper()

    def parts(self, fold: str | None = None) -> tuple[str | None, str | None, str]:
        """(catalog, schema, name). `fold` is how the engine stores unquoted names: 'lower' (Postgres),
        'upper' (Snowflake) or None (as written). Quoted parts are never folded."""
        return self._part("catalog", fold), self._part("db", fold), self._part("this", fold) or ""

    def sql(self) -> str:
        """The reference as SQL for the dialect. Every part is quoted (so reserved words and spaces work), after
        folding unquoted parts the way the engine would, so the quoted name is the same table."""
        if self.is_function:
            return self.node.sql(dialect=self.dialect, comments=False)
        fold = FOLD.get(self.dialect)
        names = [p for p in self.parts(fold) if p]
        return ".".join(exp.to_identifier(p, quoted=True).sql(dialect=self.dialect) for p in names)


def _strict(text: str, dialect: str) -> exp.Table | None:
    try:
        trees = sqlglot.parse(f"SELECT * FROM {text}", read=dialect)
    except (sqlglot.errors.SqlglotError, RecursionError):
        return None
    if len(trees) != 1 or not isinstance(trees[0], exp.Select):
        return None
    select = trees[0]
    from_ = select.args.get("from_") or select.args.get("from")
    used = {k for k, v in select.args.items() if v}
    if from_ is None or used - {"expressions", "from_", "from", "kind"}:
        return None
    if len(select.expressions) != 1 or not isinstance(select.expressions[0], exp.Star):
        return None
    table = from_.this
    if not isinstance(table, exp.Table) or any(table.args.get(k) for k in _NOT_A_NAME):
        return None
    return table


def parse_table_ref(ref: str, dialect: str = "duckdb") -> TableRef | None:
    """The table a reference names, or None when the text is not exactly one table reference.

    A plain name that is not valid SQL as written (`my table`, `2024-orders`) is read as one identifier, the way
    it would be when quoted. That never matches a shorter table: `events x` is the table called "events x"."""
    text = (ref or "").strip()
    if not text or len(text) > MAX_REF_CHARS:
        return None
    table = _strict(text, dialect)
    if table is None and _PLAIN_NAME.fullmatch(text):
        table = exp.Table(this=exp.to_identifier(text, quoted=True))
    return TableRef(table, dialect) if table is not None else None


def is_query(text: str, dialect: str = "duckdb") -> bool:
    """True when the text parses as a query (SELECT, WITH, a set operation, a parenthesised query)."""
    try:
        trees = sqlglot.parse(text, read=dialect)
    except (sqlglot.errors.SqlglotError, RecursionError):
        return False
    return len(trees) == 1 and isinstance(trees[0], (exp.Query, exp.Subquery))


def table_sql(text: str, dialect: str = "duckdb") -> str | None:
    """SQL for a table name given where a query is also accepted (check, diff), or None when the text is a
    query or cannot be read as one table name."""
    stripped = (text or "").strip()
    if not stripped or is_query(stripped, dialect):
        return None
    ref = parse_table_ref(stripped, dialect)
    return ref.sql() if ref is not None else None
