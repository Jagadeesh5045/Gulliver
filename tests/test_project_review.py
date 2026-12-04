"""dbt project rules (GP001+) and exposures in impact and review, read from the dbt manifest."""

from __future__ import annotations

import asyncio
import json
import shutil

import pytest

from gulliver import dbt_rules, exposures, features, review
from gulliver.cli import main
from gulliver.mcp_server import build_server
from tests.test_review import git, repo  # noqa: F401 - the git repo fixture


def _model(name, sql, deps=(), description="", columns=None, **extra):
    return {"resource_type": "model", "name": name, "compiled_code": sql,
            "original_file_path": f"models/{name}.sql", "description": description,
            "columns": {c: {"name": c, "description": d} for c, d in (columns or {}).items()},
            "depends_on": {"nodes": [f"model.proj.{d}" for d in deps]}, **extra}


def _test(model, kind, column=None, **kwargs):
    return {"resource_type": "test", "name": f"{kind}_{model}_{column}", "attached_node": f"model.proj.{model}",
            "column_name": column, "depends_on": {"nodes": [f"model.proj.{model}"]},
            "test_metadata": {"name": kind, "kwargs": {"column_name": column, **kwargs}}}


def _write(path, models, tests=(), exposure=None, unit_tests=None):
    nodes = {f"model.proj.{m['name']}": m for m in models}
    nodes.update({f"test.proj.t{i}": t for i, t in enumerate(tests)})
    data = {"metadata": {"project_id": "p1", "generated_at": "2026-11-01"}, "nodes": nodes,
            "exposures": exposure or {}, "unit_tests": unit_tests or {}}
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


EXPOSURES = {
    "exposure.proj.weekly_kpis": {"name": "weekly_kpis", "type": "dashboard", "maturity": "high",
                                  "url": "https://bi.example.com/d/1",
                                  "owner": {"name": "Data Team", "email": "data@example.com"},
                                  "depends_on": {"nodes": ["model.proj.revenue"]}},
    "exposure.proj.churn_model": {"name": "churn_model", "type": "ml", "owner": {"name": "ML"},
                                  "depends_on": {"nodes": ["model.proj.unrelated", "source.proj.raw.orders"]}},
    "exposure.proj.broken": "not an object",
}


# -- rules ------------------------------------------------------------------------------------------------
def _rules(manifest_models, tests=(), model="orders", columns=None, unit_tests=None):
    data = {"nodes": {**{f"model.proj.{m['name']}": m for m in manifest_models},
                      **{f"test.proj.t{i}": t for i, t in enumerate(tests)}}, "unit_tests": unit_tests or {}}
    return {f["rule"]: f for f in dbt_rules.Project(data).check(model, columns)}


def test_model_without_tests_and_docs():
    found = _rules([_model("orders", "select id, amount from raw.orders")], columns={"id", "amount"})
    assert set(found) == {"GP001", "GP003", "GP004"}
    assert found["GP001"]["severity"] == "warn" and found["GP003"]["severity"] == "info"
    assert found["GP004"]["columns"] == ["amount", "id"] and found["GP004"]["undocumented"] == 2


def test_documented_model_with_key_tests_is_clean():
    model = _model("orders", "select id, amount from raw.orders", description="One row per order.",
                   columns={"id": "Order id.", "amount": "Order amount."})
    tests = [_test("orders", "unique", "id"), _test("orders", "not_null", "id")]
    assert _rules([model], tests, columns={"id", "amount"}) == {}


def test_tests_but_none_on_the_key():
    model = _model("orders", "select id, amount from raw.orders", description="d", columns={"id": "x", "amount": "y"})
    found = _rules([model], [_test("orders", "not_null", "amount"), _test("orders", "unique", "id")])
    assert set(found) == {"GP002"} and "any column" in found["GP002"]["message"]
    keyed = _model("orders", "select id, amount from raw.orders", description="d", columns={"id": "x", "amount": "y"},
                   config={"unique_key": "id"})
    tests = [_test("orders", "unique", "amount"), _test("orders", "not_null", "amount")]
    found = _rules([keyed], tests)
    assert found["GP002"]["key"] == ["id"] and "its key (id)" in found["GP002"]["message"]


def test_composite_key_constraint_and_unit_tests_count():
    combo = _model("orders", "select a, b from raw.t", description="d", columns={"a": "x", "b": "y"},
                   config={"unique_key": ["a", "b"]})
    test = _test("orders", "unique_combination_of_columns", None, combination_of_columns=["b", "a"])
    assert _rules([combo], [test]) == {}
    constrained = _model("orders", "select a from raw.t", description="d", columns={"a": "x"},
                         constraints=[{"type": "primary_key", "columns": ["a"]}])
    assert _rules([constrained], [_test("orders", "accepted_values", "a")]) == {}
    unit = {"unit_test.proj.orders.t1": {"name": "t1", "model": "orders", "depends_on": {"nodes": []}}}
    found = _rules([_model("orders", "select a from raw.t", description="d", columns={"a": "x"})], unit_tests=unit)
    assert set(found) == {"GP002"}  # tested, but no key test


def test_garbage_manifest_does_not_crash():
    project = dbt_rules.Project({"nodes": {"x": 3, "model.p.m": {"resource_type": "model", "name": "m",
                                                              "columns": "nope", "constraints": [1]},
                                          "test.p.t": {"resource_type": "test", "depends_on": 7}},
                                 "unit_tests": [1, 2]})
    assert {f["rule"] for f in project.check("m")} == {"GP001", "GP003"}
    assert dbt_rules.Project({}).check("m") == []
    assert [r["rule"] for r in dbt_rules.rules()] == ["GP001", "GP002", "GP003", "GP004"]


# -- exposures --------------------------------------------------------------------------------------------
def test_parse_and_reach():
    known = exposures.parse({"exposures": EXPOSURES})
    assert [e["name"] for e in known] == ["churn_model", "weekly_kpis"]
    hit = exposures.reached(known, ["revenue"])
    assert hit["count"] == 1 and hit["exposures"][0] == {
        "name": "weekly_kpis", "type": "dashboard", "owner": {"name": "Data Team", "email": "data@example.com"},
        "url": "https://bi.example.com/d/1", "maturity": "high", "via": ["revenue"]}
    assert exposures.reached(known, [], ["raw.orders"])["exposures"][0]["name"] == "churn_model"
    assert exposures.reached(known, ["nothing"])["count"] == 0
    assert exposures.describe(hit["exposures"][0]) == "weekly_kpis (dashboard, owner Data Team <data@example.com>)"
    many = exposures.parse({"exposures": {f"exposure.p.e{i}": {"name": f"e{i}", "depends_on": {"nodes": ["model.p.m"]}}
                                          for i in range(60)}})
    capped = exposures.reached(many, ["m"])
    assert len(capped["exposures"]) == exposures.MAX_EXPOSURES and capped["truncated"] and capped["count"] == 60


def test_impact_names_the_exposures(tmp_path, state, capsys):
    manifest = _write(tmp_path / "m.json", [
        _model("orders", "select id, amount from raw.orders"),
        _model("revenue", "select sum(amount) as revenue from orders", ["orders"]),
    ], exposure=EXPOSURES)
    result = features.impact("orders.amount", manifest=manifest)
    assert result["status"] == "warn" and [x["name"] for x in result["exposures"]] == ["weekly_kpis"]
    assert result["exposures"][0]["via"] == ["revenue"]
    assert "weekly_kpis (dashboard, owner Data Team <data@example.com>)" in result["next_step"]
    # a source the exposure reads directly, with no model in between
    direct = features.impact("raw.orders", manifest=manifest)
    assert {x["name"] for x in direct["exposures"]} == {"weekly_kpis", "churn_model"}
    assert main(["impact", "orders.amount", "--manifest", manifest]) == 0
    assert "Exposures reached (1):" in capsys.readouterr().out
    # no exposures in the manifest: the result keeps its old shape
    plain = _write(tmp_path / "plain.json", [_model("orders", "select id from raw.orders")])
    assert "exposures" not in features.impact("orders.id", manifest=plain)


# -- review -----------------------------------------------------------------------------------------------
def _pair(tmp_path, head_tests=(), exposure=None, description=""):
    base = _write(tmp_path / "base.json", [
        _model("orders", "select id, amount, status from raw.orders"),
        _model("revenue", "select sum(amount) as revenue from orders", ["orders"]),
        _model("untouched", "select 1 as x"),
    ])
    head = _write(tmp_path / "head.json", [
        _model("orders", "select id, status from raw.orders", description=description),
        _model("revenue", "select sum(amount) as revenue from orders", ["orders"]),
        _model("untouched", "select 1 as x"),
    ], tests=head_tests, exposure=exposure)
    return base, head


def test_review_project_rules_only_for_changed_models(tmp_path, state):
    base, head = _pair(tmp_path)
    r = review.review(None, manifest_base=base, manifest_head=head)
    models = {m["model"]: m for m in r["models"]}
    assert set(models) == {"orders"}  # revenue and untouched did not change: no findings about them
    assert [f["rule"] for f in models["orders"]["project_rules"]] == ["GP001", "GP003", "GP004"]
    flags = [f for f in r["flags"] if f["kind"] == "project_rule"]
    assert len(flags) == 1 and "GP001" in flags[0]["message"] and flags[0]["blocks"] is False
    assert r["summary"]["project_rules"] == 3
    md = review.render_markdown(r)
    assert "`project_rule` orders has no tests (GP001 model-without-tests)" in md
    assert "- info GP004 undocumented-columns: orders: 2 of 2 column(s) have no description: id, status." in md


def test_review_project_rules_pass_and_policy(tmp_path, state):
    tests = [_test("orders", "unique", "id"), _test("orders", "not_null", "id")]
    base, head = _pair(tmp_path, tests, description="One row per order.")
    r = review.review(None, manifest_base=base, manifest_head=head)
    assert [f["rule"] for f in r["models"][0]["project_rules"]] == ["GP004"]
    assert not [f for f in r["flags"] if f["kind"] == "project_rule"]
    base, head = _pair(tmp_path)
    off = review.review(None, manifest_base=base, manifest_head=head,
                        policy=review.Policy.from_mapping({"project_rules": False}))
    assert "project_rules" not in off["models"][0] and "project_rules" not in off["summary"]
    strict = review.review(None, manifest_base=base, manifest_head=head,
                           policy=review.Policy.from_mapping({"fail_on": ["project_rule"]}))
    assert strict["status"] == "block" and any(v["kind"] == "project_rule" for v in strict["violations"])
    with pytest.raises(Exception, match="true or false"):
        review.Policy.from_mapping({"project_rules": "no"})


def test_review_names_exposures_and_owners(tmp_path, state):
    base, head = _pair(tmp_path, exposure=EXPOSURES)
    r = review.review(None, manifest_base=base, manifest_head=head)
    entry = r["models"][0]
    assert [x["name"] for x in entry["exposures"]] == ["weekly_kpis"] and entry["exposures"][0]["via"] == ["revenue"]
    assert r["exposures"][0]["models"] == ["orders"] and r["summary"]["exposures"] == 1
    flag = next(f for f in r["flags"] if f["kind"] == "exposure")
    assert "weekly_kpis (dashboard, owner Data Team <data@example.com>)" in flag["message"]
    md = review.render_markdown(r)
    assert "**Dashboards and other exposures this change reaches**" in md
    assert ("- `weekly_kpis` (dashboard) - owner: Data Team <data@example.com> - https://bi.example.com/d/1 - "
            "through `revenue`") in md
    assert "- exposure `weekly_kpis` (dashboard, owner: Data Team <data@example.com>) <- revenue" in md


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_git_mode_reads_the_branch_manifest(repo, tmp_path, state, capsys):  # noqa: F811
    manifest = _write(tmp_path / "branch.json", [
        _model("user_totals", "select 1 as x"), _model("report", "select 1 as x", ["user_totals"]),
        _model("extra", "select 1 as x"), _model("country", "select 1 as x"),
    ], exposure={"exposure.proj.ops": {"name": "ops", "type": "dashboard", "owner": {"email": "ops@example.com"},
                                       "depends_on": {"nodes": ["model.proj.report"]}}})
    r = review.review(None, base="main", head="feature", models_dir=str(repo / "models"), manifest=manifest)
    models = {m["model"]: m for m in r["models"]}
    assert models["user_totals"]["exposures"][0]["name"] == "ops"
    assert "GP001" in [f["rule"] for f in models["extra"]["project_rules"]]
    without = review.review(None, base="main", head="feature", models_dir=str(repo / "models"))
    assert all("project_rules" not in m and "exposures" not in m for m in without["models"])
    bad = review.review(None, base="main", head="feature", models_dir=str(repo / "models"),
                        manifest=str(tmp_path / "missing.json"))
    assert bad["status"] == "error" and "project manifest" in bad["error"]
    assert main(["review", "--models", str(repo / "models"), "--base", "main", "--head", "feature",
                 "--manifest", manifest, "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["summary"]["exposures"] == 1


def test_mcp_review_takes_the_manifest(tmp_path, state):
    base, head = _pair(tmp_path, exposure=EXPOSURES)

    async def call():
        result = await build_server().call_tool("gulliver_review", {"manifest_base": base, "manifest_head": head,
                                                                    "markdown": True})
        return json.loads(result[0].text) if isinstance(result, list) else result.structured_content

    data = asyncio.run(call())
    assert data["summary"]["exposures"] == 1 and "weekly_kpis" in data["markdown"]
