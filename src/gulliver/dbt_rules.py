"""dbt project rules for `gulliver review`: tests and documentation of the models a change touches.

Read from the dbt manifest (`tests`, `unit_tests`, `description`, `columns`, constraints). Only the models the
pull request changes are checked, so an old project does not drown a small PR in findings:

  GP001  model-without-tests         no data test and no unit test is attached to the model
  GP002  key-without-tests           no column (or declared key) has both a unique and a not_null test
  GP003  undocumented-model          the model has no description
  GP004  undocumented-columns        columns of the model have no description

GP001 and GP002 are warnings (they become `project_rule` flags of the review); GP003 and GP004 are info.
"""

from __future__ import annotations

from typing import Any

RULES = {
    "GP001": "model-without-tests",
    "GP002": "key-without-tests",
    "GP003": "undocumented-model",
    "GP004": "undocumented-columns",
}
# id -> (default severity, what it means, how to fix)
RULE_DOCS: dict[str, tuple[str, str, str]] = {
    "GP001": ("warn", "A changed model has no data test and no unit test in the dbt manifest.",
              "Add tests in the model's .yml file (at least unique and not_null on its key)."),
    "GP002": ("warn", "A changed model has tests, but no column (or declared key) has both a unique and a "
                      "not_null test, a primary-key constraint or a unique-combination test.",
              "Add unique and not_null tests to the key column(s)."),
    "GP003": ("info", "A changed model has no description.", "Describe what one row of the model is."),
    "GP004": ("info", "Columns of a changed model have no description in the manifest.",
              "Describe the columns in the model's .yml file."),
}
MAX_COLUMNS_LISTED = 20
_UNIQUE_TESTS = {"unique", "primary_key"}
_COMBINATION_TESTS = {"unique_combination_of_columns"}


def rules() -> list[dict[str, Any]]:
    return [{"rule": rid, "name": name, "default_severity": RULE_DOCS[rid][0], "description": RULE_DOCS[rid][1],
             "fix": RULE_DOCS[rid][2], "autofix": "none"} for rid, name in RULES.items()]


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _names(value: Any) -> list[str]:
    """A dbt key setting: 'id', ['a', 'b'] or missing."""
    if isinstance(value, str) and value.strip():
        return [value.strip().lower()]
    if isinstance(value, list):
        return [str(v).strip().lower() for v in value if isinstance(v, str) and v.strip()]
    return []


class Project:
    """What the manifest says about each model: its tests per column, its docs and its declared key."""

    def __init__(self, manifest: dict[str, Any]):
        nodes = _dict(manifest.get("nodes"))
        self.models: dict[str, dict[str, Any]] = {}
        by_id: dict[str, str] = {}
        for unique_id, node in nodes.items():
            node = _dict(node)
            if node.get("resource_type") == "model" and isinstance(node.get("name"), str):
                name = node["name"].lower()
                by_id[str(unique_id)] = name
                self.models[name] = {"node": node, "tests": 0, "unit_tests": 0, "unique": set(),
                                     "not_null": set(), "combinations": []}
        for node in nodes.values():
            node = _dict(node)
            if node.get("resource_type") != "test":
                continue
            attached = node.get("attached_node")
            depends = _dict(node.get("depends_on")).get("nodes")
            targets = [attached] if isinstance(attached, str) else (depends if isinstance(depends, list) else [])
            meta = _dict(node.get("test_metadata"))
            kind = str(meta.get("name") or "").lower()
            kwargs = _dict(meta.get("kwargs"))
            column = node.get("column_name") or kwargs.get("column_name")
            column = column.strip().strip('"`').lower() if isinstance(column, str) and column.strip() else None
            for target in targets:
                info = self.models.get(by_id.get(str(target), ""))
                if info is None:
                    continue
                info["tests"] += 1
                if kind in _UNIQUE_TESTS and column:
                    info["unique"].add(column)
                if kind in ("not_null", "primary_key") and column:
                    info["not_null"].add(column)
                if kind in _COMBINATION_TESTS:
                    combo = _names(kwargs.get("combination_of_columns"))
                    if combo:
                        info["combinations"].append(combo)
        for unit in _dict(manifest.get("unit_tests")).values():
            unit = _dict(unit)
            depends = _dict(unit.get("depends_on")).get("nodes")
            names = {by_id.get(str(d), "") for d in (depends if isinstance(depends, list) else [])}
            if isinstance(unit.get("model"), str):
                names.add(unit["model"].lower())
            for name in names:
                if name in self.models:
                    self.models[name]["unit_tests"] += 1

    def _declared_key(self, node: dict[str, Any]) -> list[str]:
        for constraint in node.get("constraints") or []:
            if _dict(constraint).get("type") == "primary_key":
                return _names(_dict(constraint).get("columns"))
        keyed = [name.lower() for name, col in _dict(node.get("columns")).items()
                 if any(_dict(c).get("type") == "primary_key" for c in _dict(col).get("constraints") or [])]
        if keyed:
            return keyed
        return _names(_dict(node.get("config")).get("unique_key"))

    def _key_is_tested(self, info: dict[str, Any], key: list[str]) -> bool:
        node = info["node"]
        constrained = {name.lower() for name, col in _dict(node.get("columns")).items()
                       if any(_dict(c).get("type") == "primary_key" for c in _dict(col).get("constraints") or [])}
        if any(_dict(c).get("type") == "primary_key" for c in node.get("constraints") or []):
            return True
        single = (info["unique"] & info["not_null"]) | constrained
        if key:
            if len(key) == 1:
                return key[0] in single
            return any(sorted(combo) == sorted(key) for combo in info["combinations"])
        return bool(single) or bool(info["combinations"])

    def check(self, model: str, columns: set[str] | None = None) -> list[dict[str, Any]]:
        """Findings for one model. `columns` are its output columns when lineage knows them (else the manifest's)."""
        info = self.models.get(model.lower())
        if info is None:
            return []
        node = info["node"]
        found: list[dict[str, Any]] = []

        def add(rule: str, message: str, **extra: Any) -> None:
            severity, _, fix = RULE_DOCS[rule]
            found.append({"rule": rule, "name": RULES[rule], "severity": severity, "model": model,
                          "message": message, "fix": fix, **extra})

        if not info["tests"] and not info["unit_tests"]:
            add("GP001", f"{model} has no tests")
        else:
            key = self._declared_key(node)
            if not self._key_is_tested(info, key):
                what = (f"its key ({', '.join(key)})" if key else "any column")
                add("GP002", f"{model} has no unique + not_null test on {what}", **({"key": key} if key else {}))
        if not str(node.get("description") or "").strip():
            add("GP003", f"{model} has no description")
        documented = {name.lower(): str(_dict(col).get("description") or "").strip()
                      for name, col in _dict(node.get("columns")).items()}
        names = sorted(c for c in (columns if columns else set(documented)) if c != "*")
        missing = [c for c in names if not documented.get(c)]
        if missing:
            shown = missing[:MAX_COLUMNS_LISTED]
            more = f" (+{len(missing) - len(shown)} more)" if len(missing) > len(shown) else ""
            add("GP004", f"{model}: {len(missing)} of {len(names)} column(s) have no description: "
                         f"{', '.join(shown)}{more}", columns=shown, undocumented=len(missing))
        return found
