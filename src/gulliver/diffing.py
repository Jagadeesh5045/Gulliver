"""Data-diff: do two queries (or tables) return the same rows?

Works inside the engines, so it scales: each side is reduced to N buckets of (row count, sum of row hashes),
keyed by a hash of the primary key. Only buckets that differ are opened up to list the keys that differ.
The hash is MD5 on every engine, so a DuckDB side can be compared with a BigQuery or Snowflake side
(values are compared as text: cast or round in your queries when engines format numbers differently).
"""

from __future__ import annotations

from typing import Any

import sqlglot
from sqlglot import exp

from .engines.base import Engine

DEFAULT_BUCKETS = 256


def row_text(engine: Engine, columns: list[str]) -> str:
    parts = [engine.text_part(engine.quote(c)) for c in columns]
    return " || '|' || ".join(parts) if parts else "''"


def bucket_sql(engine: Engine, query: str, key: list[str], columns: list[str], buckets: int,
               within: tuple[int, list[int]] | None = None) -> str:
    """Count and hash-sum per bucket. `within=(parent_modulus, parent_buckets)` limits the scan to rows of
    those coarser buckets, so a second, finer pass (buckets = parent_modulus * k) can zoom in."""
    key_hash = engine.md5_int(row_text(engine, key))
    where = ""
    if within:
        parent, values = within
        where = f" WHERE MOD({key_hash}, {int(parent)}) IN ({', '.join(str(int(v)) for v in values) or '-1'})"
    return (
        f"SELECT gv_bucket, COUNT(*) AS gv_n, SUM(gv_h) AS gv_hsum FROM ("
        f"SELECT MOD({key_hash}, {int(buckets)}) AS gv_bucket, "
        f"{engine.md5_int(row_text(engine, columns))} AS gv_h FROM ({query}) AS gv_q{where}"
        f") AS gv_b GROUP BY gv_bucket"
    )


def keys_sql(engine: Engine, query: str, key: list[str], columns: list[str], buckets: int,
             wanted: list[int], limit: int) -> str:
    key_text = row_text(engine, key)
    in_list = ", ".join(str(int(b)) for b in wanted) or "-1"
    col_hashes = [
        f"{engine.md5_int(engine.text(engine.quote(c)))} AS gv_c{i}"
        for i, c in enumerate(columns)
    ]
    extra = (", " + ", ".join(col_hashes)) if col_hashes else ""
    return (
        f"SELECT {key_text} AS gv_key, {engine.md5_int(row_text(engine, columns))} AS gv_h{extra} "
        f"FROM ({query}) AS gv_q WHERE MOD({engine.md5_int(key_text)}, {int(buckets)}) IN ({in_list}) "
        f"LIMIT {int(limit)}"
    )


def plan_drill(summary_left: list[dict[str, Any]], summary_right: list[dict[str, Any]], differing: list[int],
               row_budget: int, buckets: int) -> tuple[list[int], int, bool]:
    """Pick differing buckets whose rows fit the row budget. Returns (buckets, modulus, complete)."""
    sizes: dict[int, int] = {}
    for rows in (summary_left, summary_right):
        for r in rows:
            b = int(r["gv_bucket"])
            sizes[b] = max(sizes.get(b, 0), int(r["gv_n"]))
    chosen: list[int] = []
    used = 0
    for b in differing:
        size = sizes.get(b, 0)
        if chosen and used + size > row_budget:
            break
        if size > row_budget:
            break
        chosen.append(b)
        used += size
    return chosen, buckets, len(chosen) == len(differing)


def compare_buckets(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> dict[str, Any]:
    lmap = {int(r["gv_bucket"]): (int(r["gv_n"]), int(r["gv_hsum"])) for r in left}
    rmap = {int(r["gv_bucket"]): (int(r["gv_n"]), int(r["gv_hsum"])) for r in right}
    differing = sorted(b for b in set(lmap) | set(rmap) if lmap.get(b) != rmap.get(b))
    return {
        "left_rows": sum(n for n, _ in lmap.values()),
        "right_rows": sum(n for n, _ in rmap.values()),
        "buckets_compared": len(set(lmap) | set(rmap)),
        "buckets_different": differing,
    }


# -- value samples: what a changed key holds on each side -----------------------------------------------------
MAX_VALUE_KEYS = 20        # changed keys whose values are fetched
MAX_VALUE_COLUMNS = 20     # differing columns shown per diff


def value_keys(details: dict[str, Any], limit: int) -> tuple[list[str], list[str]]:
    """(keys, columns) to fetch values for: the first changed sample keys with a known list of differing
    columns (keys with more than one row on a side have none), and the columns that differ in any of them."""
    changed = details.get("changed") or {}
    per_key = changed.get("sample_columns") or {}
    keys = [k for k in changed.get("sample") or [] if per_key.get(k)][:max(0, min(limit, MAX_VALUE_KEYS))]
    columns: list[str] = []
    for k in keys:
        for col in per_key[k]:
            if col not in columns:
                columns.append(col)
    return keys, columns[:MAX_VALUE_COLUMNS]


def values_sql(engine: Engine, query: str, key: list[str], columns: list[str], keys: list[str]) -> str:
    """Rows of `query` for exactly these key texts (as keys_sql spells them): gv_key plus the given columns."""
    key_text = row_text(engine, key)
    wanted = ", ".join("'" + k.replace("'", "''") + "'" for k in keys) or "''"
    cols = ", ".join(engine.quote(c) for c in columns)
    return (f"SELECT {key_text} AS gv_key{', ' + cols if cols else ''} FROM ({query}) AS gv_q "
            f"WHERE {key_text} IN ({wanted}) LIMIT {len(keys) * 2 + 1}")


def keep_values(details: dict[str, Any], left: list[dict[str, Any]], right: list[dict[str, Any]],
                keys: list[str]) -> list[dict[str, Any]]:
    """Put left vs right values of the differing columns under details["changed"]["values"].

    `left` / `right` are the (already guarded) rows of values_sql, each with gv_key. A key that does not have
    exactly one row on both sides, or a column a side did not return (denied by its policy), is left out."""
    per_key = (details.get("changed") or {}).get("sample_columns") or {}

    def by_key(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            out.setdefault(str(row.get("gv_key")), []).append(row)
        return out

    lmap, rmap = by_key(left), by_key(right)
    samples: list[dict[str, Any]] = []
    for k in keys:
        if len(lmap.get(k, [])) != 1 or len(rmap.get(k, [])) != 1:
            continue
        l_row, r_row = lmap[k][0], rmap[k][0]
        cols = {c: {"left": _cell(l_row, c), "right": _cell(r_row, c)} for c in per_key.get(k) or []
                if _has(l_row, c) and _has(r_row, c)}
        if cols:
            samples.append({"key": k, "columns": cols})
    if "changed" in details:
        details["changed"]["values"] = samples
    return samples


def _has(row: dict[str, Any], column: str) -> bool:
    return any(str(name).lower() == column.lower() for name in row)


def _cell(row: dict[str, Any], column: str) -> Any:
    return next((v for name, v in row.items() if str(name).lower() == column.lower()), None)


def compare_keys(left: list[dict[str, Any]], right: list[dict[str, Any]], max_keys: int,
                 columns: list[str] | None = None, fetch_values: Any = None, value_keys_max: int = 0) -> dict[str, Any]:
    """`fetch_values(keys, columns) -> (left rows, right rows)` (optional, with value_keys_max > 0): called for a
    capped number of changed keys; their left vs right values are kept under changed["values"]. The callback
    owns the gate and the result guard (features.diff passes one that uses both)."""
    lk: dict[str, list[int]] = {}
    rk: dict[str, list[int]] = {}
    lk_rows: dict[str, list[dict[str, Any]]] = {}
    rk_rows: dict[str, list[dict[str, Any]]] = {}
    for row in left:
        k = str(row["gv_key"])
        lk.setdefault(k, []).append(int(row["gv_h"]))
        lk_rows.setdefault(k, []).append(row)
    for row in right:
        k = str(row["gv_key"])
        rk.setdefault(k, []).append(int(row["gv_h"]))
        rk_rows.setdefault(k, []).append(row)
    only_left = sorted(set(lk) - set(rk))
    only_right = sorted(set(rk) - set(lk))
    changed = sorted(k for k in set(lk) & set(rk) if sorted(lk[k]) != sorted(rk[k]))
    duplicates = sorted(k for k in set(lk) | set(rk) if len(lk.get(k, [])) > 1 or len(rk.get(k, [])) > 1)

    changed_sample = changed[:max_keys]
    col_counts: dict[str, int] = {}
    sample_columns: dict[str, list[str]] = {}
    has_dup_in_changed = False
    cols = columns or []

    for k in changed:
        is_dup = len(lk[k]) > 1 or len(rk[k]) > 1
        if is_dup:
            has_dup_in_changed = True
            if k in changed_sample:
                sample_columns[k] = []
            continue
        l_row = lk_rows[k][0]
        r_row = rk_rows[k][0]
        diff_for_key: list[str] = []
        for i, col in enumerate(cols):
            cf = f"gv_c{i}"
            if cf in l_row and cf in r_row and int(l_row[cf]) != int(r_row[cf]):
                col_counts[col] = col_counts.get(col, 0) + 1
                diff_for_key.append(col)
        if k in changed_sample:
            sample_columns[k] = diff_for_key

    sorted_cols = dict(sorted(
        ((col, cnt) for col, cnt in col_counts.items() if cnt > 0),
        key=lambda item: (-item[1], item[0])
    ))

    changed_dict: dict[str, Any] = {
        "count": len(changed),
        "sample": changed_sample,
        "columns": sorted_cols,
        "sample_columns": sample_columns,
    }
    if has_dup_in_changed:
        changed_dict["note"] = (
            "Keys with more than one row on a side were omitted from column counts "
            "(see duplicate_keys)."
        )

    details = {
        "only_in_left": {"count": len(only_left), "sample": only_left[:max_keys]},
        "only_in_right": {"count": len(only_right), "sample": only_right[:max_keys]},
        "changed": changed_dict,
        "duplicate_keys": {"count": len(duplicates), "sample": duplicates[:max_keys]},
    }
    if fetch_values is not None and value_keys_max > 0:
        keys, value_columns = value_keys(details, value_keys_max)
        if keys and value_columns:
            fetched = fetch_values(keys, value_columns)
            if fetched is not None:
                keep_values(details, fetched[0], fetched[1], keys)
    return details


def translate(sql: str, source: str, target: str) -> dict[str, Any]:
    """Transpile SQL between dialects with sqlglot; unsupported constructs come back as warnings."""
    import logging

    warnings: list[str] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            warnings.append(record.getMessage())

    handler = _Collect(level=logging.WARNING)
    logger = logging.getLogger("sqlglot")
    logger.addHandler(handler)
    try:
        out = sqlglot.transpile(sql, read=source, write=target, pretty=True,
                                unsupported_level=sqlglot.ErrorLevel.WARN)
    finally:
        logger.removeHandler(handler)
    statements = [s for s in out if s.strip()]
    unknown = sorted({str(n.name).upper() for n in _dialect_specific(sql, source)})
    if unknown:
        warnings.append("Functions not known to the translator, copied as-is (check them by hand): "
                        + ", ".join(unknown))
    return {"sql": ";\n\n".join(statements), "statements": len(statements), "warnings": sorted(set(warnings)),
            "unknown_functions": unknown}


def _dialect_specific(sql: str, dialect: str) -> list[exp.Expression]:
    try:
        trees = sqlglot.parse(sql, read=dialect)
    except sqlglot.errors.SqlglotError:
        return []
    return [n for t in trees if t is not None for n in t.find_all(exp.Anonymous)]
