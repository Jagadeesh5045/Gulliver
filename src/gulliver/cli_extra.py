"""CLI commands and flags added after 0.4.0: explain, profile, query, verify-answer, and the extra flags of inspect, lint,
lineage, impact, diff and top. Kept in one file so cli.py only has two hooks (arguments and dispatch)."""

from __future__ import annotations

import argparse
import json
from typing import Any

from .config import Settings


def add_arguments(sub: Any, add_sql_args: Any, dialects: list[str]) -> None:
    p = sub.add_parser("explain", help="The query plan as findings, plus index candidates (EXPLAIN, not run)")
    add_sql_args(p)
    p.add_argument("--analyze", action="store_true",
                   help="EXPLAIN ANALYZE: executes the query, only when `gulliver run` could run it now")
    p.add_argument("--no-indexes", action="store_true", help="Leave out the index candidates")

    p = sub.add_parser("profile", help="Column profile in one scan: nulls, distinct, min/max, top values, histogram")
    p.add_argument("target", help="Table name or one SELECT query")
    p.add_argument("--where", help="SQL filter, e.g. \"ts >= DATE '2026-01-01'\"")
    p.add_argument("--columns", help="Only these columns (comma-separated)")
    p.add_argument("--top-k", type=int, default=5, help="Most frequent values per column (0-20, default 5)")
    p.add_argument("--bins", type=int, default=10, help="Histogram buckets for numbers (0-50, default 10)")
    p.add_argument("--max-columns", type=int, default=30, help="Columns to profile (1-100, default 30)")

    p = sub.add_parser("query", help="List the named queries of gulliver.toml, or run one by name")
    p.add_argument("name", nargs="?", help="Query name; omit to list them")
    p.add_argument("-p", "--param", action="append", default=[], metavar="NAME=VALUE",
                   help="A parameter value (repeatable)")
    p.add_argument("--params-json", metavar="JSON", help="All parameters as one JSON object")
    p.add_argument("--max-rows", type=int, default=None)
    p.add_argument("--limit", type=int, default=20, help="Listing: queries per page (1-50)")
    p.add_argument("--offset", type=int, default=0, help="Listing: skip this many queries")

    p = sub.add_parser("verify-answer", help="Check a query's answer for silent traps on the real data: joins that "
                                             "repeat or drop rows, NOT IN with NULLs, grain and totals (exit 4 = "
                                             "do not trust it)")
    add_sql_args(p)
    p.add_argument("--grain", metavar="COLS", help="Output columns the answer must be unique on, e.g. region,month")
    p.add_argument("--total", metavar="COL", help="Output column to add up and compare with --expect or --against")
    p.add_argument("--expect", type=float, metavar="NUMBER", help="The total --total must add up to")
    p.add_argument("--against", metavar="SQL", help="An independent SELECT that returns the expected total")
    p.add_argument("--tolerance", type=float, default=0.0,
                   help="Relative difference allowed for the total (0-1; 0.01 = 1%%, default 0)")
    p.add_argument("--max-checks", type=int, default=8, help="Gated join and NULL queries to run (0-20, default 8)")

    # flags on commands that already exist
    p = sub.choices["inspect"]
    p.add_argument("--search", metavar="TEXT", help="Find tables by part of a table or column name (* and ? wildcards)")
    p.add_argument("--detail", choices=["names", "summary", "columns"], default=None,
                   help="With --search or --offset: how much to print per table (default summary)")
    p.add_argument("--offset", type=int, default=0, help="Skip this many results (next_offset of the last page)")
    compiled_help = "dbt's compiled folder (target/compiled): use a model's compiled SQL when it is there"
    for name in ("lint", "lineage", "impact"):
        sub.choices[name].add_argument("--compiled", metavar="DIR", default=None, help=compiled_help)
    p = sub.choices["diff"]
    p.add_argument("--values", type=int, default=0, metavar="N",
                   help="Also show left and right values for up to N changed keys (0-20; guarded, default 0)")
    p.add_argument("--profile", action="store_true", help="Also compare a column profile of both sides")
    sub.choices["top"].add_argument("--indexes", action="store_true",
                                    help="Also list index candidates, priced from the history")


def _params(args: argparse.Namespace) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if args.params_json:
        try:
            loaded = json.loads(args.params_json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"--params-json is not valid JSON: {exc.msg}") from None
        if not isinstance(loaded, dict):
            raise ValueError("--params-json must be a JSON object, for example '{\"country\": \"NL\"}'")
        out.update(loaded)
    for item in args.param:
        name, sep, value = item.partition("=")
        if not sep or not name.strip():
            raise ValueError(f"--param needs NAME=VALUE, not {item!r}")
        out[name.strip()] = value
    return out


def dispatch(args: argparse.Namespace, settings: Settings, conn: str | None, read_sql: Any, emit: Any,
             exit_codes: dict[str, int]) -> int | None:
    """The exit code when this module handles the command, else None."""

    def csv(text: str | None) -> list[str] | None:
        return [c.strip() for c in text.split(",") if c.strip()] if text else None

    def text_or_json(result: dict[str, Any], render: Any) -> int:
        if args.json:
            return emit(result, True)
        print(render(result))
        return exit_codes.get(str(result.get("status")), 1)

    if args.command == "explain":
        from . import plan

        result = plan.explain(settings, read_sql(args), connection=conn, analyze=args.analyze,
                              indexes=not args.no_indexes)
        return text_or_json(result, plan.render_text)
    if args.command == "profile":
        from . import profile

        result = profile.profile(settings, args.target, connection=conn, where=args.where, columns=csv(args.columns),
                                 top_k=args.top_k, bins=args.bins, max_columns=args.max_columns)
        return text_or_json(result, profile.render_text)
    if args.command == "verify-answer":
        from . import answer_check

        result = answer_check.verify_answer(settings, read_sql(args), connection=conn, grain=csv(args.grain),
                                            total_column=args.total, expect_total=args.expect, against=args.against,
                                            tolerance=args.tolerance, max_checks=args.max_checks)
        return text_or_json(result, answer_check.render_text)
    if args.command == "query":
        from . import queries

        if not args.name:
            return text_or_json(queries.list_queries(settings, connection=conn, limit=args.limit, offset=args.offset),
                                queries.render_text)
        return emit(queries.run_query(settings, args.name, params=_params(args), connection=conn,
                                      max_rows=args.max_rows), args.json)
    if (args.command == "inspect" and not args.table and not (args.sensitive or args.scan)
            and (args.search is not None or args.detail is not None or args.offset)):
        from .search import search

        return emit(search(settings, connection=conn, search=args.search, detail=args.detail or "summary",
                           limit=args.limit, offset=args.offset), args.json)
    return None
