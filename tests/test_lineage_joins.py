"""Impact through join keys that name no table: USING (...) and NATURAL JOIN."""

from __future__ import annotations

import json

from gulliver import features, lineage
from gulliver.cli import main


def _models(texts):
    models = {}
    for name, text in texts.items():
        sql, refs, sources = lineage.render(text, name)
        models[name] = lineage.Model(name=name, sql=sql, refs=refs, sources=sources)
    lineage.build(models)
    return models


def _hit(models, table, column):
    return {a["model"]: a for a in lineage.impact(models, [(table, column)])["affected"]}


def test_using_column_is_a_use_of_both_sides():
    models = _models({
        "stg": "select event_id, user_id, amount from app.events",
        "dim": "select user_id, country from app.users",
        "mart": "select d.country, count(*) n from {{ ref('stg') }} join {{ ref('dim') }} d using (user_id) group by 1",
    })
    assert models["mart"].join_uses == {("stg", "user_id"), ("dim", "user_id")}
    for table in ("dim", "stg"):
        hit = _hit(models, table, "user_id")
        assert "mart" in hit and hit["mart"]["via"] == [f"{table}.user_id (filter/join)"]
    assert "mart" not in _hit(models, "dim", "plan")


def test_using_reaches_a_source_table_and_only_the_joined_sides():
    models = _models({
        "m": "select a.x from raw.a a join raw.b b using (k) join raw.c c on c.id = a.id",
    })
    assert "m" in _hit(models, "raw.a", "k") and "m" in _hit(models, "raw.b", "k")
    assert "m" not in _hit(models, "raw.c", "k")


def test_dropped_using_column_is_not_an_all_clear(tmp_path):
    folder = tmp_path / "models"
    folder.mkdir()
    (folder / "dim.sql").write_text("select country, plan from app.users\n", encoding="utf-8")  # user_id dropped
    (folder / "mart.sql").write_text(
        "select d.country, count(*) n from app.events join {{ ref('dim') }} d using (user_id) group by 1\n",
        encoding="utf-8")
    result = features.impact("dim.user_id", str(folder))
    assert result["status"] == "warn" and [a["model"] for a in result["affected"]] == ["mart"]


def test_natural_join_uses_the_common_columns_when_both_schemas_are_known():
    models = _models({
        "a": "select id, region, amount from raw.sales",
        "b": "select region, manager from raw.regions",
        "j": "select amount, manager from {{ ref('a') }} natural join {{ ref('b') }}",
    })
    assert models["j"].join_uses == {("a", "region"), ("b", "region")}
    assert "j" in _hit(models, "b", "region")
    assert "j" in _hit(models, "a", "region")
    assert "j" not in _hit(models, "a", "id")


def test_natural_join_with_an_unknown_side_counts_every_column():
    models = _models({"j": "select x from raw.left_t natural join raw.right_t"})
    assert models["j"].join_uses == {("raw.left_t", lineage.NATURAL_UNKNOWN), ("raw.right_t", lineage.NATURAL_UNKNOWN)}
    assert "j" in _hit(models, "raw.right_t", "anything")


def test_natural_join_through_a_cte_and_a_subquery():
    models = _models({
        "b": "select region, manager from raw.regions",
        "j": "with s as (select region, amount from raw.sales) "
             "select amount, manager from s natural join {{ ref('b') }} natural join (select region, 1 as k) q",
    })
    assert ("b", "region") in models["j"].join_uses
    assert "j" in _hit(models, "b", "region") and "j" not in _hit(models, "b", "manager_id")


def test_cli_impact_reports_the_using_dependency(tmp_path, state, capsys):
    folder = tmp_path / "models"
    folder.mkdir()
    (folder / "dim.sql").write_text("select user_id, country from app.users\n", encoding="utf-8")
    (folder / "mart.sql").write_text("select country from app.e join {{ ref('dim') }} using (user_id)\n",
                                     encoding="utf-8")
    assert main(["impact", "dim.user_id", "--models", str(folder), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["count"] == 1 and data["affected"][0]["model"] == "mart"
