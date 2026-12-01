from pathlib import Path

import pytest
import questionary as _questionary
import yaml

from coop_data_doc import wizard, wizard_io
from coop_data_doc.config import Config, render_config_yaml


class RoutedQuestionary:
    """questionary stand-in that answers based on the prompt message.

    Robust to prompt order/count changes: `router(kind, message, kwargs)`
    returns the answer for each prompt. Records every call for assertions.
    """

    # the wizard builds checkbox options with questionary.Choice — pass the
    # real classes through so `choices` carry value/checked the router reads.
    Choice = _questionary.Choice
    Separator = _questionary.Separator

    def __init__(self, router):
        self.router = router
        self.calls: list[tuple[str, str, dict]] = []

    def _q(self, kind, message, **kwargs):
        self.calls.append((kind, message, kwargs))
        answer = self.router(kind, message, kwargs)

        class _Result:
            @staticmethod
            def ask():
                return answer

            @staticmethod
            def unsafe_ask():
                return answer

        return _Result()

    def text(self, message, **kwargs):
        return self._q("text", message, **kwargs)

    def path(self, message, **kwargs):
        return self._q("path", message, **kwargs)

    def confirm(self, message, **kwargs):
        return self._q("confirm", message, **kwargs)

    def select(self, message, **kwargs):
        return self._q("select", message, **kwargs)

    def checkbox(self, message, **kwargs):
        return self._q("checkbox", message, **kwargs)


def make_repos(tmp_path: Path):
    (tmp_path / "sql-repo").mkdir()
    (tmp_path / "pbi-repo").mkdir()


def default_router(answers: dict):
    """Build a router from {substring: answer}; unmatched text keeps the
    prompt's prefilled default (like pressing Enter), unmatched confirm->False."""

    def router(kind, message, kwargs):
        for key, value in answers.items():
            if key.lower() in message.lower():
                return value
        if kind == "confirm":
            return False
        if kind == "checkbox":
            # unmatched checkbox = "press Enter", i.e. keep everything checked
            return [choice.value for choice in kwargs.get("choices", [])]
        return kwargs.get("default", "")

    return router


def test_fresh_setup_with_layers(tmp_path: Path, monkeypatch):
    make_repos(tmp_path)
    answers = {
        "Project name": "My Estate",
        "SQL repo path": "./sql-repo",
        "Power BI repo path": "./pbi-repo",
        "Markdown output": "./docs",
        "HTML site": "./site",
        "SQL — files/patterns to INCLUDE": "**/*.sql",
        "Bronze layer — schemas": "erp_orders, erp_finance",
        "Silver layer — schemas": "stg",
        "Gold layer — schemas": "mart, common, silver",
        "less common settings": True,  # the one gate in front of the six rare settings
        "FOLDER instead of a schema": True,  # opt into the advanced folder step
        "Gold layer — folder": "**/dim/**, **/fact/**",
    }
    fake = RoutedQuestionary(default_router(answers))
    monkeypatch.setattr(wizard_io, "questionary", fake)
    config_path = tmp_path / "coop-data-doc.yml"

    config = wizard.run_setup(config_path)
    assert config.output.dir == "./docs"
    assert config.output.site_dir == "./site"

    assert config is not None
    assert config.project_name == "My Estate"
    assert config.repos["sql"].include == ["**/*.sql"]
    assert config.repos["sql"].exclude == []
    assert config.repos["powerbi"].exclude == []
    assert config.layers["bronze"].schemas == ["erp_orders", "erp_finance"]
    assert config.layers["silver"].schemas == ["stg"]
    assert config.layers["gold"].schemas == ["mart", "common", "silver"]
    # the allowlist is the union of every schema checked in the layer questions
    assert config.include_schemas == ["erp_orders", "erp_finance", "stg", "mart", "common", "silver"]
    assert config.layers["gold"].paths == ["**/dim/**", "**/fact/**"]
    assert Config.load(config_path).layers["gold"].paths == ["**/dim/**", "**/fact/**"]


@pytest.mark.parametrize(
    ("source_mode", "expected", "absent_prompt"),
    [
        ("none", set(), "SQL repo path"),
        ("sql", {"sql"}, "Power BI repo path"),
        ("powerbi", {"powerbi"}, "SQL repo path"),
    ],
)
def test_wizard_supports_progressive_source_modes(
    tmp_path: Path, monkeypatch, source_mode: str, expected: set[str], absent_prompt: str
):
    make_repos(tmp_path)

    def router(kind, message, kwargs):
        if "What local source is available" in message:
            return source_mode
        if "SQL repo path" in message:
            return "./sql-repo"
        if "Power BI repo path" in message:
            return "./pbi-repo"
        if kind == "confirm":
            return False
        if kind == "checkbox":
            return [choice.value for choice in kwargs.get("choices", [])]
        return kwargs.get("default", "")

    fake = RoutedQuestionary(router)
    monkeypatch.setattr(wizard_io, "questionary", fake)
    config_path = tmp_path / "coop-data-doc.yml"
    config = wizard.run_setup(config_path)

    assert config is not None
    assert set(config.repos) == expected
    assert not any(absent_prompt in message for _, message, _ in fake.calls)
    assert Config.load(config_path).repos == config.repos


def test_folder_layering_skipped_by_default(tmp_path: Path, monkeypatch):
    # without opting into the advanced folder step, layers are schema-only
    make_repos(tmp_path)
    answers = {
        "Project name": "Schemas Only",
        "SQL repo path": "./sql-repo",
        "Power BI repo path": "./pbi-repo",
        "Markdown output": "./docs",
        "HTML site": "./site",
        "Gold layer — schemas": "mart, common, silver",
    }
    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(default_router(answers)))
    config = wizard.run_setup(tmp_path / "coop-data-doc.yml")
    assert config is not None
    assert config.layers["gold"].schemas == ["mart", "common", "silver"]
    assert config.layers["gold"].paths == []  # no folder prompts were shown


def test_wizard_reprompts_when_site_dir_nested(tmp_path: Path, monkeypatch):
    # entering a site_dir inside the markdown dir must re-ask, not save a broken config
    make_repos(tmp_path)
    site_answers = iter(["./docs/site", "./docs-site"])  # bad first, good second

    def router(kind, message, kwargs):
        if "Project name" in message:
            return "Estate"
        if "SQL repo path" in message:
            return "./sql-repo"
        if "Power BI repo path" in message:
            return "./pbi-repo"
        if "Markdown output" in message:
            return "./docs"
        if "HTML site" in message:
            return next(site_answers)
        if kind == "confirm":
            return "less common settings" in message
        return kwargs.get("default", "")

    fake = RoutedQuestionary(router)
    monkeypatch.setattr(wizard_io, "questionary", fake)
    config = wizard.run_setup(tmp_path / "coop-data-doc.yml")
    assert config is not None
    assert config.site_dir() == (tmp_path / "docs-site").resolve()
    # the site prompt was shown twice (rejected once, accepted once)
    assert sum("HTML site" in msg for _, msg, _ in fake.calls) == 2


def test_wizard_scopes_to_selected_semantic_models(tmp_path: Path, monkeypatch):
    # when the PBI repo has .SemanticModel folders, the wizard lets the user pick
    # which to document and scopes the include globs to those (plus reports)
    (tmp_path / "sql-repo").mkdir()
    pbi = tmp_path / "pbi-repo"
    (pbi / "Sales.SemanticModel" / "definition").mkdir(parents=True)
    (pbi / "Finance.SemanticModel" / "definition").mkdir(parents=True)
    (pbi / "Sales.Report" / "definition").mkdir(parents=True)
    answers = {
        "Project name": "Scoped",
        "SQL repo path": "./sql-repo",
        "Power BI repo path": "./pbi-repo",
        "Markdown output": "./docs",
        "HTML site": "./site",
        "Semantic models to include": ["Sales.SemanticModel"],  # Finance deselected
        "Power BI — pick the folders": ["Sales.SemanticModel", "Sales.Report"],  # report scope
        "Gold layer — schemas": "mart",
    }
    fake = RoutedQuestionary(default_router(answers))
    monkeypatch.setattr(wizard_io, "questionary", fake)
    config = wizard.run_setup(tmp_path / "coop-data-doc.yml")
    assert config is not None
    inc = config.repos["powerbi"].include
    assert "**/Sales.SemanticModel/**/*.tmdl" in inc
    assert not any("Finance.SemanticModel" in g for g in inc)  # the deselected model is gone
    # the report/pbix globs are scoped to the picked folders, not global
    assert "Sales.Report/**/report.json" in inc and "Sales.Report/**/visual.json" in inc
    assert "Sales.SemanticModel/**/*.pbix" in inc
    assert "**/report.json" not in inc and "**/*.pbix" not in inc


def test_wizard_scoped_config_documents_pbix_only_report(tmp_path: Path, monkeypatch):
    # a report that exists ONLY as a .pbix must still be documented by a
    # wizard-scoped config, matching a default init config (issue #28) — the
    # wizard's own prompt promises "reports are still included". The pbix lives
    # inside the picked folder: the folder pick scopes the pbix glob, so a pbix
    # outside every picked folder would (deliberately) not be crawled.
    from test_pbi_parsers import make_pbix

    from coop_data_doc.cli import run_pipeline

    (tmp_path / "sql-repo").mkdir()
    pbi = tmp_path / "pbi-repo"
    (pbi / "Sales.SemanticModel" / "definition").mkdir(parents=True)
    (pbi / "Sales.SemanticModel" / "definition" / "model.tmdl").write_text(
        "model Sales\n\tculture: en-US\n", encoding="utf-8"
    )
    make_pbix(pbi / "Sales.SemanticModel" / "LoneReport.pbix")  # the only home of this report
    answers = {
        "Project name": "Pbix",
        "SQL repo path": "./sql-repo",
        "Power BI repo path": "./pbi-repo",
        "Markdown output": "./docs",
        "HTML site": "./site",
        "Semantic models to include": ["Sales.SemanticModel"],
    }
    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(default_router(answers)))
    config = wizard.run_setup(tmp_path / "coop-data-doc.yml")
    assert config is not None
    assert "Sales.SemanticModel/**/*.pbix" in config.repos["powerbi"].include  # wizard scoped the pbix in
    graph, _, _ = run_pipeline(config, interactive=False)
    assert "report:lonereport" in graph.nodes  # the pbix-only report got documented


def test_wizard_rerun_preserves_pbix_glob_and_prechecks_models(tmp_path: Path, monkeypatch):
    # re-running setup over a wizard-scoped config keeps documenting pbix files
    # (now via folder-scoped globs) and pre-checks exactly the .SemanticModel
    # folders the prior include scoped to (the .pbix glob must not confuse
    # _previously_selected_models) — issue #28.
    (tmp_path / "sql-repo").mkdir()
    pbi = tmp_path / "pbi-repo"
    (pbi / "Sales.SemanticModel" / "definition").mkdir(parents=True)
    (pbi / "Finance.SemanticModel" / "definition").mkdir(parents=True)
    config_path = tmp_path / "coop-data-doc.yml"
    config_path.write_text(
        render_config_yaml(
            project_name="Estate",
            sql_path="./sql-repo",
            pbi_path="./pbi-repo",
            mappings=[],
            pbi_include=[
                "**/Sales.SemanticModel/**/*.tmdl",
                "**/Sales.SemanticModel/**/*.bim",
                "**/report.json",
                "**/visual.json",
                "**/page.json",
                "**/*.pbix",
            ],
            output_dir="./docs",
            site_dir="./site",
        ),
        encoding="utf-8",
        newline="\n",
    )
    captured: dict = {}

    def router(kind, message, kwargs):
        if kind == "checkbox" and "Semantic models to include" in message:
            captured["model_choices"] = kwargs["choices"]
            return [c.value for c in kwargs["choices"] if c.checked]  # honor prefill
        if "Project name" in message:
            return "Estate"
        if "SQL repo path" in message:
            return "./sql-repo"
        if "Power BI repo path" in message:
            return "./pbi-repo"
        if "Markdown output" in message:
            return "./docs"
        if "HTML site" in message:
            return "./site"
        if kind == "checkbox":  # any folder/layer checkbox: check everything offered
            return [c.value for c in kwargs.get("choices", [])]
        if kind == "confirm":
            return False
        return kwargs.get("default", "")

    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(router))
    config = wizard.run_setup(config_path)
    assert config is not None
    # the global pbix glob is re-scoped to the picked folders (both were checked)
    assert "Sales.SemanticModel/**/*.pbix" in config.repos["powerbi"].include
    assert "Finance.SemanticModel/**/*.pbix" in config.repos["powerbi"].include
    checked = {c.value: c.checked for c in captured["model_choices"]}
    assert checked["Sales.SemanticModel"] is True  # scoped in the prior include -> pre-checked
    assert checked["Finance.SemanticModel"] is False  # not in prior include -> unchecked


def test_wizard_pbi_folder_checkbox_scopes_only_reports_when_models_found(tmp_path: Path, monkeypatch):
    # with .SemanticModel folders on disk the model picker scopes the MODELS; the
    # top-level-folder checkbox still appears, but only to scope the report/pbix
    # globs — the picked model's tmdl/bim globs are unaffected by the folder pick
    # (issue #22's "don't silently drop the model" concern).
    (tmp_path / "sql-repo").mkdir()
    pbi = tmp_path / "pbi-repo"
    (pbi / "Sales.SemanticModel" / "definition").mkdir(parents=True)
    (pbi / "Documentation").mkdir()  # an extra top-level folder the checkbox offers
    answers = {
        "Project name": "Scoped",
        "SQL repo path": "./sql-repo",
        "Power BI repo path": "./pbi-repo",
        "Markdown output": "./docs",
        "HTML site": "./site",
        "Semantic models to include": ["Sales.SemanticModel"],
        "Power BI — pick the folders": ["Documentation"],  # reports live here, not beside the model
    }
    fake = RoutedQuestionary(default_router(answers))
    monkeypatch.setattr(wizard_io, "questionary", fake)
    config = wizard.run_setup(tmp_path / "coop-data-doc.yml")
    assert config is not None
    # the PBI folder checkbox WAS shown (as the report-scope question)
    assert any(kind == "checkbox" and "Power BI — pick the folders" in msg for kind, msg, _ in fake.calls)
    inc = config.repos["powerbi"].include
    # the picked model is unaffected by the folder pick…
    assert "**/Sales.SemanticModel/**/*.tmdl" in inc
    # …while the report globs are scoped to the picked folder only
    assert "Documentation/**/report.json" in inc
    assert not any(g.startswith("Sales.SemanticModel/**/report.json") for g in inc)
    assert config.repos["powerbi"].exclude == []


def test_wizard_preserves_custom_pbi_excludes_when_models_found(tmp_path: Path, monkeypatch):
    # a hand-written exclude in a loaded config survives a re-run even though the
    # folder-skip checkbox is now skipped on the models-found path (issue #22).
    (tmp_path / "sql-repo").mkdir()
    pbi = tmp_path / "pbi-repo"
    (pbi / "Sales.SemanticModel" / "definition").mkdir(parents=True)
    config_path = tmp_path / "coop-data-doc.yml"
    config_path.write_text(
        render_config_yaml(
            project_name="Estate",
            sql_path="./sql-repo",
            pbi_path="./pbi-repo",
            mappings=[],
            pbi_include=["**/Sales.SemanticModel/**/*.tmdl", "**/report.json", "**/*.pbix"],
            pbi_exclude=["**/BACKUP/**"],
            output_dir="./docs",
            site_dir="./site",
        ),
        encoding="utf-8",
        newline="\n",
    )
    answers = {
        "Project name": "Estate",
        "SQL repo path": "./sql-repo",
        "Power BI repo path": "./pbi-repo",
        "Markdown output": "./docs",
        "HTML site": "./site",
        "Semantic models to include": ["Sales.SemanticModel"],
    }
    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(default_router(answers)))
    config = wizard.run_setup(config_path)
    assert config is not None
    assert config.repos["powerbi"].exclude == ["**/BACKUP/**"]  # custom exclude preserved


def test_wizard_reprompts_when_no_model_selected(tmp_path: Path, monkeypatch):
    # unchecking every model re-prompts instead of silently selecting all (#22).
    (tmp_path / "sql-repo").mkdir()
    pbi = tmp_path / "pbi-repo"
    (pbi / "Sales.SemanticModel" / "definition").mkdir(parents=True)
    model_answers = iter([[], ["Sales.SemanticModel"]])  # empty first -> re-ask

    def router(kind, message, kwargs):
        if kind == "checkbox" and "Semantic models to include" in message:
            return next(model_answers)
        if "Project name" in message:
            return "Estate"
        if "SQL repo path" in message:
            return "./sql-repo"
        if "Power BI repo path" in message:
            return "./pbi-repo"
        if "Markdown output" in message:
            return "./docs"
        if "HTML site" in message:
            return "./site"
        if kind == "checkbox":
            return [c.value for c in kwargs.get("choices", [])]
        if kind == "confirm":
            return False
        return kwargs.get("default", "")

    fake = RoutedQuestionary(router)
    monkeypatch.setattr(wizard_io, "questionary", fake)
    config = wizard.run_setup(tmp_path / "coop-data-doc.yml")
    assert config is not None
    # the model picker was shown twice: the empty selection re-prompted
    assert sum("Semantic models to include" in msg for _, msg, _ in fake.calls) == 2
    assert "**/Sales.SemanticModel/**/*.tmdl" in config.repos["powerbi"].include


def test_wizard_autosuggests_schema_mapping_from_dry_run(tmp_path: Path, monkeypatch):
    # a model whose M-code reads schema "sales" but whose object actually lives
    # in SQL schema "mart" is unresolved; the wizard dry-run derives "mart" from
    # where the name lives and the user confirms — no blind typing.
    sql = tmp_path / "sql-repo"
    sql.mkdir()
    (sql / "fact.sql").write_text(
        "CREATE VIEW mart.fact_sales AS SELECT a FROM mart.base;\nGO\n", encoding="utf-8"
    )
    defn = tmp_path / "pbi-repo" / "X.SemanticModel" / "definition"
    (defn / "tables").mkdir(parents=True)
    (defn / "model.tmdl").write_text("model Model\n\tculture: en-US\n", encoding="utf-8")
    (defn / "tables" / "fact_sales.tmdl").write_text(
        "table fact_sales\n"
        "\tcolumn a\n"
        "\t\tdataType: int64\n"
        "\tpartition fact_sales = m\n"
        "\t\tmode: import\n"
        "\t\tsource =\n"
        "\t\t\t\tlet\n"
        '\t\t\t\t    Source = Sql.Database("srv", "wh"),\n'
        '\t\t\t\t    d = Source{[Schema="sales",Item="fact_sales"]}[Data]\n'
        "\t\t\t\tin\n"
        "\t\t\t\t    d\n",
        encoding="utf-8",
    )

    def router(kind, message, kwargs):
        m = message.lower()
        if "project name" in m:
            return "MapTest"
        if "sql repo path" in m:
            return "./sql-repo"
        if "power bi repo path" in m:
            return "./pbi-repo"
        if "markdown output" in m:
            return "./docs"
        if "html site" in m:
            return "./site"
        if "map x" in m and kind == "confirm":  # "Map X → mart?"
            return True
        if kind == "confirm":
            return False
        if kind == "checkbox":
            return [c.value for c in kwargs.get("choices", [])]
        return kwargs.get("default", "")

    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(router))
    config = wizard.run_setup(tmp_path / "coop-data-doc.yml")
    assert config is not None
    rules = {(m.schema_name, m.model) for m in config.schema_mappings}
    assert ("mart", "X") in rules  # derived + confirmed, not typed


def test_wizard_dry_run_leaves_lineage_cache_untouched(tmp_path: Path, monkeypatch):
    # The dry-run scans with a candidate (often narrower) config; a committed
    # answer whose target isn't in that scan must survive byte-identically —
    # the wizard's "Ctrl-C writes nothing" promise extends to the cache file.
    sql = tmp_path / "sql-repo"
    sql.mkdir()
    (sql / "fact.sql").write_text(
        "CREATE VIEW mart.fact_sales AS SELECT a FROM mart.base;\nGO\n", encoding="utf-8"
    )
    defn = tmp_path / "pbi-repo" / "X.SemanticModel" / "definition"
    (defn / "tables").mkdir(parents=True)
    (defn / "model.tmdl").write_text("model Model\n\tculture: en-US\n", encoding="utf-8")
    (defn / "tables" / "fact_sales.tmdl").write_text(
        "table fact_sales\n"
        "\tcolumn a\n"
        "\t\tdataType: int64\n"
        "\tpartition fact_sales = m\n"
        "\t\tmode: import\n"
        "\t\tsource =\n"
        "\t\t\t\tlet\n"
        '\t\t\t\t    Source = Sql.Database("srv", "wh"),\n'
        '\t\t\t\t    d = Source{[Schema="sales",Item="fact_sales"]}[Data]\n'
        "\t\t\t\tin\n"
        "\t\t\t\t    d\n",
        encoding="utf-8",
    )
    cache_file = tmp_path / ".lineage-cache.json"
    cache_file.write_text(
        '{\n  "version": 1,\n  "mappings": {\n'
        '    "pbi_table:x.answered_elsewhere": {\n'
        '      "target": "view:sales.only_on_other_branch",\n'
        '      "method": "interactive"\n    }\n  }\n}\n',
        encoding="utf-8",
        newline="\n",
    )
    before = cache_file.read_bytes()

    def router(kind, message, kwargs):
        m = message.lower()
        if "project name" in m:
            return "MapTest"
        if "sql repo path" in m:
            return "./sql-repo"
        if "power bi repo path" in m:
            return "./pbi-repo"
        if "markdown output" in m:
            return "./docs"
        if "html site" in m:
            return "./site"
        if "map x" in m and kind == "confirm":
            return True
        if kind == "confirm":
            return False
        if kind == "checkbox":
            return [c.value for c in kwargs.get("choices", [])]
        return kwargs.get("default", "")

    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(router))
    config = wizard.run_setup(tmp_path / "coop-data-doc.yml")
    assert config is not None
    assert cache_file.read_bytes() == before


def test_skip_bronze_and_silver(tmp_path: Path, monkeypatch):
    make_repos(tmp_path)
    answers = {
        "Project name": "Gold Only",
        "SQL repo path": "./sql-repo",
        "Power BI repo path": "./pbi-repo",
        "Markdown output": "./docs",
        "HTML site": "./site",
        "Gold layer — schemas": "mart",
    }
    fake = RoutedQuestionary(default_router(answers))
    monkeypatch.setattr(wizard_io, "questionary", fake)
    config_path = tmp_path / "coop-data-doc.yml"

    config = wizard.run_setup(config_path)
    assert config is not None
    assert set(config.layers) == {"gold"}  # bronze + silver skipped
    assert config.layers["gold"].schemas == ["mart"]


def test_rerun_prefills_layers(tmp_path: Path, monkeypatch):
    make_repos(tmp_path)
    config_path = tmp_path / "coop-data-doc.yml"
    answers = {
        "Project name": "Estate",
        "SQL repo path": "./sql-repo",
        "Power BI repo path": "./pbi-repo",
        "Markdown output": "./docs",
        "HTML site": "./site",
        "Bronze layer — schemas": "erp_orders",
        "Gold layer — schemas": "mart",
    }
    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(default_router(answers)))
    assert wizard.run_setup(config_path) is not None

    second = RoutedQuestionary(default_router(answers))
    monkeypatch.setattr(wizard_io, "questionary", second)
    wizard.run_setup(config_path)
    defaults = {msg: kw.get("default") for _, msg, kw in second.calls}
    bronze_default = next(v for m, v in defaults.items() if "Bronze layer — schemas" in m)
    assert bronze_default == "erp_orders"


def test_rerun_drops_a_retired_reviews_list(tmp_path: Path, monkeypatch):
    # the review-findings composition is retired: an older config's reviews:
    # list still loads, and re-running setup writes the config without it
    make_repos(tmp_path)
    config_path = tmp_path / "coop-data-doc.yml"
    config_path.write_text(
        render_config_yaml(
            project_name="Estate",
            sql_path="./sql-repo",
            pbi_path="./pbi-repo",
            mappings=[],
        )
        + 'reviews:\n  - "reviews/sql.json"\n',
        encoding="utf-8",
        newline="\n",
    )
    answers = {
        "Project name": "Estate",
        "SQL repo path": "./sql-repo",
        "Power BI repo path": "./pbi-repo",
        "Markdown output": "./docs",
        "HTML site": "./site",
        "Gold layer — schemas": "mart",
    }
    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(default_router(answers)))
    config = wizard.run_setup(config_path)
    assert config is not None
    assert config.reviews == []
    assert "reviews:" not in config_path.read_text(encoding="utf-8")


def test_fresh_setup_emits_no_reviews_key(tmp_path: Path, monkeypatch):
    # a fresh setup (no existing config) must not write a reviews: block
    make_repos(tmp_path)
    answers = {
        "Project name": "Estate",
        "SQL repo path": "./sql-repo",
        "Power BI repo path": "./pbi-repo",
        "Markdown output": "./docs",
        "HTML site": "./site",
        "Gold layer — schemas": "mart",
    }
    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(default_router(answers)))
    config_path = tmp_path / "coop-data-doc.yml"
    config = wizard.run_setup(config_path)
    assert config is not None
    assert config.reviews == []
    assert "reviews:" not in config_path.read_text(encoding="utf-8")


def make_repos_with_folders(tmp_path: Path, sql_folders, pbi_folders):
    for name in sql_folders:
        (tmp_path / "sql-repo" / name).mkdir(parents=True)
    for name in pbi_folders:
        (tmp_path / "pbi-repo" / name).mkdir(parents=True)
    if not sql_folders:
        (tmp_path / "sql-repo").mkdir(exist_ok=True)
    if not pbi_folders:
        (tmp_path / "pbi-repo").mkdir(exist_ok=True)


def test_folder_checkbox_checked_become_include_globs(tmp_path: Path, monkeypatch):
    # repos with real subfolders → the folder step is an ALLOWLIST checkbox;
    # checking a folder writes Folder-scoped include globs for it, unchecked
    # folders are simply not crawled (no excludes are written)
    make_repos_with_folders(
        tmp_path,
        sql_folders=["archive", "deployment", "procs", "tables"],
        pbi_folders=["backup", "reports"],
    )

    def router(kind, message, kwargs):
        if kind == "checkbox" and "SQL" in message:
            return ["procs", "tables"]  # document these two, leave archive + deployment out
        if kind == "checkbox" and "Power BI" in message:
            return ["reports"]  # leave backup out
        if "Project name" in message:
            return "Estate"
        if "SQL repo path" in message:
            return "./sql-repo"
        if "Power BI repo path" in message:
            return "./pbi-repo"
        if "Markdown output" in message:
            return "./docs"
        if "HTML site" in message:
            return "./site"
        if kind == "confirm":
            return False
        return kwargs.get("default", "")

    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(router))
    config = wizard.run_setup(tmp_path / "coop-data-doc.yml")
    assert config is not None
    assert config.repos["sql"].include == ["procs/**/*.sql", "tables/**/*.sql"]
    assert config.repos["sql"].exclude == []
    # no .SemanticModel folders → the PBI folder pick scopes the full PBI file-type set
    assert "reports/**/*.tmdl" in config.repos["powerbi"].include
    assert not any(g.startswith("backup/") for g in config.repos["powerbi"].include)


def test_folder_checkbox_first_run_nothing_prechecked(tmp_path: Path, monkeypatch):
    # first run: the allowlist checkbox starts with NOTHING checked — checking
    # everything documents every folder via scoped include globs
    make_repos_with_folders(tmp_path, sql_folders=["procs", "tables"], pbi_folders=["reports"])
    captured: dict = {}

    def router(kind, message, kwargs):
        if kind == "checkbox" and "SQL" in message:
            captured["sql_choices"] = kwargs["choices"]
            return [c.value for c in kwargs["choices"]]  # check everything
        if "Project name" in message:
            return "Estate"
        if "SQL repo path" in message:
            return "./sql-repo"
        if "Power BI repo path" in message:
            return "./pbi-repo"
        if "Markdown output" in message:
            return "./docs"
        if "HTML site" in message:
            return "./site"
        if kind == "checkbox":
            return [c.value for c in kwargs.get("choices", [])]
        if kind == "confirm":
            return False
        return kwargs.get("default", "")

    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(router))
    config = wizard.run_setup(tmp_path / "coop-data-doc.yml")
    assert config is not None
    assert all(not c.checked for c in captured["sql_choices"])  # opt-in: nothing pre-checked
    assert config.repos["sql"].include == ["procs/**/*.sql", "tables/**/*.sql"]
    assert config.repos["sql"].exclude == []


def test_folder_checkbox_empty_selection_rejected(tmp_path: Path, monkeypatch):
    # an empty folder selection would silently document nothing — it is rejected
    # and re-asked instead (same pattern as the semantic-model picker)
    make_repos_with_folders(tmp_path, sql_folders=["procs", "tables"], pbi_folders=["reports"])
    sql_answers = iter([[], ["procs"]])  # empty first -> re-ask

    def router(kind, message, kwargs):
        if kind == "checkbox" and "SQL" in message:
            return next(sql_answers)
        if "Project name" in message:
            return "Estate"
        if "SQL repo path" in message:
            return "./sql-repo"
        if "Power BI repo path" in message:
            return "./pbi-repo"
        if "Markdown output" in message:
            return "./docs"
        if "HTML site" in message:
            return "./site"
        if kind == "checkbox":
            return [c.value for c in kwargs.get("choices", [])]
        if kind == "confirm":
            return False
        return kwargs.get("default", "")

    fake = RoutedQuestionary(router)
    monkeypatch.setattr(wizard_io, "questionary", fake)
    config = wizard.run_setup(tmp_path / "coop-data-doc.yml")
    assert config is not None
    # the SQL folder checkbox was shown twice: the empty selection re-prompted
    assert sum(kind == "checkbox" and "SQL — pick the folders" in msg for kind, msg, _ in fake.calls) == 2
    assert config.repos["sql"].include == ["procs/**/*.sql"]


def test_folder_checkbox_rerun_prefills_from_scoped_includes(tmp_path: Path, monkeypatch):
    # a re-run pre-checks the folders already scoped in the include list and
    # keeps any hand-written nested exclude glob (**/BACKUP/**) untouched
    make_repos_with_folders(tmp_path, sql_folders=["archive", "procs", "tables"], pbi_folders=[])
    config_path = tmp_path / "coop-data-doc.yml"
    config_path.write_text(
        render_config_yaml(
            project_name="Estate",
            sql_path="./sql-repo",
            pbi_path="./pbi-repo",
            mappings=[],
            sql_include=["procs/**/*.sql", "tables/**/*.sql"],
            sql_exclude=["**/BACKUP/**"],
            output_dir="./docs",
            site_dir="./site",
        ),
        encoding="utf-8",
        newline="\n",
    )

    captured: dict = {}

    def router(kind, message, kwargs):
        if kind == "checkbox" and "SQL" in message:
            captured["sql_choices"] = kwargs["choices"]
            return [c.value for c in kwargs["choices"] if c.checked]  # honor prefilled state
        if "Project name" in message:
            return "Estate"
        if "SQL repo path" in message:
            return "./sql-repo"
        if "Power BI repo path" in message:
            return "./pbi-repo"
        if "Markdown output" in message:
            return "./docs"
        if "HTML site" in message:
            return "./site"
        if kind == "confirm":
            return False
        return kwargs.get("default", "")

    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(router))
    config = wizard.run_setup(config_path)
    assert config is not None
    # procs/tables came in pre-checked; archive unchecked
    checked = {c.value: c.checked for c in captured["sql_choices"]}
    assert checked == {"archive": False, "procs": True, "tables": True}
    # honoring the prefill round-trips the include list untouched…
    assert config.repos["sql"].include == ["procs/**/*.sql", "tables/**/*.sql"]
    # …and the nested custom exclude glob survives
    assert config.repos["sql"].exclude == ["**/BACKUP/**"]


def test_folder_checkbox_legacy_excludes_read_as_unchecked(tmp_path: Path, monkeypatch):
    # a legacy denylist config (broad include + **/Name/** excludes) pre-checks
    # NOTHING — the excluded folder and its siblings all read as unchecked,
    # and the first selection converts the repo to allowlist mode
    make_repos_with_folders(tmp_path, sql_folders=["archive", "procs", "tables"], pbi_folders=[])
    config_path = tmp_path / "coop-data-doc.yml"
    config_path.write_text(
        render_config_yaml(
            project_name="Estate",
            sql_path="./sql-repo",
            pbi_path="./pbi-repo",
            mappings=[],
            sql_exclude=["**/archive/**"],
            output_dir="./docs",
            site_dir="./site",
        ),
        encoding="utf-8",
        newline="\n",
    )

    captured: dict = {}

    def router(kind, message, kwargs):
        if kind == "checkbox" and "SQL" in message:
            captured["sql_choices"] = kwargs["choices"]
            return ["procs", "tables"]  # archive stays out, now via the allowlist
        if "Project name" in message:
            return "Estate"
        if "SQL repo path" in message:
            return "./sql-repo"
        if "Power BI repo path" in message:
            return "./pbi-repo"
        if "Markdown output" in message:
            return "./docs"
        if "HTML site" in message:
            return "./site"
        if kind == "confirm":
            return False
        return kwargs.get("default", "")

    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(router))
    config = wizard.run_setup(config_path)
    assert config is not None
    assert all(not c.checked for c in captured["sql_choices"])  # legacy config: nothing pre-checked
    assert config.repos["sql"].include == ["procs/**/*.sql", "tables/**/*.sql"]
    assert config.repos["sql"].exclude == []  # the **/archive/** exclude is superseded


def test_folder_include_falls_back_to_text_when_repo_absent(tmp_path: Path, monkeypatch):
    # repo path the user hasn't cloned yet → no folders to list → type globs
    (tmp_path / "pbi-repo").mkdir()
    answers = {
        "Project name": "Estate",
        "Power BI repo path": "./pbi-repo",
        "Markdown output": "./docs",
        "HTML site": "./site",
        "SQL — files/patterns to INCLUDE": "warehouse/**/*.sql",
    }

    def router(kind, message, kwargs):
        if "SQL repo path" in message:
            return "./not-cloned-yet"  # doesn't exist
        if "doesn't exist" in message:  # "use it anyway?" confirm
            return True
        for key, value in answers.items():
            if key.lower() in message.lower():
                return value
        if kind == "confirm":
            return False
        if kind == "checkbox":
            return [c.value for c in kwargs.get("choices", [])]
        return kwargs.get("default", "")

    fake = RoutedQuestionary(router)
    monkeypatch.setattr(wizard_io, "questionary", fake)
    config_path = tmp_path / "coop-data-doc.yml"
    config = wizard.run_setup(config_path)
    assert config is None  # saved but not runnable (repo missing) — still wrote the file
    # the SQL folder step degraded to the comma-separated text prompt
    assert any(kind == "text" and "SQL — files/patterns to INCLUDE" in msg for kind, msg, _ in fake.calls)
    assert not any(kind == "checkbox" and "SQL" in msg for kind, msg, _ in fake.calls)
    assert '"warehouse/**/*.sql"' in config_path.read_text(encoding="utf-8")  # typed glob was written


def test_folder_name_from_glob_contract():
    # the parser that lets a re-run map a saved exclude back to a checkbox
    from coop_data_doc.folders import folder_name_from_glob as f

    assert f("**/archive/**") == "archive"
    assert f("archive/**") == "archive"  # legacy prefix-less form
    assert f("archive/*") == "archive"  # legacy single-star form
    assert f("**/Editor and Theme Files/**") == "Editor and Theme Files"
    assert f("**/back[[]up]/**") == "back[up]"  # escaped metachars round-trip
    assert f("**/a/b/**") is None  # nested path → preserved as custom
    assert f("**/data*/**") is None  # real wildcard pattern → custom
    assert f("**/*.sql") is None  # file glob → custom
    assert f("Name") is None  # no recognized suffix → custom


def test_folder_checkbox_escapes_metachar_names_so_crawler_includes_correctly(tmp_path: Path, monkeypatch):
    # a folder whose name contains fnmatch metacharacters must still be included
    # literally — and must NOT bleed into a similarly-named sibling
    from coop_data_doc.crawler import crawl

    (tmp_path / "sql-repo" / "back[up]").mkdir(parents=True)
    (tmp_path / "sql-repo" / "backu").mkdir(parents=True)
    (tmp_path / "sql-repo" / "back[up]" / "old.sql").write_text("select 1", encoding="utf-8")
    (tmp_path / "sql-repo" / "backu" / "live.sql").write_text("select 1", encoding="utf-8")
    (tmp_path / "pbi-repo").mkdir()

    def router(kind, message, kwargs):
        if kind == "checkbox" and "SQL" in message:
            return ["back[up]"]  # document the metacharacter folder, leave its sibling out
        if "Project name" in message:
            return "Estate"
        if "SQL repo path" in message:
            return "./sql-repo"
        if "Power BI repo path" in message:
            return "./pbi-repo"
        if "Markdown output" in message:
            return "./docs"
        if "HTML site" in message:
            return "./site"
        if kind == "confirm":
            return False
        return kwargs.get("default", "")

    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(router))
    config = wizard.run_setup(tmp_path / "coop-data-doc.yml")
    assert config is not None
    assert config.repos["sql"].include == ["back[[]up]/**/*.sql"]  # escaped, not raw

    inventory, _ = crawl(config)
    paths = {entry.path for entry in inventory.entries}
    assert "back[up]/old.sql" in paths  # checked metachar folder really crawled
    assert "backu/live.sql" not in paths  # unchecked sibling NOT swept in by the glob


def test_folder_checkbox_rerun_preserves_nested_custom_glob(tmp_path: Path, monkeypatch):
    # a genuinely nested skip pattern (**/a/b/**) isn't a folder toggle; it must
    # survive a re-run untouched alongside the allowlist include globs
    make_repos_with_folders(tmp_path, sql_folders=["archive", "procs", "tables"], pbi_folders=[])
    config_path = tmp_path / "coop-data-doc.yml"
    config_path.write_text(
        render_config_yaml(
            project_name="Estate",
            sql_path="./sql-repo",
            pbi_path="./pbi-repo",
            mappings=[],
            sql_include=["procs/**/*.sql"],
            sql_exclude=["**/a/b/**"],
            output_dir="./docs",
            site_dir="./site",
        ),
        encoding="utf-8",
        newline="\n",
    )

    def router(kind, message, kwargs):
        if kind == "checkbox" and "SQL" in message:
            return [c.value for c in kwargs["choices"] if c.checked]  # honor prefill
        if "Project name" in message:
            return "Estate"
        if "SQL repo path" in message:
            return "./sql-repo"
        if "Power BI repo path" in message:
            return "./pbi-repo"
        if "Markdown output" in message:
            return "./docs"
        if "HTML site" in message:
            return "./site"
        if kind == "confirm":
            return False
        return kwargs.get("default", "")

    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(router))
    config = wizard.run_setup(config_path)
    assert config is not None
    # **/a/b/** kept verbatim; procs still the only documented folder
    assert config.repos["sql"].include == ["procs/**/*.sql"]
    assert config.repos["sql"].exclude == ["**/a/b/**"]


def test_folder_checkbox_unchecking_drops_its_scoped_globs(tmp_path: Path, monkeypatch):
    # re-running and unchecking a previously-documented folder removes its globs
    make_repos_with_folders(tmp_path, sql_folders=["archive", "procs", "tables"], pbi_folders=[])
    config_path = tmp_path / "coop-data-doc.yml"
    config_path.write_text(
        render_config_yaml(
            project_name="Estate",
            sql_path="./sql-repo",
            pbi_path="./pbi-repo",
            mappings=[],
            sql_include=["procs/**/*.sql", "tables/**/*.sql"],
            output_dir="./docs",
            site_dir="./site",
        ),
        encoding="utf-8",
        newline="\n",
    )

    def router(kind, message, kwargs):
        if kind == "checkbox" and "SQL" in message:
            return ["procs"]  # uncheck tables
        if "Project name" in message:
            return "Estate"
        if "SQL repo path" in message:
            return "./sql-repo"
        if "Power BI repo path" in message:
            return "./pbi-repo"
        if "Markdown output" in message:
            return "./docs"
        if "HTML site" in message:
            return "./site"
        if kind == "confirm":
            return False
        return kwargs.get("default", "")

    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(router))
    config = wizard.run_setup(config_path)
    assert config is not None
    assert config.repos["sql"].include == ["procs/**/*.sql"]  # tables unchecked → globs dropped


def make_sql_estate(tmp_path: Path):
    """Repos with real SQL in three schemas, so the wizard's scan discovers
    schemas to offer as layer checkboxes (issue #35)."""
    sql = tmp_path / "sql-repo"
    sql.mkdir()
    (sql / "marts.sql").write_text(
        "CREATE VIEW mart.v_sales AS SELECT a FROM stg.raw_orders;\nGO\n", encoding="utf-8"
    )
    (sql / "erp.sql").write_text("CREATE TABLE erp.customers (id INT);\nGO\n", encoding="utf-8")
    (tmp_path / "pbi-repo").mkdir()


def test_layer_checkboxes_from_scanned_schemas(tmp_path: Path, monkeypatch):
    # issue #35: with repos on disk the layer prompts are checkboxes over the
    # scanned schemas — confirm, don't type — and each schema is offered once
    # (a bronze pick disappears from the silver/gold choices). A checked schema
    # is both included AND layered; an unchecked one is excluded from the docs.
    make_sql_estate(tmp_path)
    captured: dict = {}

    def router(kind, message, kwargs):
        if kind == "checkbox" and "Bronze layer" in message:
            captured["bronze"] = kwargs["choices"]
            return ["erp"]
        if kind == "checkbox" and "Silver layer" in message:
            return []  # skip silver
        if kind == "checkbox" and "Gold layer" in message:
            captured["gold"] = kwargs["choices"]
            return ["mart"]
        if kind == "checkbox" and "Include WITHOUT a layer" in message:
            return []  # stg stays out entirely
        if "Project name" in message:
            return "Estate"
        if "SQL repo path" in message:
            return "./sql-repo"
        if "Power BI repo path" in message:
            return "./pbi-repo"
        if "Markdown output" in message:
            return "./docs"
        if "HTML site" in message:
            return "./site"
        if kind == "checkbox":
            return [c.value for c in kwargs.get("choices", [])]
        if kind == "confirm":
            return False
        return kwargs.get("default", "")

    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(router))
    config = wizard.run_setup(tmp_path / "coop-data-doc.yml")
    assert config is not None
    # checkbox picks land in the config exactly like typed answers did
    assert config.layers["bronze"].schemas == ["erp"]
    assert config.layers["gold"].schemas == ["mart"]
    assert "silver" not in config.layers
    # the allowlist is the union of the checked schemas; stg was never checked
    assert config.include_schemas == ["erp", "mart"]
    # bronze offered every discovered schema (+ the typed escape hatch)
    bronze_values = [c.value for c in captured["bronze"]]
    assert bronze_values == ["erp", "mart", "stg", "__manual__"]
    # gold no longer offers the schema bronze took
    gold_values = [c.value for c in captured["gold"]]
    assert "erp" not in gold_values
    assert "mart" in gold_values and "stg" in gold_values


def test_layer_checkbox_manual_escape_hatch(tmp_path: Path, monkeypatch):
    # picking the "(add schemas by typing them next)" entry appends typed
    # schemas — for schemas not in the repo yet — without duplicates.
    make_sql_estate(tmp_path)

    def router(kind, message, kwargs):
        if kind == "checkbox" and "Gold layer" in message:
            return ["mart", "__manual__"]
        if "Gold layer — additional schemas" in message:
            return "future_gold, mart"  # mart already picked -> deduped
        if kind == "checkbox" and "layer" in message:
            return []  # skip bronze/silver
        if "Project name" in message:
            return "Estate"
        if "SQL repo path" in message:
            return "./sql-repo"
        if "Power BI repo path" in message:
            return "./pbi-repo"
        if "Markdown output" in message:
            return "./docs"
        if "HTML site" in message:
            return "./site"
        if kind == "checkbox":
            return [c.value for c in kwargs.get("choices", [])]
        if kind == "confirm":
            return False
        return kwargs.get("default", "")

    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(router))
    config = wizard.run_setup(tmp_path / "coop-data-doc.yml")
    assert config is not None
    assert config.layers["gold"].schemas == ["mart", "future_gold"]
    # the typed schemas join the allowlist too (erp/stg were never checked)
    assert config.include_schemas == ["mart", "future_gold"]


def test_layer_checkbox_no_layer_catchall_includes_without_layer(tmp_path: Path, monkeypatch):
    # the catch-all checkbox documents a schema without forcing a layer on it:
    # it lands in include_schemas but in no layers.*.schemas rule (it gets the
    # read/write heuristic at build time)
    make_sql_estate(tmp_path)

    def router(kind, message, kwargs):
        if kind == "checkbox" and "Gold layer" in message:
            return ["mart"]
        if kind == "checkbox" and "Include WITHOUT a layer" in message:
            return ["stg"]  # document stg, layer it automatically
        if kind == "checkbox" and "layer" in message:
            return []  # skip bronze/silver
        if "Project name" in message:
            return "Estate"
        if "SQL repo path" in message:
            return "./sql-repo"
        if "Power BI repo path" in message:
            return "./pbi-repo"
        if "Markdown output" in message:
            return "./docs"
        if "HTML site" in message:
            return "./site"
        if kind == "checkbox":
            return [c.value for c in kwargs.get("choices", [])]
        if kind == "confirm":
            return False
        return kwargs.get("default", "")

    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(router))
    config = wizard.run_setup(tmp_path / "coop-data-doc.yml")
    assert config is not None
    assert config.layers["gold"].schemas == ["mart"]
    assert all("stg" not in rule.schemas for rule in config.layers.values())  # no forced layer
    assert config.include_schemas == ["mart", "stg"]  # but stg IS documented


def test_layer_checkbox_empty_total_selection_rejected(tmp_path: Path, monkeypatch):
    # checking NOTHING at any layer (and nothing in the catch-all) would silently
    # document nothing — it is rejected and re-asked instead
    make_sql_estate(tmp_path)
    gold_answers = iter([[], ["mart"]])  # empty first -> re-ask

    def router(kind, message, kwargs):
        if kind == "checkbox" and "Gold layer" in message:
            return next(gold_answers)
        if kind == "checkbox" and "layer" in message:
            return []  # bronze/silver/catch-all: nothing
        if "Project name" in message:
            return "Estate"
        if "SQL repo path" in message:
            return "./sql-repo"
        if "Power BI repo path" in message:
            return "./pbi-repo"
        if "Markdown output" in message:
            return "./docs"
        if "HTML site" in message:
            return "./site"
        if kind == "checkbox":
            return [c.value for c in kwargs.get("choices", [])]
        if kind == "confirm":
            return False
        return kwargs.get("default", "")

    fake = RoutedQuestionary(router)
    monkeypatch.setattr(wizard_io, "questionary", fake)
    config = wizard.run_setup(tmp_path / "coop-data-doc.yml")
    assert config is not None
    # the gold layer checkbox was shown twice: the empty total re-prompted
    assert sum(kind == "checkbox" and "Gold layer" in msg for kind, msg, _ in fake.calls) == 2
    assert config.layers["gold"].schemas == ["mart"]
    assert config.include_schemas == ["mart"]


def test_layer_checkbox_rerun_prechecks_saved_schemas(tmp_path: Path, monkeypatch):
    # re-running setup pre-checks the schemas already in each layer rule
    # (checkbox parity with test_rerun_prefills_layers), and keeps schemas
    # saved in a rule but no longer discovered (offered checked). A schema in
    # include_schemas but no layer rule pre-checks in the catch-all instead.
    make_sql_estate(tmp_path)
    config_path = tmp_path / "coop-data-doc.yml"
    config_path.write_text(
        render_config_yaml(
            project_name="Estate",
            sql_path="./sql-repo",
            pbi_path="./pbi-repo",
            mappings=[],
            layers={"gold": {"schemas": ["mart", "not_scanned_yet"], "paths": []}},
            include_schemas=["mart", "not_scanned_yet", "stg"],  # stg: included, not layered
            output_dir="./docs",
            site_dir="./site",
        ),
        encoding="utf-8",
        newline="\n",
    )
    captured: dict = {}

    def router(kind, message, kwargs):
        if kind == "checkbox" and "Gold layer" in message:
            captured["gold"] = kwargs["choices"]
            return [c.value for c in kwargs["choices"] if getattr(c, "checked", False)]  # honor prefill
        if kind == "checkbox" and "Include WITHOUT a layer" in message:
            captured["catchall"] = kwargs["choices"]
            return [c.value for c in kwargs["choices"] if getattr(c, "checked", False)]  # honor prefill
        if kind == "checkbox" and "layer" in message:
            return []
        if "Project name" in message:
            return "Estate"
        if "SQL repo path" in message:
            return "./sql-repo"
        if "Power BI repo path" in message:
            return "./pbi-repo"
        if "Markdown output" in message:
            return "./docs"
        if "HTML site" in message:
            return "./site"
        if kind == "checkbox":
            return [c.value for c in kwargs.get("choices", [])]
        if kind == "confirm":
            return False
        return kwargs.get("default", "")

    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(router))
    config = wizard.run_setup(config_path)
    assert config is not None
    checked = {c.value: c.checked for c in captured["gold"] if c.value != "__manual__"}
    assert checked["mart"] is True  # saved in the rule -> pre-checked
    assert checked["not_scanned_yet"] is True  # saved but undiscovered -> still offered, checked
    assert checked["erp"] is False and checked["stg"] is False
    catchall_checked = {c.value: c.checked for c in captured["catchall"]}
    assert catchall_checked == {"erp": False, "stg": True}  # stg was included without a layer
    assert config.layers["gold"].schemas == ["mart", "not_scanned_yet"]  # round-trips untouched
    assert config.include_schemas == ["mart", "not_scanned_yet", "stg"]  # allowlist round-trips too


def test_ctrl_c_writes_nothing(tmp_path: Path, monkeypatch):
    make_repos(tmp_path)

    def router(kind, message, kwargs):
        if "Project name" in message:
            return None  # user hits Ctrl-C at the first prompt
        return ""

    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(router))
    config_path = tmp_path / "coop-data-doc.yml"
    with pytest.raises(KeyboardInterrupt):
        wizard.run_setup(config_path)
    assert not config_path.exists()


def test_layer_checkboxes_offer_the_schemas_of_every_kept_repo(tmp_path: Path, monkeypatch):
    # A config with a second SQL repo (a second live source's folder, written
    # by coop, never asked about by the wizard): its schemas are scanned and
    # offered in the layer step too, a kept repo that is not on disk does not
    # turn the scan off, and both repos and the live sources round-trip.
    make_sql_estate(tmp_path)
    lake = tmp_path / "live" / "lake" / "Tables"
    lake.mkdir(parents=True)
    (lake / "lh.customers.sql").write_text("CREATE TABLE lh.customers (id INT);\n", encoding="utf-8")
    config_path = tmp_path / "coop-data-doc.yml"
    config_path.write_text(
        render_config_yaml(
            project_name="Estate",
            repos={
                "sql": {"path": "./sql-repo", "include": ["**/*.sql"], "exclude": []},
                "powerbi": {"path": "./pbi-repo", "include": ["**/*.tmdl"], "exclude": []},
                "sql_lake": {"path": "./live/lake", "include": ["**/*.sql"], "exclude": []},
                "sql_gone": {"path": "./live/not-read-yet", "include": ["**/*.sql"], "exclude": []},
            },
            mappings=[],
            layers={},
            output_dir="./docs",
            site_dir="./site",
            live_sources={
                "dev_lake": {
                    "server": "host.example",
                    "database": "lake",
                    "repo": "sql_lake",
                    "environment": "dev",
                },
            },
        ),
        encoding="utf-8",
        newline="\n",
    )
    captured: dict = {}

    def router(kind, message, kwargs):
        if kind == "checkbox" and "Gold layer" in message:
            captured["gold"] = [c.value for c in kwargs["choices"]]
            return ["lh"]
        if kind == "checkbox" and "layer" in message:
            return []
        if "SQL repo path" in message:
            return "./sql-repo"
        if "Power BI repo path" in message:
            return "./pbi-repo"
        if "Markdown output" in message:
            return "./docs"
        if "HTML site" in message:
            return "./site"
        if kind == "checkbox":
            return [c.value for c in kwargs.get("choices", [])]
        if kind == "confirm":
            return False
        return kwargs.get("default", "")

    monkeypatch.setattr(wizard_io, "questionary", RoutedQuestionary(router))
    # Saved, though not runnable yet: one kept repo's folder is not on disk.
    assert wizard.run_setup(config_path) is None
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert "lh" in captured["gold"]  # the second repo's schema is offered
    assert {"erp", "stg", "mart"} <= set(captured["gold"])  # with the first repo's
    assert saved["layers"]["gold"]["schemas"] == ["lh"]
    assert sorted(saved["repos"]) == ["powerbi", "sql", "sql_gone", "sql_lake"]
    assert saved["repos"]["sql_lake"]["path"] == "./live/lake"
    assert sorted(saved["live_sources"]) == ["dev_lake"]


RARE_PROMPTS = (
    "HTML site output",
    "FOLDER instead",
    "Schemas to DROP",
    "Logo image",
    "brand color",
    "Accent color",
)


def test_wizard_keeps_rare_settings_behind_one_question(tmp_path: Path, monkeypatch):
    # No (the default) asks none of the six and writes the defaults...
    make_repos(tmp_path)
    answers = {"SQL repo path": "./sql-repo", "Power BI repo path": "./pbi-repo"}
    fake = RoutedQuestionary(default_router(answers))
    monkeypatch.setattr(wizard_io, "questionary", fake)
    config_path = tmp_path / "coop-data-doc.yml"
    config = wizard.run_setup(config_path)
    assert config is not None
    asked = [msg for _, msg, _ in fake.calls]
    assert sum("less common settings" in msg for msg in asked) == 1
    assert not [msg for msg in asked if any(key in msg for key in RARE_PROMPTS)]
    assert (config.output.dir, config.output.site_dir) == ("./data-docs", "./data-docs-site")
    assert config.ignore_schemas == []

    # ...and on a config that has them, No keeps every one as it is.
    text = config_path.read_text(encoding="utf-8")
    saved = yaml.safe_load(text)
    saved["output"] = {"dir": "./md", "site_dir": "./html"}
    saved["ignore_schemas"] = ["staging"]
    saved["layers"] = {"gold": {"schemas": [], "paths": ["**/gold/**"]}}
    saved["branding"] = {"logo": "logo.png", "primary_color": "#112233", "accent_color": "#445566"}
    config_path.write_text(yaml.safe_dump(saved), encoding="utf-8")
    answers = {"already exists": True, "SQL repo path": "./sql-repo", "Power BI repo path": "./pbi-repo"}
    fake = RoutedQuestionary(default_router(answers))
    monkeypatch.setattr(wizard_io, "questionary", fake)
    again = wizard.run_setup(config_path)
    assert again is not None
    assert not [msg for _, msg, _ in fake.calls if any(key in msg for key in RARE_PROMPTS)]
    assert (again.output.dir, again.output.site_dir) == ("./md", "./html")
    assert again.ignore_schemas == ["staging"]
    assert again.layers["gold"].paths == ["**/gold/**"]
    assert (again.branding.logo, again.branding.primary_color, again.branding.accent_color) == (
        "logo.png",
        "#112233",
        "#445566",
    )


# --- live-source-only estates: the layer step is asked from the scanned snapshot ---


class ScriptedIO(wizard_io.WizardIO):
    """WizardIO that answers by prompt id and records every id asked.

    ``answers`` maps a prompt id to a value, to an iterator of values (one per
    time the prompt is asked), or (for checkboxes) to a callable taking the
    offered choices. Anything unscripted takes the prompt's default; an
    unscripted checkbox keeps what is pre-checked (pressing Enter)."""

    def __init__(self, answers: dict | None = None):
        self.answers = answers or {}
        self.asked: list[str] = []
        self.choices: dict[str, list] = {}
        self.choices_for_select: dict[str, list] = {}
        self.notices: list[str] = []

    def _get(self, prompt_id, default):
        from collections.abc import Iterator

        self.asked.append(prompt_id)
        answer = self.answers.get(prompt_id, default)
        return next(answer) if isinstance(answer, Iterator) else answer

    def text(self, prompt_id, message, default=""):
        return self._get(prompt_id, default)

    def path(self, prompt_id, message, default=""):
        return self._get(prompt_id, default)

    def confirm(self, prompt_id, message, default=False):
        # "doesn't exist (yet). Use it anyway?" -> yes, unless scripted
        return self._get(prompt_id, True if prompt_id.endswith("_missing") else default)

    def select(self, prompt_id, message, choices, default=None):
        self.choices_for_select[prompt_id] = list(choices)
        return self._get(prompt_id, default or choices[0].value)

    def checkbox(self, prompt_id, message, choices):
        self.choices[prompt_id] = list(choices)
        answer = self._get(prompt_id, None)
        if callable(answer):
            return answer(choices)
        if answer is None:
            return [c.value for c in choices if getattr(c, "checked", False)]
        return answer

    def notice(self, message):
        self.notices.append(message)


LAYER_PROMPTS = {"bronze_layer", "silver_layer", "gold_layer", "no_layer"}


def make_live_only_estate(tmp_path: Path, **overrides) -> Path:
    """A config whose only repo is a live source's snapshot folder (no `sql`
    or `powerbi` repo), with SQL in four schemas, as `snapshot` writes it."""
    live = tmp_path / "live_dev"
    (live / "Tables").mkdir(parents=True)
    (live / "Views").mkdir()
    (live / "Tables" / "bronze.orders.sql").write_text(
        "CREATE TABLE bronze.orders (id INT);\n", encoding="utf-8"
    )
    (live / "Tables" / "silver.orders.sql").write_text(
        "CREATE TABLE silver.orders (id INT);\n", encoding="utf-8"
    )
    (live / "Tables" / "staging.tmp.sql").write_text("CREATE TABLE staging.tmp (id INT);\n", encoding="utf-8")
    (live / "Views" / "gold.v_orders.sql").write_text(
        "CREATE VIEW gold.v_orders AS SELECT id FROM silver.orders;\n", encoding="utf-8"
    )
    values = {
        "project_name": "Live Estate",
        "repos": {"live_dev": {"path": "./live_dev", "include": ["**/*.sql"], "exclude": []}},
        "mappings": [],
        "layers": {},
        "output_dir": "./docs",
        "site_dir": "./site",
        "live_sources": {
            "dev": {"server": "host.example", "database": "devdb", "repo": "live_dev", "environment": "dev"}
        },
    }
    values.update(overrides)
    config_path = tmp_path / "coop-data-doc.yml"
    config_path.write_text(render_config_yaml(**values), encoding="utf-8", newline="\n")
    return config_path


def test_live_only_config_asks_layers_from_the_snapshot(tmp_path: Path):
    # The live repo is scanned; with no local sql repo the layer checkboxes are
    # still asked and offer the live schemas. Checked schemas are layered and
    # included; an unchecked one (staging) is left out.
    config_path = make_live_only_estate(tmp_path)
    io = ScriptedIO(
        {
            "bronze_layer": ["bronze"],
            "silver_layer": ["silver"],
            "gold_layer": ["gold"],
            "no_layer": [],
        }
    )
    config = wizard.run_setup(config_path, io)
    assert config is not None
    assert LAYER_PROMPTS <= set(io.asked)
    assert "local_sources" in io.asked
    assert not any(i.startswith("SQL repo path") or i == "SQL_folders" for i in io.asked)
    bronze_values = [c.value for c in io.choices["bronze_layer"]]
    assert bronze_values == ["bronze", "gold", "silver", "staging", "__manual__"]
    assert [c.value for c in io.choices["no_layer"]] == ["staging"]
    assert {layer: rule.schemas for layer, rule in config.layers.items()} == {
        "bronze": ["bronze"],
        "silver": ["silver"],
        "gold": ["gold"],
    }
    assert config.include_schemas == ["bronze", "silver", "gold"]  # staging unchecked -> out
    assert sorted(config.repos) == ["live_dev"]
    assert sorted(config.live_sources) == ["dev"]

    # a re-run pre-checks what was saved
    again = ScriptedIO()
    rerun = wizard.run_setup(config_path, again)
    assert rerun is not None
    for layer in ("bronze", "silver", "gold"):
        checked = [c.value for c in again.choices[f"{layer}_layer"] if c.checked]
        assert checked == [layer]
    assert [c.value for c in again.choices["no_layer"] if c.checked] == []
    assert rerun.include_schemas == ["bronze", "silver", "gold"]


def test_live_only_config_advanced_asks_schemas_to_drop(tmp_path: Path):
    config_path = make_live_only_estate(tmp_path)
    # "csv" is the id of the comma-separated "Schemas to DROP" prompt
    io = ScriptedIO({"advanced": True, "gold_layer": ["gold", "staging"], "csv": "staging"})
    config = wizard.run_setup(config_path, io)
    assert config is not None
    assert io.asked.count("csv") == 1
    assert config.ignore_schemas == ["staging"]
    assert config.include_schemas == ["gold", "staging"]
    # the folder-layer step stays tied to a local sql repo
    assert "layer_paths" not in io.asked


def test_discovery_mode_power_bi_only_asks_no_layer_questions(tmp_path: Path):
    # Nothing on disk to scan, Power BI only: unchanged, no layer questions,
    # the saved layer settings are carried through.
    config_path = tmp_path / "coop-data-doc.yml"
    config_path.write_text(
        render_config_yaml(
            project_name="PBI",
            repos={"powerbi": {"path": "./pbi-repo", "include": ["**/*.tmdl"], "exclude": []}},
            mappings=[],
            layers={"gold": {"schemas": ["mart"], "paths": []}},
            include_schemas=["mart"],
            ignore_schemas=["tmp"],
        ),
        encoding="utf-8",
        newline="\n",
    )
    for mode in ("powerbi", "none"):
        io = ScriptedIO({"local_sources": mode, "advanced": True})
        wizard.run_setup(config_path, io)  # pbi-repo not on disk: saved, not runnable
        assert not LAYER_PROMPTS & set(io.asked)
        assert not any(i.endswith("_layer") for i in io.asked)
        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        assert saved["layers"] == {"gold": {"schemas": ["mart"], "paths": []}}
        assert saved["include_schemas"] == ["mart"]
        assert saved["ignore_schemas"] == ["tmp"]


def test_live_only_rerun_with_defaults_round_trips_the_config(tmp_path: Path):
    (tmp_path / "Dependencies.json").write_text('{"version": 1, "dependencies": []}\n', encoding="utf-8")
    config_path = make_live_only_estate(
        tmp_path,
        layers={"bronze": {"schemas": ["bronze"], "paths": []}, "gold": {"schemas": ["gold"], "paths": []}},
        include_schemas=["bronze", "gold", "silver"],  # silver: included without a layer
        ignore_schemas=["staging"],
        coverage={"live_dev": {"state": "partial", "scope": "dev database"}},
        catalog_dependencies=["./Dependencies.json"],
        mappings=[("gold", "Sales Model")],
    )
    # The first save normalizes the hand-written file (default branding, auth);
    # every saved setting a re-run is about must come through it unchanged.
    io = ScriptedIO()
    config = wizard.run_setup(config_path, io)
    assert config is not None
    assert LAYER_PROMPTS <= set(io.asked)
    assert {layer: rule.schemas for layer, rule in config.layers.items()} == {
        "bronze": ["bronze"],
        "gold": ["gold"],
    }
    assert config.include_schemas == ["bronze", "gold", "silver"]
    assert config.ignore_schemas == ["staging"]
    assert sorted(config.repos) == ["live_dev"]
    assert config.repos["live_dev"].path == "./live_dev"
    assert sorted(config.live_sources) == ["dev"]
    assert config.live_sources["dev"].database == "devdb"
    assert config.coverage["live_dev"].state == "partial"
    assert config.catalog_dependencies == ["./Dependencies.json"]
    assert [(m.schema_name, m.model) for m in config.schema_mappings] == [("gold", "Sales Model")]
    # ...and answering every prefilled default again writes the same YAML, byte for byte
    before = config_path.read_bytes()
    for advanced in (False, True):
        io = ScriptedIO({"advanced": advanced})
        wizard.run_setup(config_path, io)
        assert LAYER_PROMPTS <= set(io.asked)
        assert ("csv" in io.asked) is advanced  # schemas to drop: advanced only
        after = config_path.read_bytes()
        assert yaml.safe_load(after) == yaml.safe_load(before)
        assert after == before
        assert b"\r\n" not in after


def test_live_only_layers_over_the_jsonl_transport(tmp_path: Path):
    # `setup --transport jsonl` drives the same run_setup through JsonlWizardIO.
    import io as _io
    import json

    config_path = make_live_only_estate(tmp_path)
    answers = [
        ("project_name", ""),
        ("local_sources", "none"),
        ("output_dir", ""),
        ("advanced", False),
        ("bronze_layer", ["bronze"]),
        ("silver_layer", []),
        ("gold_layer", ["gold"]),
        ("no_layer", []),
    ]
    stdin = _io.StringIO("".join(json.dumps({"id": i, "answer": a}) + "\n" for i, a in answers))
    stdout = _io.StringIO()
    config = wizard.run_setup(config_path, wizard_io.JsonlWizardIO(stdin, stdout))
    assert config is not None
    prompts = [json.loads(line) for line in stdout.getvalue().splitlines()]
    asked = [p["id"] for p in prompts if p.get("type") not in ("hello", "notice", "progress")]
    assert asked == [i for i, _ in answers]
    assert {layer: rule.schemas for layer, rule in config.layers.items()} == {
        "bronze": ["bronze"],
        "gold": ["gold"],
    }
    assert config.include_schemas == ["bronze", "gold"]


# --- round 2: live SQL + local Power BI, scans, notices, saved schemas ---

PBI_PATH_ID = "Power BI repo path — the folder with your semantic models and reports_path"
SQL_PATH_ID = "SQL repo path — the folder with your procs, tables, views_path"


def write_pbi_model(pbi: Path, model: str, table: str, schema: str) -> None:
    """A minimal TMDL model whose one table reads ``schema.table`` over M."""
    defn = pbi / f"{model}.SemanticModel" / "definition"
    (defn / "tables").mkdir(parents=True)
    (defn / "model.tmdl").write_text("model Model\n\tculture: en-US\n", encoding="utf-8")
    (defn / "tables" / f"{table}.tmdl").write_text(
        f"table {table}\n"
        "\tcolumn id\n"
        "\t\tdataType: int64\n"
        f"\tpartition {table} = m\n"
        "\t\tmode: import\n"
        "\t\tsource =\n"
        "\t\t\t\tlet\n"
        '\t\t\t\t    Source = Sql.Database("srv", "wh"),\n'
        f'\t\t\t\t    d = Source{{[Schema="{schema}",Item="{table}"]}}[Data]\n'
        "\t\t\t\tin\n"
        "\t\t\t\t    d\n",
        encoding="utf-8",
    )


def make_live_sql_with_local_pbi(tmp_path: Path) -> Path:
    """Live snapshot SQL + a local on-disk Power BI repo. The models read their
    views from schema ``dbo``, where nothing lives, so each needs a mapping:
    Sales's view is in a COMMON schema, Finance's in a schema named like the
    model, and Ops's view name exists in two schemas (a pick, or typed)."""
    config_path = make_live_only_estate(tmp_path)
    views = tmp_path / "live_dev" / "Views"
    for schema, name in (
        ("common", "v_sales"),
        ("finance", "v_budget"),
        ("common", "v_status"),
        ("ops", "v_status"),
    ):
        (views / f"{schema}.{name}.sql").write_text(
            f"CREATE VIEW {schema}.{name} AS SELECT 1 AS id;\n", encoding="utf-8"
        )
    pbi = tmp_path / "pbi-repo"
    write_pbi_model(pbi, "Sales", "v_sales", "dbo")
    write_pbi_model(pbi, "Finance", "v_budget", "dbo")
    write_pbi_model(pbi, "Ops", "v_status", "dbo")
    return config_path


def live_pbi_answers(**extra) -> dict:
    answers = {
        "local_sources": "powerbi",
        PBI_PATH_ID: "./pbi-repo",
        "Power BI_folders": lambda choices: [c.value for c in choices],
        "bronze_layer": [],
        "silver_layer": [],
        "gold_layer": ["common", "finance", "ops"],
        "no_layer": [],
    }
    answers.update(extra)
    return answers


def test_live_sql_with_local_power_bi_proposes_common_and_model_named_schemas(tmp_path: Path):
    # Power BI models taking their views from a common schema, or from a schema
    # matching the model's own name, get a "map X -> schema" proposal when the
    # SQL comes from a live snapshot; "Type a schema name myself" still works.
    config_path = make_live_sql_with_local_pbi(tmp_path)
    io = ScriptedIO(live_pbi_answers(map_Ops="__manual__", manual_schema="ops"))
    config = wizard.run_setup(config_path, io)
    assert config is not None
    assert "map_Sales_to_common" in io.asked
    assert "map_Finance_to_finance" in io.asked
    assert "map_Ops" in io.asked and "manual_schema" in io.asked
    assert "add_mapping" not in io.asked  # proposed from the scan, nothing typed blind
    assert sorted((m.schema_name, m.model) for m in config.schema_mappings) == [
        ("common", "Sales"),
        ("finance", "Finance"),
        ("ops", "Ops"),
    ]
    assert sorted(config.repos) == ["live_dev", "powerbi"]

    # a re-run keeps the saved mappings (keep_mappings) and proposes nothing new
    again = ScriptedIO()  # every prefilled default
    rerun = wizard.run_setup(config_path, again)
    assert rerun is not None
    assert "keep_mappings" in again.asked
    assert not [i for i in again.asked if i.startswith("map_")]
    assert sorted((m.schema_name, m.model) for m in rerun.schema_mappings) == [
        ("common", "Sales"),
        ("finance", "Finance"),
        ("ops", "Ops"),
    ]


def test_live_sql_with_uncloned_power_bi_falls_back_to_typed_mappings(tmp_path: Path):
    # Power BI repo configured but not on disk: no proposal is possible, so the
    # manual view-schema -> model prompt is asked (and its answer written).
    config_path = make_live_only_estate(tmp_path)
    answers = iter([True, False])
    io = ScriptedIO(
        {
            "local_sources": "powerbi",
            PBI_PATH_ID: "./pbi-repo",
            "gold_layer": ["gold"],
            "mapping_schema": "gold",
            "mapping_model": "Sales",
        }
    )
    real_confirm = io.confirm

    def confirm(prompt_id, message, default=False):
        if prompt_id == "add_mapping":
            io.asked.append(prompt_id)
            return next(answers)
        return real_confirm(prompt_id, message, default)

    io.confirm = confirm
    wizard.run_setup(config_path, io)  # pbi-repo not on disk: saved, not runnable
    assert io.asked.count("add_mapping") == 2
    assert not [i for i in io.asked if i.startswith("map_")]
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["schema_mappings"] == [{"schema": "gold", "model": "Sales"}]


def test_live_repo_on_disk_is_scanned_when_power_bi_repo_is_not_cloned(tmp_path: Path):
    config_path = make_live_only_estate(tmp_path)
    io = ScriptedIO(
        {
            "local_sources": "powerbi",
            PBI_PATH_ID: "./pbi-repo",
            "gold_layer": ["gold"],
            "add_mapping": False,
        }
    )
    wizard.run_setup(config_path, io)  # pbi-repo not on disk: saved, not runnable
    assert LAYER_PROMPTS <= set(io.asked)
    assert [c.value for c in io.choices["bronze_layer"]][:-1] == ["bronze", "gold", "silver", "staging"]
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["include_schemas"] == ["gold"]


def test_live_only_failed_scan_keeps_saved_settings_without_typed_prompts(tmp_path: Path, monkeypatch):
    from coop_data_doc import cli

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    config_path = make_live_only_estate(
        tmp_path,
        layers={"gold": {"schemas": ["gold"], "paths": []}},
        include_schemas=["gold"],
        ignore_schemas=["staging"],
    )
    monkeypatch.setattr(cli, "build_graph", boom)
    io = ScriptedIO({"advanced": True})
    config = wizard.run_setup(config_path, io)
    assert config is not None
    assert not LAYER_PROMPTS & set(io.asked) and "csv" not in io.asked
    failed = [n for n in io.notices if "could not scan" in n]
    assert len(failed) == 1 and "boom" in failed[0]
    assert "typed prompts" not in failed[0]
    assert "keeping the saved layer and schema settings" in failed[0]
    assert config.layers["gold"].schemas == ["gold"]
    assert (config.include_schemas, config.ignore_schemas) == (["gold"], ["staging"])


def test_live_only_repo_not_on_disk_keeps_saved_settings(tmp_path: Path):
    import shutil

    config_path = make_live_only_estate(
        tmp_path, layers={"gold": {"schemas": ["gold"], "paths": []}}, include_schemas=["gold"]
    )
    shutil.rmtree(tmp_path / "live_dev")
    io = ScriptedIO({"advanced": True})
    wizard.run_setup(config_path, io)  # live_dev not on disk: saved, not runnable
    assert not LAYER_PROMPTS & set(io.asked)
    assert not any("typed prompts" in n for n in io.notices)
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["layers"] == {"gold": {"schemas": ["gold"], "paths": []}}
    assert saved["include_schemas"] == ["gold"]


def test_rerun_keeps_a_saved_unlayered_schema_the_scan_no_longer_finds(tmp_path: Path):
    # "archive" is included without a layer and is not in today's snapshot: it
    # is offered checked in the no-layer list, so a default re-run keeps it.
    config_path = make_live_only_estate(
        tmp_path,
        layers={"bronze": {"schemas": ["bronze"], "paths": []}},
        include_schemas=["bronze", "archive"],
    )
    io = ScriptedIO()
    config = wizard.run_setup(config_path, io)
    assert config is not None
    offered = {c.value: c.checked for c in io.choices["no_layer"]}
    assert offered == {"gold": False, "silver": False, "staging": False, "archive": True}
    assert config.include_schemas == ["bronze", "archive"]


def test_live_only_empty_layer_selection_is_re_asked_over_jsonl(tmp_path: Path):
    # Same as a local sql repo: an empty total selection re-asks the layers.
    import io as _io
    import json

    config_path = make_live_only_estate(tmp_path)
    empty_round = [("bronze_layer", []), ("silver_layer", []), ("gold_layer", []), ("no_layer", [])]
    answers = [
        ("project_name", ""),
        ("local_sources", "none"),
        ("output_dir", ""),
        ("advanced", False),
        *empty_round,
        ("bronze_layer", ["bronze"]),
        ("silver_layer", []),
        ("gold_layer", []),
        ("no_layer", []),
    ]
    stdin = _io.StringIO("".join(json.dumps({"id": i, "answer": a}) + "\n" for i, a in answers))
    stdout = _io.StringIO()
    config = wizard.run_setup(config_path, wizard_io.JsonlWizardIO(stdin, stdout))
    assert config is not None
    prompts = [json.loads(line) for line in stdout.getvalue().splitlines()]
    asked = [p["id"] for p in prompts if p.get("type") not in ("hello", "notice", "progress")]
    assert asked == [i for i, _ in answers]
    assert config.include_schemas == ["bronze"]


def test_power_bi_only_on_disk_scan_asks_no_layer_questions(tmp_path: Path):
    # A real scan of an on-disk Power BI repo finds no SQL schemas: no layer,
    # drop or mapping questions; the saved layer settings are carried through.
    write_pbi_model(tmp_path / "pbi-repo", "Sales", "v_sales", "dbo")
    config_path = tmp_path / "coop-data-doc.yml"
    config_path.write_text(
        render_config_yaml(
            project_name="PBI",
            repos={"powerbi": {"path": "./pbi-repo", "include": ["**/*.tmdl"], "exclude": []}},
            mappings=[],
            layers={"gold": {"schemas": ["mart"], "paths": []}},
            include_schemas=["mart"],
            ignore_schemas=["tmp"],
        ),
        encoding="utf-8",
        newline="\n",
    )
    io = ScriptedIO(
        {
            "local_sources": "powerbi",
            "advanced": True,
            "Power BI_folders": lambda choices: [c.value for c in choices],
        }
    )
    config = wizard.run_setup(config_path, io)
    assert config is not None
    assert any("Scanning your repos" in n for n in io.notices)  # the scan really ran
    assert not any("could not scan" in n for n in io.notices)
    assert not LAYER_PROMPTS & set(io.asked)
    assert not {"csv", "keep_mappings", "add_mapping"} & set(io.asked)
    assert config.layers["gold"].schemas == ["mart"]
    assert (config.include_schemas, config.ignore_schemas) == (["mart"], ["tmp"])


def make_sql_live_snapshot_estate(tmp_path: Path) -> Path:
    """The estate coop sets up for a live dev warehouse: the live source's snapshot
    folder IS the `sql` repo, beside a `powerbi` repo."""
    (tmp_path / "sql" / "Views").mkdir(parents=True)
    (tmp_path / "sql" / "Views" / "gold.v_orders.sql").write_text(
        "CREATE VIEW gold.v_orders AS SELECT 1 AS id;\n", encoding="utf-8"
    )
    (tmp_path / "pbi").mkdir()
    config_path = tmp_path / "coop-data-doc.yml"
    config_path.write_text(
        render_config_yaml(
            project_name="Live Sql",
            repos={
                "sql": {"path": "./sql", "include": ["**/*.sql"], "exclude": []},
                "powerbi": {"path": "./pbi", "include": ["**/*.tmdl"], "exclude": []},
            },
            mappings=[],
            layers={},
            output_dir="./docs",
            site_dir="./site",
            live_sources={
                "dev": {"server": "host.example", "database": "devdb", "repo": "sql", "environment": "dev"}
            },
        ),
        encoding="utf-8",
        newline="\n",
    )
    return config_path


@pytest.mark.parametrize(("mode", "repos"), [("powerbi", ["powerbi", "sql"]), ("none", ["sql"])])
def test_a_live_sources_sql_repo_survives_a_setup_that_names_no_local_sql(
    tmp_path: Path, mode: str, repos: list[str]
):
    # "Power BI only" (or discovery mode) on a live-snapshot estate: the `sql` repo is
    # the live source's snapshot folder. Dropping it left live_sources.dev.repo naming
    # a repo that was gone, and the config it wrote could not load.
    config_path = make_sql_live_snapshot_estate(tmp_path)
    io = ScriptedIO({"local_sources": mode, "gold_layer": ["gold"]})
    config = wizard.run_setup(config_path, io)
    assert config is not None, io.notices
    assert not any("Saved, but not runnable" in n for n in io.notices)
    assert sorted(config.repos) == repos  # the plain powerbi repo IS dropped in discovery mode
    assert config.repos["sql"].path == "./sql"
    assert config.live_sources["dev"].repo == "sql"
    # and what is on disk loads on its own
    assert Config.load(config_path).live_sources["dev"].repo == "sql"


def test_an_sql_repo_nothing_depends_on_is_still_dropped_when_no_sql_is_chosen(tmp_path: Path):
    # The old behavior for a plain local sql repo: choosing Power BI only removes it.
    config_path = tmp_path / "coop-data-doc.yml"
    (tmp_path / "pbi").mkdir()
    config_path.write_text(
        render_config_yaml(
            project_name="Plain",
            repos={
                "sql": {"path": "./sql-repo", "include": ["**/*.sql"], "exclude": []},
                "powerbi": {"path": "./pbi", "include": ["**/*.tmdl"], "exclude": []},
            },
            mappings=[],
            layers={},
        ),
        encoding="utf-8",
        newline="\n",
    )
    config = wizard.run_setup(config_path, ScriptedIO({"local_sources": "powerbi"}))
    assert config is not None
    assert sorted(config.repos) == ["powerbi"]


def test_a_live_dev_sql_repo_is_the_sql_source_and_is_never_asked_about(tmp_path: Path):
    # The live dev database is the SQL source: setup does not offer "SQL" as a local
    # folder, reads the snapshot's schemas for the layer step, and keeps the repo.
    config_path = make_sql_live_snapshot_estate(tmp_path)
    io = ScriptedIO({"gold_layer": ["gold"]})
    config = wizard.run_setup(config_path, io)
    assert config is not None, io.notices
    assert [c.value for c in io.choices_for_select["local_sources"]] == ["powerbi", "none"]
    assert not any(i.startswith("SQL repo path") for i in io.asked)
    assert {"bronze_layer", "silver_layer", "gold_layer"} <= set(io.asked)
    assert "gold" in [c.value for c in io.choices["gold_layer"]]
    assert config.layers["gold"].schemas == ["gold"]
    assert config.repos["sql"].path == "./sql" and config.live_sources["dev"].repo == "sql"
    assert sorted(config.repos) == ["powerbi", "sql"]

    # a rerun on every default asks nothing new and writes the same bytes (LF only)
    first = config_path.read_bytes()
    again = ScriptedIO()
    assert wizard.run_setup(config_path, again) is not None, again.notices
    assert b"\r" not in first and config_path.read_bytes() == first


@pytest.mark.parametrize("bad", ["./sql", "./sql/docs", "."])
def test_an_output_folder_overlapping_a_kept_live_repo_is_re_asked(tmp_path: Path, bad: str):
    # The live `sql` repo's path is never asked in this run, so the user may not
    # have it in mind: an output folder inside, equal to or holding it used to be
    # saved as-is and the config then refused to load ("Saved, but not runnable").
    config_path = make_sql_live_snapshot_estate(tmp_path)
    io = ScriptedIO({"local_sources": "none", "output_dir": iter([bad, "./docs"]), "gold_layer": ["gold"]})
    config = wizard.run_setup(config_path, io)
    assert config is not None, io.notices
    assert io.asked.count("output_dir") == 2
    assert config.output.dir == "./docs" and Config.load(config_path).output.dir == "./docs"
    rejected = [n for n in io.notices if "can't be inside - or contain - a source repo" in n]
    assert len(rejected) == 1 and "repo 'sql'" in rejected[0]
    assert not any("Saved, but not runnable" in n for n in io.notices)


def test_a_markdown_folder_whose_sibling_site_is_inside_it_asks_for_the_site_folder(tmp_path: Path):
    # output_dir '.' (repos beside the config, so it overlaps none): the unasked
    # sibling site folder './.-site' is INSIDE it, and the non-advanced fallback
    # retried that same sibling forever. Now it asks once, with a usable hint.
    (tmp_path / "proj").mkdir()
    (tmp_path / "sql-repo" / "Views").mkdir(parents=True)
    (tmp_path / "sql-repo" / "Views" / "gold.v.sql").write_text(
        "CREATE VIEW gold.v AS SELECT 1 AS id;\n", encoding="utf-8"
    )
    config_path = tmp_path / "proj" / "coop-data-doc.yml"
    config_path.write_text(
        render_config_yaml(
            project_name="Dot",
            repos={"sql": {"path": "../sql-repo", "include": ["**/*.sql"], "exclude": []}},
            mappings=[],
            layers={},
        ),
        encoding="utf-8",
        newline="\n",
    )
    io = ScriptedIO(
        {
            "local_sources": "sql",
            "output_dir": ".",
            "site_dir": "../proj-site",
            "SQL_folders": lambda choices: [c.value for c in choices],
            "gold_layer": ["gold"],
        }
    )
    config = wizard.run_setup(config_path, io)
    assert config is not None, io.notices
    assert "advanced" in io.asked and io.asked.count("site_dir") == 1
    assert config.output.site_dir == "../proj-site"
    hint = [n for n in io.notices if "The HTML site folder can't be the same as" in n]
    assert len(hint) == 1 and "'../data-docs-site'" in hint[0] and "'.-site'" not in hint[0]


def test_a_rejected_output_folder_is_not_offered_the_fallback_that_overlaps_too(tmp_path: Path):
    # The kept live `sql` repo is the config's own folder ('.'), so './data-docs'
    # is inside it: the hint and the re-asked default used to name exactly that.
    config_path = make_sql_live_snapshot_estate(tmp_path)
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    saved["repos"]["sql"]["path"] = "."
    saved["output"] = {"dir": "../docs", "site_dir": "../docs-site"}
    config_path.write_text(yaml.safe_dump(saved), encoding="utf-8", newline="\n")
    defaults: list[str] = []

    class DefaultRecordingIO(ScriptedIO):
        def text(self, prompt_id, message, default=""):
            if prompt_id == "output_dir":
                defaults.append(default)
            return super().text(prompt_id, message, default)

    io = DefaultRecordingIO(
        {"local_sources": "none", "output_dir": iter(["./data-docs", "../out"]), "gold_layer": ["gold"]}
    )
    config = wizard.run_setup(config_path, io)
    assert config is not None, io.notices
    assert io.asked.count("output_dir") == 2 and defaults == ["../docs", "../data-docs"]
    rejected = [n for n in io.notices if "can't be inside - or contain - a source repo" in n]
    assert len(rejected) == 1 and "like '../data-docs'" in rejected[0] and "'./data-docs'" not in rejected[0]
    assert config.output.dir == "../out"


def test_a_site_folder_overlapping_a_kept_live_repo_is_re_asked(tmp_path: Path):
    # Advanced mode asks for the site folder: one inside the kept live `sql` repo
    # (whose path was never asked in this run) is rejected and asked again.
    config_path = make_sql_live_snapshot_estate(tmp_path)
    io = ScriptedIO(
        {
            "local_sources": "none",
            "advanced": True,
            "site_dir": iter(["./sql", "../site"]),
            "gold_layer": ["gold"],
        }
    )
    config = wizard.run_setup(config_path, io)
    assert config is not None, io.notices
    assert io.asked.count("site_dir") == 2
    rejected = [
        n for n in io.notices if "The HTML site folder can't be inside - or contain - a source repo" in n
    ]
    assert len(rejected) == 1 and "repo 'sql'" in rejected[0] and "like './docs-site'" in rejected[0]
    assert not any("The HTML site folder can't be the same as" in n for n in io.notices)
    assert config.output.site_dir == "../site" and Config.load(config_path).output.site_dir == "../site"
    assert not any("Saved, but not runnable" in n for n in io.notices)


def test_an_unasked_sibling_site_folder_overlapping_a_repo_asks_with_a_usable_hint(tmp_path: Path):
    # Not advanced, so the site folder is the markdown folder's unasked sibling:
    # when that sibling IS a source repo it is refused, asked once, and the hint
    # names a folder beside the repos rather than the sibling again.
    (tmp_path / "proj").mkdir()
    (tmp_path / "wh-site" / "Views").mkdir(parents=True)
    (tmp_path / "wh-site" / "Views" / "gold.v.sql").write_text(
        "CREATE VIEW gold.v AS SELECT 1 AS id;\n", encoding="utf-8"
    )
    io = ScriptedIO(
        {
            "local_sources": "sql",
            SQL_PATH_ID: "../wh-site",
            "output_dir": "../wh",
            "site_dir": "../proj-site",
            "SQL_folders": lambda choices: [c.value for c in choices],
            "gold_layer": ["gold"],
        }
    )
    config = wizard.run_setup(tmp_path / "proj" / "coop-data-doc.yml", io)
    assert config is not None, io.notices
    assert "advanced" in io.asked and io.asked.count("site_dir") == 1
    assert config.output.site_dir == "../proj-site"
    rejected = [
        n for n in io.notices if "The HTML site folder can't be inside - or contain - a source repo" in n
    ]
    assert len(rejected) == 1 and "repo 'sql'" in rejected[0]
    assert "'../data-docs-site'" in rejected[0] and "'../wh-site'" not in rejected[0]


def test_two_live_sources_with_one_snapshot_on_disk_still_promise_the_layer_step(tmp_path: Path):
    # Only the warehouse has been snapshotted: the dry run scans it and the layer
    # step runs, so the notice must say so (it said "Once snapshot has written
    # it"), and with two snapshot repos the pronoun is plural.
    import shutil

    config_path = make_live_snapshot_repos(tmp_path, {"wh": "sql", "lh": "powerbi"})
    io = ScriptedIO({"gold_layer": ["sql_s"]})
    assert wizard.run_setup(config_path, io) is not None, io.notices
    live = [n for n in io.notices if "SQL comes from the live dev database" in n]
    assert len(live) == 1 and "The schemas they hold are offered in the layer step below." in live[0]
    assert "it holds" not in live[0]

    shutil.rmtree(tmp_path / "powerbi")  # the lakehouse: no snapshot yet
    io = ScriptedIO({"gold_layer": ["sql_s"]})
    wizard.run_setup(config_path, io)  # powerbi not on disk: saved, not runnable
    assert {"bronze_layer", "silver_layer", "gold_layer"} <= set(io.asked)
    live = [n for n in io.notices if "SQL comes from the live dev database" in n]
    assert len(live) == 1 and "The schemas they hold are offered in the layer step below." in live[0]
    assert "Once `coop-data-doc snapshot`" not in live[0]

    shutil.rmtree(tmp_path / "sql")  # neither snapshot taken
    io = ScriptedIO()
    wizard.run_setup(config_path, io)
    assert not LAYER_PROMPTS & set(io.asked)
    live = [n for n in io.notices if "SQL comes from the live dev database" in n]
    assert len(live) == 1 and "written them, the schemas they hold are offered" in live[0]
    assert "layer step below" not in live[0] and " it" not in live[0].split("asked about.")[1]


def test_live_sql_notices_name_what_is_still_awaited(tmp_path: Path):
    # With a snapshot on disk the layer step is promised; without one it is not
    # (there is no layer step to show), and discovery mode awaits Power BI only.
    import shutil

    config_path = make_sql_live_snapshot_estate(tmp_path)
    io = ScriptedIO({"local_sources": "none", "gold_layer": ["gold"]})
    assert wizard.run_setup(config_path, io) is not None, io.notices
    assert {"bronze_layer", "silver_layer", "gold_layer"} <= set(io.asked)
    assert any("offered in the layer step below" in n for n in io.notices)
    assert any("rerun setup when Power BI code becomes available" in n for n in io.notices)
    assert not any("SQL or Power BI code" in n for n in io.notices)

    shutil.rmtree(tmp_path / "sql")  # no snapshot taken yet
    io = ScriptedIO({"local_sources": "none"})
    wizard.run_setup(config_path, io)  # sql not on disk: saved, not runnable
    assert not LAYER_PROMPTS & set(io.asked)
    assert not any("layer step below" in n for n in io.notices)
    assert any("Once `coop-data-doc snapshot` has written it" in n for n in io.notices)


def test_a_live_dev_sql_repo_with_no_power_bi_repo_defaults_to_discovery_mode(tmp_path: Path):
    config_path = make_sql_live_snapshot_estate(tmp_path)
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    del saved["repos"]["powerbi"]
    config_path.write_text(yaml.safe_dump(saved), encoding="utf-8", newline="\n")
    io = ScriptedIO({"gold_layer": ["gold"]})
    config = wizard.run_setup(config_path, io)
    assert config is not None, io.notices
    assert [c.value for c in io.choices_for_select["local_sources"]] == ["none", "powerbi"]
    assert sorted(config.repos) == ["sql"] and config.live_sources["dev"].repo == "sql"


def make_live_snapshot_repos(tmp_path: Path, live_repos: dict[str, str], **repos: str) -> Path:
    """An estate whose live sources snapshot into the repos ``live_repos`` names
    (``{live source name: repo key}``); every repo holds one SQL view in a schema
    named after it, and the rest of ``repos`` are plain local folders."""
    all_repos = {**repos, **{repo: f"./{repo}" for repo in live_repos.values()}}
    for key, path in all_repos.items():
        (tmp_path / path / "Views").mkdir(parents=True)
        (tmp_path / path / "Views" / f"{key}_s.v.sql").write_text(
            f"CREATE VIEW {key}_s.v AS SELECT 1 AS id;\n", encoding="utf-8"
        )
    config_path = tmp_path / "coop-data-doc.yml"
    config_path.write_text(
        render_config_yaml(
            project_name="Live Repos",
            repos={
                key: {"path": path, "include": ["**/*.sql"], "exclude": []} for key, path in all_repos.items()
            },
            mappings=[],
            layers={},
            live_sources={
                name: {"server": "host.example", "database": name, "repo": repo, "environment": "dev"}
                for name, repo in live_repos.items()
            },
        ),
        encoding="utf-8",
        newline="\n",
    )
    return config_path


def test_a_live_sources_powerbi_repo_is_never_offered_as_a_local_source(tmp_path: Path):
    # A live source may snapshot into a repo called `powerbi`. Offered as the local
    # Power BI folder, a default run looped on its folder pick (nothing pre-checked
    # over a snapshot's Tables/Views), and a typed Power BI folder repointed the
    # snapshot repo while the live source still named it.
    config_path = make_live_snapshot_repos(tmp_path, {"dev": "powerbi"}, sql="./sql-repo")
    (tmp_path / "real-pbi").mkdir()
    io = ScriptedIO(
        {
            PBI_PATH_ID: "./real-pbi",
            "Power BI_folders": lambda choices: [c.value for c in choices],
            "SQL_folders": lambda choices: [c.value for c in choices],
            "gold_layer": ["sql_s", "powerbi_s"],
        }
    )
    config = wizard.run_setup(config_path, io)
    assert config is not None, io.notices
    assert [c.value for c in io.choices_for_select["local_sources"]] == ["sql", "none"]
    assert not any(i.startswith("Power BI") for i in io.asked)
    assert "powerbi_s" in [c.value for c in io.choices["gold_layer"]]  # the snapshot was scanned
    assert config.repos["powerbi"].path == "./powerbi" and config.live_sources["dev"].repo == "powerbi"
    assert sorted(config.repos) == ["powerbi", "sql"]
    assert "coverage_powerbi" not in io.asked

    # discovery mode keeps the snapshot repo, and a default rerun stays in it
    io = ScriptedIO({"local_sources": "none"})
    config = wizard.run_setup(config_path, io)
    assert config is not None and sorted(config.repos) == ["powerbi"], io.notices
    again = ScriptedIO()
    assert wizard.run_setup(config_path, again) is not None, again.notices
    assert again.choices_for_select["local_sources"][0].value == "none"
    assert not any(i.startswith("Power BI") for i in again.asked)


def test_two_live_sources_dry_run_folds_a_cross_database_reference_before_the_layer_step(tmp_path: Path):
    # A view in one live database reading `lhdb.dbo.orders` from the other: the
    # dry-run scan must know the live sources, or the `lhdb.dbo` stub is offered
    # as a schema to layer (a real build folds it into the lakehouse table).
    config_path = make_live_snapshot_repos(tmp_path, {"wh": "sql", "lh": "powerbi"})
    (tmp_path / "powerbi" / "Tables").mkdir()
    (tmp_path / "powerbi" / "Tables" / "dbo.orders.sql").write_text(
        "CREATE TABLE dbo.orders (id INT);\n", encoding="utf-8"
    )
    (tmp_path / "sql" / "Views" / "gold.v_orders.sql").write_text(
        "CREATE VIEW gold.v_orders AS SELECT id FROM lh.dbo.orders;\n", encoding="utf-8"
    )
    io = ScriptedIO({"gold_layer": ["gold"]})
    assert wizard.run_setup(config_path, io) is not None, io.notices
    assert [c.value for c in io.choices["bronze_layer"]][:-1] == ["dbo", "gold", "powerbi_s", "sql_s"]


def test_two_live_sources_owning_sql_and_powerbi_leave_only_discovery_mode(tmp_path: Path):
    config_path = make_live_snapshot_repos(tmp_path, {"wh": "sql", "lh": "powerbi"})
    io = ScriptedIO({"gold_layer": ["powerbi_s", "sql_s"]})
    config = wizard.run_setup(config_path, io)
    assert config is not None, io.notices
    assert [c.value for c in io.choices_for_select["local_sources"]] == ["none"]
    assert not any(i.startswith(("SQL", "Power BI")) for i in io.asked)
    assert [c.value for c in io.choices["gold_layer"]][:-1] == ["powerbi_s", "sql_s"]
    assert sorted(config.repos) == ["powerbi", "sql"]
    assert {name: live.repo for name, live in config.live_sources.items()} == {"wh": "sql", "lh": "powerbi"}
    assert config.include_schemas == ["powerbi_s", "sql_s"]

    first = config_path.read_bytes()
    again = ScriptedIO()
    assert wizard.run_setup(config_path, again) is not None, again.notices
    assert b"\r" not in first and config_path.read_bytes() == first


def test_two_live_sources_over_jsonl_offer_discovery_mode_only(tmp_path: Path):
    import io as _io
    import json

    config_path = make_live_snapshot_repos(tmp_path, {"wh": "sql", "lh": "powerbi"})
    answers = [
        ("project_name", ""),
        ("local_sources", "none"),
        ("output_dir", ""),
        ("advanced", False),
        ("bronze_layer", []),
        ("silver_layer", ["sql_s"]),
        ("gold_layer", ["powerbi_s"]),
    ]
    stdin = _io.StringIO("".join(json.dumps({"id": i, "answer": a}) + "\n" for i, a in answers))
    stdout = _io.StringIO()
    config = wizard.run_setup(config_path, wizard_io.JsonlWizardIO(stdin, stdout))
    assert config is not None
    prompts = [json.loads(line) for line in stdout.getvalue().splitlines()]
    asked = [p["id"] for p in prompts if p.get("type") not in ("hello", "notice", "progress")]
    assert asked == [i for i, _ in answers]
    sources = next(p for p in prompts if p.get("id") == "local_sources")
    assert [c["value"] for c in sources["choices"]] == ["none"]
    assert sorted(config.repos) == ["powerbi", "sql"] and sorted(config.live_sources) == ["lh", "wh"]


def test_advanced_setup_on_a_live_sql_estate_asks_drop_schemas_but_not_folder_layers(tmp_path: Path):
    # The drop step follows the schema step (asked from the snapshot); folder
    # layers need a local sql repo, so they are not asked and the saved ones stay.
    config_path = make_sql_live_snapshot_estate(tmp_path)
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    saved["layers"] = {"gold": {"schemas": [], "paths": ["**/Gold/**"]}}
    config_path.write_text(yaml.safe_dump(saved), encoding="utf-8", newline="\n")
    io = ScriptedIO({"local_sources": "none", "advanced": True, "gold_layer": ["gold"], "csv": "staging"})
    config = wizard.run_setup(config_path, io)
    assert config is not None, io.notices
    assert "csv" in io.asked and "layer_paths" not in io.asked
    assert config.ignore_schemas == ["staging"]
    assert (config.layers["gold"].schemas, config.layers["gold"].paths) == (["gold"], ["**/Gold/**"])
