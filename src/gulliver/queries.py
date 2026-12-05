"""Named queries a human defined in gulliver.toml, for agents to run by name with typed parameters.

    [queries.orders_per_day]
    description = "Orders per day for one country"
    sql = "SELECT CAST(ts AS DATE) AS day, COUNT(*) AS orders FROM orders WHERE country = :country AND ts >= :since GROUP BY 1"
    [queries.orders_per_day.params.country]
    type = "string"
    choices = ["NL", "DE", "FR"]
    [queries.orders_per_day.params.since]
    type = "date"
    default = "2026-01-01"

Parameters are never pasted into the SQL text. The SQL is parsed, each `:name` placeholder node is replaced by a
typed literal node (string, number, boolean, date, timestamp), and the statement is generated again by sqlglot,
which escapes strings for the dialect. The bound SQL is then parsed once more and must have the same shape as the
template; otherwise it is refused. The result still goes through the whole gate of gulliver_run: read-only gate,
lint, estimate, budget, rehearsal and approval rules, runaway guard, result guard, receipt.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from .config import ConfigError, Settings

TYPES = ("string", "integer", "number", "boolean", "date", "timestamp")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}")
_PARAM = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
KNOWN_QUERY_KEYS = frozenset({"sql", "description", "connection", "params", "max_rows"})
KNOWN_PARAM_KEYS = frozenset({"type", "default", "example", "description", "choices", "min", "max", "max_length"})
MAX_STRING = 500
MAX_SQL_SHOWN = 2000
LIST_PAGE = 20


class ParamError(ValueError):
    """A parameter the caller gave is missing, unknown or of the wrong type."""


@dataclass(frozen=True)
class Param:
    name: str
    type: str = "string"
    default: Any = None
    has_default: bool = False
    example: Any = None
    description: str = ""
    choices: tuple[Any, ...] = ()
    min: float | None = None
    max: float | None = None
    max_length: int = MAX_STRING

    def public(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "type": self.type, "required": not self.has_default}
        if self.has_default:
            out["default"] = self.default
        if self.example is not None:
            out["example"] = self.example
        if self.description:
            out["description"] = self.description
        if self.choices:
            out["choices"] = list(self.choices)
        if self.min is not None:
            out["min"] = self.min
        if self.max is not None:
            out["max"] = self.max
        return out


@dataclass(frozen=True)
class QueryConfig:
    name: str
    sql: str
    description: str = ""
    connection: str | None = None
    max_rows: int | None = None
    params: dict[str, Param] = field(default_factory=dict)


def coerce(param: Param, value: Any) -> Any:
    """The value as the parameter's type, or ParamError. Strings from the CLI ('5', 'true') are accepted."""
    where = f"parameter {param.name}"
    kind = param.type
    out: Any
    if value is None:
        raise ParamError(f"{where} must not be null")
    if kind == "string":
        if not isinstance(value, str):
            raise ParamError(f"{where} must be a string")
        if len(value) > param.max_length:
            raise ParamError(f"{where} is longer than {param.max_length} characters")
        if "\x00" in value:
            raise ParamError(f"{where} must not contain a NUL character")
        out = value
    elif kind == "integer":
        if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
            raise ParamError(f"{where} must be a whole number")
        try:
            out = int(value) if not isinstance(value, str) else int(value.strip())
        except (TypeError, ValueError):
            raise ParamError(f"{where} must be a whole number") from None
    elif kind == "number":
        if isinstance(value, bool):
            raise ParamError(f"{where} must be a number")
        try:
            out = float(value) if not isinstance(value, int) else value
        except (TypeError, ValueError):
            raise ParamError(f"{where} must be a number") from None
        if isinstance(out, float) and not math.isfinite(out):
            raise ParamError(f"{where} must be a finite number")
    elif kind == "boolean":
        if isinstance(value, bool):
            out = value
        elif isinstance(value, str) and value.strip().lower() in ("true", "false"):
            out = value.strip().lower() == "true"
        else:
            raise ParamError(f"{where} must be true or false")
    elif kind == "date":
        try:
            out = value if isinstance(value, date) and not isinstance(value, datetime) else \
                date.fromisoformat(str(value).strip())
        except ValueError:
            raise ParamError(f"{where} must be a date like 2026-01-31") from None
    elif kind == "timestamp":
        try:
            out = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError:
            raise ParamError(f"{where} must be a timestamp like 2026-01-31T12:00:00") from None
    else:  # pragma: no cover - parse_query_config refuses other types
        raise ParamError(f"{where} has an unknown type {kind}")
    if param.choices and out not in param.choices:
        raise ParamError(f"{where} must be one of {', '.join(str(c) for c in param.choices)}")
    if kind in ("integer", "number"):
        if param.min is not None and out < param.min:
            raise ParamError(f"{where} must be at least {param.min:g}")
        if param.max is not None and out > param.max:
            raise ParamError(f"{where} must be at most {param.max:g}")
    return out


def parse_query_config(name: str, data: dict[str, Any]) -> QueryConfig:
    where = f"[queries.{name}]"
    if not _NAME.fullmatch(name):
        raise ConfigError(f"{where}: a query name is letters, digits, _ or - (at most 64, not starting with a digit)")
    unknown = set(data) - KNOWN_QUERY_KEYS
    if unknown:
        raise ConfigError(f"Unknown keys in {where}: {', '.join(sorted(unknown))}")
    sql = data.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        raise ConfigError(f"{where} needs sql = \"SELECT ...\"")
    max_rows = data.get("max_rows")
    if max_rows is not None and (isinstance(max_rows, bool) or not isinstance(max_rows, int) or max_rows < 0):
        raise ConfigError(f"{where} max_rows must be a whole number, 0 or more")
    raw_params = data.get("params") or {}
    if not isinstance(raw_params, dict):
        raise ConfigError(f"{where} params must be a table")
    params: dict[str, Param] = {}
    for pname, spec in raw_params.items():
        pwhere = f"[queries.{name}.params.{pname}]"
        if not _PARAM.fullmatch(str(pname)):
            raise ConfigError(f"{pwhere}: a parameter name is letters, digits and _")
        if isinstance(spec, str):
            spec = {"type": spec}
        if not isinstance(spec, dict):
            raise ConfigError(f"{pwhere} must be a table or a type name")
        bad = set(spec) - KNOWN_PARAM_KEYS
        if bad:
            raise ConfigError(f"Unknown keys in {pwhere}: {', '.join(sorted(bad))}")
        kind = str(spec.get("type", "string")).lower()
        if kind not in TYPES:
            raise ConfigError(f"{pwhere} type must be one of {', '.join(TYPES)}, not {kind!r}")
        limits: dict[str, float | None] = {}
        for bound in ("min", "max"):
            raw = spec.get(bound)
            if raw is not None and (isinstance(raw, bool) or not isinstance(raw, (int, float))):
                raise ConfigError(f"{pwhere} {bound} must be a number")
            limits[bound] = raw
        max_length = spec.get("max_length", MAX_STRING)
        if isinstance(max_length, bool) or not isinstance(max_length, int) or not 1 <= max_length <= 10_000:
            raise ConfigError(f"{pwhere} max_length must be between 1 and 10000")
        base = Param(name=str(pname), type=kind, description=str(spec.get("description", "")),
                     min=limits["min"], max=limits["max"], max_length=max_length)
        try:
            choices = tuple(coerce(base, c) for c in (spec.get("choices") or []))
            with_choices = Param(**{**base.__dict__, "choices": choices})
            default = coerce(with_choices, spec["default"]) if "default" in spec else None
            example = coerce(with_choices, spec["example"]) if "example" in spec else None
        except ParamError as exc:
            raise ConfigError(f"{pwhere}: {exc}") from exc
        params[str(pname)] = Param(**{**with_choices.__dict__, "default": default, "has_default": "default" in spec,
                                      "example": example})
    conn = data.get("connection")
    return QueryConfig(name=name, sql=sql.strip().rstrip(";").strip(), description=str(data.get("description", "")),
                       connection=str(conn) if conn else None, max_rows=max_rows, params=params)


def _literal(value: Any) -> exp.Expression:
    if isinstance(value, bool):
        return exp.Boolean(this=value)
    if isinstance(value, datetime):
        return exp.Cast(this=exp.Literal.string(value.isoformat(sep=" ")), to=exp.DataType.build("timestamp"))
    if isinstance(value, date):
        return exp.Cast(this=exp.Literal.string(value.isoformat()), to=exp.DataType.build("date"))
    if isinstance(value, (int, float)):
        number = exp.Literal.number(repr(abs(value)) if isinstance(value, float) else str(abs(value)))
        return exp.Paren(this=exp.Neg(this=number)) if value < 0 else number
    return exp.Literal.string(str(value))


def placeholders(tree: exp.Expression) -> list[exp.Placeholder]:
    return list(tree.find_all(exp.Placeholder))


def _shape(tree: exp.Expression) -> tuple[list[str], list[str]]:
    return ([type(n).__name__ for n in tree.walk()],
            [str(n.this) for n in tree.find_all(exp.Literal) if n.is_string])


def bind(query: QueryConfig, given: dict[str, Any] | None, dialect: str,
         use_examples: bool = False) -> tuple[str, dict[str, Any]]:
    """(bound SQL, the values used). Raises ParamError for bad parameters and ValueError when the template
    cannot be bound safely. use_examples: fill parameters that have no default with their `example`."""
    given = dict(given or {})
    unknown = sorted(set(given) - set(query.params))
    if unknown:
        raise ParamError(f"Unknown parameter(s): {', '.join(unknown)}. This query takes: "
                         f"{', '.join(query.params) or 'no parameters'}.")
    values: dict[str, Any] = {}
    for name, param in query.params.items():
        if name in given:
            values[name] = coerce(param, given[name])
        elif param.has_default:
            values[name] = param.default
        elif use_examples and param.example is not None:
            values[name] = param.example
        else:
            raise ParamError(f"Missing parameter {name} ({param.type}).")
    try:
        tree = sqlglot.parse_one(query.sql, read=dialect)
    except SqlglotError as exc:
        raise ValueError(f"The SQL of query {query.name} does not parse as {dialect}: "
                         f"{str(exc).splitlines()[0]}") from exc
    found = placeholders(tree)
    names = [str(p.this) if isinstance(p.this, str) else "" for p in found]
    if any(not n for n in names):
        raise ValueError(f"Query {query.name} uses an unnamed placeholder; write :name and declare it under params.")
    undeclared = sorted(set(names) - set(query.params))
    if undeclared:
        raise ValueError(f"Query {query.name} uses :{', :'.join(undeclared)} but does not declare "
                         f"{'it' if len(undeclared) == 1 else 'them'} under params.")
    unused = sorted(set(query.params) - set(names))
    if unused:
        raise ValueError(f"Query {query.name} declares {', '.join(unused)} but the SQL has no :{unused[0]} "
                         "placeholder.")
    for node, name in zip(found, names, strict=True):
        node.replace(_literal(values[name]))
    bound = tree.sql(dialect=dialect)
    try:
        again = sqlglot.parse_one(bound, read=dialect)
    except SqlglotError as exc:
        raise ValueError(f"Query {query.name} could not be bound safely with these values.") from exc
    if _shape(again) != _shape(tree):
        raise ValueError(f"Query {query.name} could not be bound safely with these values: the bound SQL does not "
                         "have the same shape as the template.")
    public = {k: (v.isoformat() if isinstance(v, (date, datetime)) else v) for k, v in values.items()}
    return bound, public


def _dialect(settings: Settings, query: QueryConfig, connection: str | None) -> tuple[str | None, str]:
    from .engines import dialect_for

    name = query.connection or connection
    conn = settings.connection(name)
    return conn.name, dialect_for(conn.engine)


def list_queries(settings: Settings, connection: str | None = None, limit: int = LIST_PAGE, offset: int = 0,
                 estimate: bool = True) -> dict[str, Any]:
    """The defined queries, each with its parameters and an estimate computed now with the default (or example)
    parameter values: no data is read for it."""
    from . import core

    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
        return core._error("limit must be between 1 and 50.", "Use limit 1-50 and offset for the next page.")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return core._error("offset must be 0 or more.", "Use the next_offset of the previous page.")
    queries: dict[str, QueryConfig] = getattr(settings, "queries", {}) or {}
    names = sorted(queries)
    out: list[dict[str, Any]] = []
    for name in names[offset:offset + limit]:
        q = queries[name]
        entry: dict[str, Any] = {"name": name, "description": q.description,
                                 "params": [p.public() for p in q.params.values()],
                                 "sql": q.sql[:MAX_SQL_SHOWN]}
        if len(q.sql) > MAX_SQL_SHOWN:
            entry["sql_truncated"] = True
        try:
            conn_name, dialect = _dialect(settings, q, connection)
            entry["connection"] = conn_name
            bound, used = bind(q, None, dialect, use_examples=True)
        except ParamError as exc:
            entry["estimate"] = {"status": "unknown", "reason": f"{exc} Give the parameter a default or an example "
                                                                "in gulliver.toml to get an estimate here."}
        except (ValueError, ConfigError) as exc:
            entry["error"] = str(exc)
        else:
            if estimate:
                try:
                    pre = core._preflight_core(settings, bound, conn_name)
                except Exception as exc:   # one broken query must not hide the others
                    pre = {"status": "error", "error": str(exc).splitlines()[0] if str(exc) else type(exc).__name__}
                entry["estimate"] = {k: pre[k] for k in ("status", "estimate", "error") if pre.get(k) is not None}
                gate = pre.get("gate") or {}
                for flag in ("needs_rehearsal", "needs_approval"):
                    if gate.get(flag):
                        entry["estimate"][flag] = True
                if gate.get("blocks"):
                    entry["estimate"]["blocks"] = gate["blocks"]
                entry["estimate"]["with_params"] = used
        out.append(entry)
    shown_to = offset + len(out)
    result: dict[str, Any] = {"status": "ok", "queries": out, "total": len(names), "offset": offset,
                              "next_offset": shown_to if shown_to < len(names) else None}
    if not names:
        result["next_step"] = ("No named queries are defined. A human adds them under [queries.<name>] in "
                               "gulliver.toml (sql, description, params); until then write SQL and use "
                               "gulliver_preflight and gulliver_run.")
    else:
        result["next_step"] = ("Run one with gulliver_query name='<name>' and params={...}. It goes through the same "
                               "gate as gulliver_run; the estimate here used the default or example parameters.")
        if result["next_offset"] is not None:
            result["next_step"] += f" More queries: offset={result['next_offset']}."
    return result


def run_query(settings: Settings, name: str, params: dict[str, Any] | None = None, connection: str | None = None,
              max_rows: int | None = None) -> dict[str, Any]:
    """Bind and run one named query through core.run (every gate applies; writes are never allowed here)."""
    from . import core
    from .store import Store

    queries: dict[str, QueryConfig] = getattr(settings, "queries", {}) or {}
    if name not in queries:
        known = ", ".join(sorted(queries)[:30]) or "(none)"
        return core._error(f"Unknown query '{name}'. Defined queries: {known}.",
                           "Call gulliver_query without a name to list them with their parameters.")
    q = queries[name]
    if params is not None and not isinstance(params, dict):
        return core._error("params must be an object of parameter names and values.",
                           "For example params={\"country\": \"NL\"}.")
    if q.connection and connection and connection != q.connection:
        return core._error(f"Query '{name}' is defined for connection '{q.connection}', not '{connection}'.",
                           "Leave connection out for this query.")
    try:
        conn_name, dialect = _dialect(settings, q, connection)
        bound, used = bind(q, params, dialect)
    except ParamError as exc:
        return core._error(str(exc), "Parameters: " + (", ".join(
            f"{p.name} ({p.type}{'' if p.has_default else ', required'})" for p in q.params.values()) or "none")
            + ".", query={"name": name})
    except ConfigError as exc:
        return core._error(str(exc))
    except ValueError as exc:
        return core._error(str(exc), "Ask the human to fix this query in gulliver.toml.", query={"name": name})
    rows = max_rows if max_rows is not None else q.max_rows
    result = core.run(settings, bound, connection=conn_name, max_rows=rows, allow_write=False)
    result["query"] = {"name": name, "params": used}
    if result.get("receipt_id"):
        Store(settings.state_dir).save_receipt(result)   # the receipt names the query and its parameters
    return result


def render_text(result: dict[str, Any]) -> str:
    if "queries" not in result:
        return f"{result.get('status')}: {result.get('error') or result.get('next_step', '')}"
    lines: list[str] = []
    for q in result["queries"]:
        params = ", ".join(f"{p['name']}:{p['type']}" + ("" if p["required"] else f"={p.get('default')}")
                           for p in q["params"])
        est = q.get("estimate") or {}
        size = (est.get("estimate") or {}).get("bytes")
        lines.append(f"{q['name']}({params})  {q.get('description', '')}")
        lines.append(f"    estimate: {est.get('status', 'unknown')}"
                     + (f", about {size:,} bytes" if size is not None else "")
                     + (f"  {q['error']}" if q.get("error") else ""))
    if not lines:
        lines.append("No named queries defined.")
    lines.append(f"\nnext: {result.get('next_step', '')}")
    return "\n".join(lines)
