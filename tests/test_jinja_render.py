"""dbt Jinja rendered without dbt: var(), config(), set, if/for, project macros, and --compiled."""
import json

import pytest

from gulliver import dbt_render, jinja_lite, lineage
from gulliver.cli import main
from gulliver.lint_files import lint_paths, public


def render(source, **kwargs):
    return jinja_lite.render(source, **kwargs).text


def test_set_if_for_and_filters_render_to_sql():
    sql = render(
        "{% set cols = ['a', 'b', 'c'] %}"
        "select {% for c in cols %}sum({{ c }}) as {{ c }}_total{% if not loop.last %}, {% endif %}{% endfor %} "
        "from t {% if cols | length > 2 %}where a > 0{% else %}where 1 = 0{% endif %}")
    assert sql == "select sum(a) as a_total, sum(b) as b_total, sum(c) as c_total from t where a > 0"


def test_var_config_ref_and_source():
    out = jinja_lite.render(
        "{{ config(materialized='table') }}select * from {{ ref('stg_orders') }} o "
        "join {{ source('raw', 'users') }} u on u.id = o.user_id where o.day >= '{{ var('start', '2026-01-01') }}'"
        " and o.country = '{{ var('country') }}'",
        variables={"country": "NL"})
    assert "from stg_orders o" in out.text and "join raw.users u" in out.text
    assert "'2026-01-01'" in out.text and "'NL'" in out.text
    assert "config" not in out.text
    assert out.refs == {"stg_orders"} and out.sources == {"raw.users"}


def test_macro_with_arguments_and_default():
    source = ("{% macro cents(col, scale=2) %}round({{ col }} / 100.0, {{ scale }}){% endmacro %}"
              "select {{ cents('amount') }} as eur, {{ cents('fee', scale=4) }} as fee from t")
    assert render(source) == "select round(amount / 100.0, 2) as eur, round(fee / 100.0, 4) as fee from t"


def test_whitespace_control_and_raw_block():
    assert render("a {%- if true -%} b {%- endif %} c") == "ab c"
    assert render("{% raw %}{{ not rendered }}{% endraw %}") == "{{ not rendered }}"


@pytest.mark.parametrize("source", [
    "{{ ''.__class__.__mro__ }}",                      # attribute walking
    "{{ cycler.__init__.__globals__ }}",               # the classic sandbox escape
    "{{ run_query('drop table t') }}",                 # nothing here can reach a database
    "{{ modules.datetime.datetime.now() }}",
    "{{ ''.format }}",
])
def test_no_python_is_reachable_from_a_template(source):
    assert render(source) == "NULL"      # unknown names and attributes are a placeholder, never a Python object


@pytest.mark.parametrize("source", ["{% import 'os' as os %}{{ os.system('id') }}", "{% include 'secrets.sql' %}"])
def test_tags_outside_the_small_language_are_refused(source):
    with pytest.raises(jinja_lite.Unsupported):
        jinja_lite.render(source)


def test_env_var_never_reads_the_environment(monkeypatch):
    monkeypatch.setenv("GULLIVER_TEST_SECRET", "hunter2")
    assert "hunter2" not in render("select '{{ env_var('GULLIVER_TEST_SECRET', 'fallback') }}'")


def test_runaway_loops_are_stopped():
    with pytest.raises(jinja_lite.Unsupported):
        jinja_lite.render("{% for a in range(9999) %}{% for b in range(9999) %}x{% endfor %}{% endfor %}")
    with pytest.raises(jinja_lite.Unsupported):
        jinja_lite.render("{% macro f() %}{{ f() }}{% endmacro %}{{ f() }}")


def test_tokenizer_is_linear_on_hostile_input():
    import time

    start = time.perf_counter()
    with pytest.raises(jinja_lite.Unsupported):
        jinja_lite.tokenize("{{" * 200_000 + "{%" * 200_000)
    assert time.perf_counter() - start < 5


def _project(tmp_path):
    (tmp_path / "dbt_project.yml").write_text(
        "name: shop\nmacro-paths: ['macros']\nvars:\n  min_amount: 5\n  shop:\n    country: NL\n", encoding="utf-8")
    macros = tmp_path / "macros"
    macros.mkdir()
    (macros / "money.sql").write_text(
        "{% macro cents_to_eur(col) %}round({{ col }} / 100.0, 2){% endmacro %}\n"
        "{% macro recent(col, days=7) %}{{ col }} >= current_date - {{ days }}{% endmacro %}\n", encoding="utf-8")
    models = tmp_path / "models"
    models.mkdir()
    (models / "orders.sql").write_text(
        "{{ config(materialized='table') }}\n"
        "select id, {{ cents_to_eur('amount_cents') }} as amount\n"
        "from {{ source('raw', 'orders') }}\n"
        "where amount_cents >= {{ var('min_amount') }} and country = '{{ var('country') }}'\n"
        "  and {{ recent('created_at', days=30) }}\n", encoding="utf-8")
    (models / "daily.sql").write_text(
        "select * from {{ ref('orders') }} cross join other\n", encoding="utf-8")
    return tmp_path


def test_project_macros_and_vars_are_used(tmp_path):
    root = _project(tmp_path)
    path = root / "models" / "orders.sql"
    out = dbt_render.render_model(path.read_text(encoding="utf-8"), "orders", path)
    assert out is not None
    assert "round(amount_cents / 100.0, 2) as amount" in out.text
    assert "amount_cents >= 5 and country = 'NL'" in out.text
    assert "created_at >= current_date - 30" in out.text


def test_macro_file_is_skipped_not_gv900(tmp_path):
    root = _project(tmp_path)
    result = public(lint_paths([str(root / "macros"), str(root / "models")], dialect="duckdb"))
    rules = [f["rule"] for f in result["findings"]]
    assert "GV900" not in rules
    assert result["files"] == 3 and result["statements"] == 2     # the macro file holds no statement to lint


def test_findings_keep_their_source_line(tmp_path):
    root = _project(tmp_path)
    result = public(lint_paths([str(root / "models")], dialect="duckdb"))
    found = {(f["path"].replace("\\", "/").split("/")[-1], f["rule"], f["position"]["line"]) for f in result["findings"]}
    assert ("daily.sql", "GV001", 1) in found      # select *
    assert ("daily.sql", "GV003", 1) in found      # cross join


def test_lineage_reads_through_macros(tmp_path):
    root = _project(tmp_path)
    models = lineage.load_models(str(root / "models"))
    assert set(models) == {"orders", "daily"}
    lineage.build(models, "duckdb")
    assert not models["orders"].error
    assert "raw.orders" in models["orders"].tables
    assert "amount" in models["orders"].columns


def test_unsupported_jinja_falls_back_to_the_old_shim(tmp_path):
    sql, refs, _ = lineage.render("select * from {{ ref('a') }} {% call statement('x') %}y{% endcall %}", "m")
    assert "from a" in sql and refs == {"a"}


def _compiled(root):
    compiled = root / "target" / "compiled" / "shop" / "models"
    compiled.mkdir(parents=True)
    (compiled / "daily.sql").write_text("select o.id\nfrom orders o\ncross join other\n", encoding="utf-8")
    return root / "target" / "compiled"


def test_compiled_sql_is_used_when_given(tmp_path):
    root = _project(tmp_path)
    compiled = _compiled(root)
    result = public(lint_paths([str(root / "models")], dialect="duckdb", compiled=str(compiled)))
    daily = {f["rule"] for f in result["findings"] if f["path"].endswith("daily.sql")}
    assert "GV003" in daily and "GV001" not in daily     # the compiled SQL has no select *
    assert result["compiled"]["files"] == 1
    models = lineage.load_models(str(root / "models"), compiled=str(compiled))
    lineage.build(models, "duckdb")
    assert list(models["daily"].columns) == ["id"]


def test_compiled_twin_cannot_leave_the_folder(tmp_path):
    root = _project(tmp_path)
    compiled = _compiled(root)
    outside = tmp_path / "target" / "secret.sql"
    outside.write_text("select 1", encoding="utf-8")
    assert dbt_render.compiled_twin(compiled, root / "models" / ".." / ".." / "secret.sql") is None
    assert dbt_render.compiled_twin(compiled, root / "models" / "orders.sql") is None    # no twin: not compiled


def test_cli_lint_and_impact_take_compiled(tmp_path, capsys):
    root = _project(tmp_path)
    compiled = _compiled(root)
    main(["lint", str(root / "models"), "--compiled", str(compiled), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["compiled"]["files"] == 1
    assert main(["impact", "orders.id", "--models", str(root / "models"), "--compiled", str(compiled), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert "daily" in [a["model"] for a in out["affected"]]
    assert main(["lint", str(root / "models"), "--compiled", str(root / "nope"), "--json"]) == 1
    assert "not a folder" in json.loads(capsys.readouterr().out)["error"]
