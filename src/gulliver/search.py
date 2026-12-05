"""Object search for gulliver_inspect, with progressive disclosure.

A big warehouse has thousands of tables; listing all of them with their columns floods the agent's context.
So the search answers in three sizes, and the agent asks for the next one only for what it needs:

  detail="names"     table names (and which columns matched)
  detail="summary"   plus rows, bytes, partitioning and clustering
  detail="columns"   plus the columns with their types and sensitivity tags

Matches are ranked: a table whose name matches comes before one where only a column matches, and inside each
group the biggest tables come first (partitioned ones before unpartitioned ones of the same size), because
those are the ones a query must be careful with. Results are paged. Catalog metadata only: no data is read.
"""

from __future__ import annotations

from typing import Any

from . import guard
from .config import ConfigError, Settings
from .core import _engine, _error
from .engines import EngineError

DETAILS = ("names", "summary", "columns")
SCAN_TABLES = {"bigquery": 200}     # tables read from the catalog per search (default below)
SCAN_TABLES_DEFAULT = 1000
COLUMN_LOOKUPS = 100                # tables whose columns are fetched one by one when the listing has none
PAGE_MAX = {"names": 200, "summary": 200, "columns": 50}
COLUMNS_PER_TABLE = 100
MAX_PATTERN = 200


def glob_match(pattern: str, text: str) -> bool:
    """`*` any run of characters, `?` one character; everything else literal. No regular expression."""
    p = t = 0
    star = -1
    mark = 0
    while t < len(text):
        if p < len(pattern) and (pattern[p] == "?" or pattern[p] == text[t]):
            p += 1
            t += 1
        elif p < len(pattern) and pattern[p] == "*":
            star, mark = p, t
            p += 1
        elif star >= 0:
            p = star + 1
            mark += 1
            t = mark
        else:
            return False
    while p < len(pattern) and pattern[p] == "*":
        p += 1
    return p == len(pattern)


def match_rank(pattern: str, name: str) -> int | None:
    """0 exact, 1 prefix, 2 contains / wildcard match, None no match. Case-insensitive; a qualified name also
    matches on its last part."""
    if not pattern:
        return 2
    pat, full = pattern.lower(), name.lower()
    short = full.split(".")[-1]
    if "*" in pat or "?" in pat:
        return 2 if glob_match(pat, full) or glob_match(pat, short) else None
    if pat in (full, short):
        return 0
    if full.startswith(pat) or short.startswith(pat):
        return 1
    return 2 if pat in full else None


def search(settings: Settings, connection: str | None = None, search: str | None = None, detail: str = "summary",
           limit: int = 25, offset: int = 0) -> dict[str, Any]:
    if detail not in DETAILS:
        return _error(f"detail must be one of {', '.join(DETAILS)}.",
                      "Start with detail='names', then ask for 'summary' or 'columns' for the tables you need.")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        return _error("--limit must be between 1 and 200.", "Use a limit from 1 to 200, for example --limit 25.")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return _error("--offset must be 0 or more.", "Use the next_offset of the previous page.")
    pattern = (search or "").strip()
    if len(pattern) > MAX_PATTERN:
        return _error(f"The search text is longer than {MAX_PATTERN} characters.", "Search for part of a name.")
    page = min(limit, PAGE_MAX[detail])
    notes: list[str] = []
    try:
        with _engine(settings, connection) as (conn, engine):
            cap = SCAN_TABLES.get(conn.engine, SCAN_TABLES_DEFAULT)
            tables = engine.list_tables(limit=cap)
            if len(tables) >= cap:
                notes.append(f"Only the {cap} biggest tables were searched; inspect a table by name if it is missing.")
            hits: list[tuple[tuple, Any, list[str]]] = []
            lookups = 0
            for info in tables:
                rank = match_rank(pattern, info.name)
                matched_cols: list[str] = []
                if pattern and rank != 0:
                    cols = info.columns
                    if cols is None and info.kind != "view" and lookups < COLUMN_LOOKUPS:
                        lookups += 1
                        detailed = engine.table_info(info.name)
                        if detailed is not None and detailed.columns:
                            info.columns = cols = detailed.columns
                    matched_cols = [str(c["name"]) for c in cols or []
                                    if match_rank(pattern, str(c["name"])) is not None]
                    if rank is None and not matched_cols:
                        continue
                group = rank if rank is not None else 3
                key = (group, -(info.bytes or 0), -(info.rows or 0), 0 if info.partitioned_by else 1, info.name.lower())
                hits.append((key, info, matched_cols))
            if pattern and lookups >= COLUMN_LOOKUPS:
                notes.append(f"Column names were searched in the first {COLUMN_LOOKUPS} tables without a name match "
                             "(biggest first); the rest were matched by table name only.")
            hits.sort(key=lambda h: h[0])
            total = len(hits)
            out: list[dict[str, Any]] = []
            for _, info, matched_cols in hits[offset:offset + page]:
                entry: dict[str, Any] = {"name": info.name}
                if matched_cols:
                    entry["matched_columns"] = matched_cols[:10]
                if detail in ("summary", "columns"):
                    full = info.as_dict(with_columns=False)
                    full.pop("notes", None)
                    entry.update(full)
                    if info.columns is not None:
                        entry["column_count"] = len(info.columns)
                if detail == "columns":
                    if info.columns is None:
                        detailed = engine.table_info(info.name)
                        info.columns = detailed.columns if detailed is not None else None
                    cols = [dict(c) for c in info.columns or []]
                    table_dict = {"name": info.name, "columns": cols}
                    guard.tag_columns(settings, conn, table_dict)
                    entry["columns"] = cols[:COLUMNS_PER_TABLE]
                    entry["column_count"] = len(cols)
                    if len(cols) > COLUMNS_PER_TABLE:
                        entry["columns_omitted"] = len(cols) - COLUMNS_PER_TABLE
                out.append(entry)
    except (EngineError, ConfigError) as exc:
        return _error(str(exc))
    shown_to = offset + len(out)
    result: dict[str, Any] = {
        "status": "ok", "connection": conn.name, "engine": conn.engine,
        "search": {"text": pattern or None, "detail": detail, "total": total, "offset": offset,
                   "returned": len(out), "next_offset": shown_to if shown_to < total else None,
                   "ranking": "name matches before column matches; inside each group biggest first, partitioned "
                              "before unpartitioned"},
        "tables": out,
    }
    if page < limit:
        result["search"]["page_size_capped_at"] = page
    if not out:
        result["next_step"] = ("Nothing matches. Try part of the name, or `*` as a wildcard (for example *order*)."
                               if pattern and offset == 0 else "No more results on this page.")
    elif detail == "names":
        result["next_step"] = ("Call gulliver_inspect again with detail='summary' (sizes, partitions) or "
                               "detail='columns' for the tables you need; narrow `search` first if the list is long.")
    elif detail == "summary":
        result["next_step"] = ("Filter big tables on partitioned_by. For columns call gulliver_inspect with "
                               "table='<name>' or detail='columns'.")
    else:
        result["next_step"] = "Write your SQL with only the columns you need, then call gulliver_preflight."
    if result["search"]["next_offset"] is not None:
        result["next_step"] += f" More results: offset={result['search']['next_offset']}."
    if notes:
        result["notes"] = notes
    return result
