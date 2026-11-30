"""A three-part reference to a database a live source snapshots joins the object
that source documents (cross_database.link). Files only: no database."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coop_data_doc.cli import run_pipeline
from coop_data_doc.config import Config

CONFIG = """\
project_name: Cross database
repos:
  warehouse: {path: ./live/warehouse, include: ["**/*.sql"]}
  lakehouse: {path: ./live/lakehouse, include: ["**/*.sql"]}
live_sources:
  dev_warehouse: {server: wh.example, database: Coop Dev, repo: warehouse, environment: dev}
  dev_lakehouse: {server: lh.example, database: Coop_Dev_LH, repo: lakehouse, environment: dev}
output: {dir: ./data-docs, site_dir: ./data-docs-site}
"""

LH_TABLE = "CREATE TABLE [dbo].[customers] (\n    [customer_id] int NULL\n);\n"
WH_VIEW = "CREATE VIEW sales.v_lh_customers AS SELECT customer_id FROM coop_dev_lh.dbo.customers;\n"


def estate(tmp_path: Path, files: dict[str, str]) -> Config:
    (tmp_path / "coop-data-doc.yml").write_text(CONFIG, encoding="utf-8", newline="\n")
    for folder in ("live/warehouse", "live/lakehouse"):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    return Config.load(tmp_path / "coop-data-doc.yml")


def build(config: Config):
    graph, _, warnings = run_pipeline(config, interactive=False, jobs=1)
    ids = {(n.schema_name, n.name): node_id for node_id, n in graph.nodes.items()}
    flows = {e.flow() for e in graph.edges}
    return graph, ids, flows, warnings


def categories(warnings) -> list[str]:
    return sorted(w.category for w in warnings if w.category.startswith(("cross_", "live_", "catalog_")))


def test_a_warehouse_view_joins_the_lakehouse_table_it_reads(tmp_path: Path):
    deps = {
        "version": 1,
        "dependencies": [
            {
                "object": {"schema": "sales", "name": "v_lh_customers", "type": "view"},
                "references": {"schema": "dbo", "name": "customers", "type": None, "database": "coop_dev_lh"},
            }
        ],
    }
    config = estate(
        tmp_path,
        {
            "live/lakehouse/Tables/dbo.customers.sql": LH_TABLE,
            "live/warehouse/Views/sales.v_lh_customers.sql": WH_VIEW,
            "live/warehouse/Dependencies.json": json.dumps(deps),
        },
    )
    graph, ids, flows, warnings = build(config)

    assert ("coop_dev_lh.dbo", "customers") not in ids  # no placeholder left
    table = ids[("dbo", "customers")]
    assert graph.nodes[table].source_file == "Tables/dbo.customers.sql"
    assert (table, ids[("sales", "v_lh_customers")]) in flows
    # the database's own list names the three-part reference: it counts as linked
    assert categories(warnings) == []


def test_a_database_no_live_source_names_stays_a_placeholder(tmp_path: Path):
    config = estate(
        tmp_path,
        {
            "live/lakehouse/Tables/dbo.customers.sql": LH_TABLE,
            "live/warehouse/Views/sales.v_other.sql": (
                "CREATE VIEW sales.v_other AS SELECT customer_id FROM otherdb.dbo.customers;\n"
            ),
        },
    )
    _, ids, flows, warnings = build(config)
    assert (ids[("otherdb.dbo", "customers")], ids[("sales", "v_other")]) in flows
    assert (ids[("dbo", "customers")], ids[("sales", "v_other")]) not in flows
    assert categories(warnings) == []


def test_an_object_the_live_source_does_not_hold_stays_a_placeholder(tmp_path: Path):
    # dbo.customers exists, but in the Warehouse: the Lakehouse reference is not it
    config = estate(
        tmp_path,
        {
            "live/warehouse/Tables/dbo.customers.sql": LH_TABLE,
            "live/warehouse/Views/sales.v_lh_customers.sql": WH_VIEW,
        },
    )
    _, ids, flows, warnings = build(config)
    assert (ids[("coop_dev_lh.dbo", "customers")], ids[("sales", "v_lh_customers")]) in flows
    assert categories(warnings) == ["cross_database_ambiguous"]


def test_the_same_name_in_both_live_sources_is_reported_and_not_joined(tmp_path: Path):
    config = estate(
        tmp_path,
        {
            "live/lakehouse/Tables/dbo.customers.sql": LH_TABLE,
            "live/warehouse/Tables/dbo.customers.sql": LH_TABLE,
            "live/warehouse/Views/sales.v_lh_customers.sql": WH_VIEW,
        },
    )
    _, ids, _, warnings = build(config)
    assert ("coop_dev_lh.dbo", "customers") in ids
    assert categories(warnings) == ["cross_database_ambiguous", "live_source_name_collision"]
    collision = next(w for w in warnings if w.category == "live_source_name_collision")
    assert "dev_lakehouse, dev_warehouse" in collision.message


def test_a_linked_server_name_is_left_alone(tmp_path: Path):
    config = estate(
        tmp_path,
        {
            "live/lakehouse/Tables/dbo.customers.sql": LH_TABLE,
            "live/warehouse/Views/sales.v_srv.sql": (
                "CREATE VIEW sales.v_srv AS SELECT customer_id FROM srv.coop_dev_lh.dbo.customers;\n"
            ),
        },
    )
    _, ids, _, warnings = build(config)
    assert ("srv.coop_dev_lh.dbo", "customers") in ids
    assert categories(warnings) == []


def test_a_config_without_live_sources_is_untouched(tmp_path: Path):
    config = estate(
        tmp_path,
        {
            "live/lakehouse/Tables/dbo.customers.sql": LH_TABLE,
            "live/warehouse/Views/sales.v_lh_customers.sql": WH_VIEW,
        },
    )
    config.live_sources = {}
    _, ids, _, warnings = build(config)
    assert ("coop_dev_lh.dbo", "customers") in ids
    assert categories(warnings) == []


# --- column lineage through a folded reference (#125) --------------------------------------

WH_STAGING = "CREATE TABLE dbo.staging (customer_id int);\n"
WH_VIEW_DBO = "CREATE VIEW dbo.v_customers AS SELECT customer_id FROM coop_dev_lh.dbo.customers;\n"
WH_LOADER = (
    "CREATE PROCEDURE dbo.load_customers AS\nBEGIN\n"
    "    INSERT INTO coop_dev_lh.dbo.customers (customer_id) SELECT customer_id FROM dbo.staging;\nEND;\n"
)
WH_LOADER_2 = (
    "CREATE PROCEDURE dbo.load_customers_2 AS\nBEGIN\n"
    "    INSERT INTO coop_dev_lh.dbo.customers (customer_id) SELECT customer_id FROM dbo.staging_2;\nEND;\n"
)


def _column_sources(tmp_path: Path, object_name: str, column: str) -> list[str]:
    from click.testing import CliRunner

    from coop_data_doc.cli import cli as main

    result = CliRunner().invoke(
        main,
        ["lineage", object_name, "--column", column, "--config", str(tmp_path / "coop-data-doc.yml")],
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.output)["source_columns"]


def _scan(tmp_path: Path, *extra: str):
    from click.testing import CliRunner

    from coop_data_doc.cli import cli as main

    result = CliRunner().invoke(
        main,
        [
            "scan",
            "--non-interactive",
            "--strict",
            "--jobs",
            "1",
            "--config",
            str(tmp_path / "coop-data-doc.yml"),
            *extra,
        ],
    )
    assert result.exit_code == 0, result.output
    return (tmp_path / "data-docs" / "graph.json").read_bytes()


def test_a_view_over_a_folded_reference_resolves_its_column_to_the_real_table(tmp_path: Path):
    config = estate(
        tmp_path,
        {
            "live/lakehouse/Tables/dbo.customers.sql": LH_TABLE,
            "live/warehouse/Views/dbo.v_customers.sql": WH_VIEW_DBO,
        },
    )
    graph, ids, _flows, warnings = build(config)
    view = graph.nodes[ids[("dbo", "v_customers")]]
    assert view.metadata["column_lineage"] == {"customer_id": ["dbo.customers.customer_id"]}
    assert categories(warnings) == []
    _scan(tmp_path)
    # View only: the trace stops at the real table's column, no "unresolved node".
    assert _column_sources(tmp_path, "dbo.v_customers", "customer_id") == ["dbo.customers.customer_id"]
    assert _column_sources(tmp_path, "dbo.customers", "customer_id") == ["dbo.customers.customer_id"]


def test_a_writer_into_a_folded_reference_keeps_its_column_sources(tmp_path: Path):
    estate(
        tmp_path,
        {
            "live/lakehouse/Tables/dbo.customers.sql": LH_TABLE,
            "live/warehouse/Tables/dbo.staging.sql": WH_STAGING,
            "live/warehouse/Views/dbo.v_customers.sql": WH_VIEW_DBO,
            "live/warehouse/Stored Procedures/dbo.load_customers.sql": WH_LOADER,
        },
    )
    cold = _scan(tmp_path, "--no-parse-cache")
    graph = json.loads(cold)
    proc = graph["nodes"]["stored_proc:dbo.load_customers"]["metadata"]["dml_column_lineage"]
    assert proc == {"gold_table:dbo.customers": {"customer_id": ["dbo.staging.customer_id"]}}, (
        "keyed by the real table"
    )
    assert "gold_table:coop_dev_lh.dbo.customers" not in graph["nodes"]
    # With the writer present the trace reaches the staging column, from the table and through the view.
    assert _column_sources(tmp_path, "dbo.customers", "customer_id") == ["dbo.staging.customer_id"]
    assert _column_sources(tmp_path, "dbo.v_customers", "customer_id") == ["dbo.staging.customer_id"]
    # A warm scan (parse cache replay) is byte-identical to the cold one.
    assert _scan(tmp_path) == cold


def test_two_writers_into_a_folded_reference_are_merged_not_overwritten(tmp_path: Path):
    estate(
        tmp_path,
        {
            "live/lakehouse/Tables/dbo.customers.sql": LH_TABLE,
            "live/warehouse/Tables/dbo.staging.sql": WH_STAGING,
            "live/warehouse/Tables/dbo.staging_2.sql": WH_STAGING.replace("staging", "staging_2"),
            "live/warehouse/Stored Procedures/dbo.load_customers.sql": WH_LOADER,
            "live/warehouse/Stored Procedures/dbo.load_customers_2.sql": WH_LOADER_2,
            # one proc also writes it under its local name: both keys merge into one
            "live/warehouse/Stored Procedures/dbo.load_both.sql": (
                "CREATE PROCEDURE dbo.load_both AS\nBEGIN\n"
                "    INSERT INTO coop_dev_lh.dbo.customers (customer_id) SELECT customer_id FROM dbo.staging;\n"
                "    INSERT INTO dbo.customers (customer_id) SELECT customer_id FROM dbo.staging_2;\nEND;\n"
            ),
        },
    )
    _scan(tmp_path)
    graph = json.loads((tmp_path / "data-docs" / "graph.json").read_bytes())
    both = graph["nodes"]["stored_proc:dbo.load_both"]["metadata"]["dml_column_lineage"]
    assert both == {
        "gold_table:dbo.customers": {"customer_id": ["dbo.staging.customer_id", "dbo.staging_2.customer_id"]}
    }
    assert _column_sources(tmp_path, "dbo.customers", "customer_id") == [
        "dbo.staging.customer_id",
        "dbo.staging_2.customer_id",
    ]


def test_an_ambiguous_or_unknown_database_leaves_the_column_unresolved(tmp_path: Path):
    config = estate(
        tmp_path,
        {
            # the lakehouse database is named by no live source here: the stub stays
            "live/warehouse/Views/dbo.v_other.sql": (
                "CREATE VIEW dbo.v_other AS SELECT customer_id FROM other_db.dbo.customers;\n"
            ),
            # the same name in both live sources: ambiguous, the stub stays
            "live/lakehouse/Tables/dbo.customers.sql": LH_TABLE,
            "live/warehouse/Tables/dbo.customers.sql": LH_TABLE,
            "live/warehouse/Views/dbo.v_customers.sql": WH_VIEW_DBO,
        },
    )
    graph, ids, _flows, warnings = build(config)
    assert "cross_database_ambiguous" in categories(warnings)
    assert graph.nodes[ids[("dbo", "v_other")]].metadata["column_lineage"] == {
        "customer_id": ["other_db.dbo.customers.customer_id"]
    }
    assert graph.nodes[ids[("dbo", "v_customers")]].metadata["column_lineage"] == {
        "customer_id": ["coop_dev_lh.dbo.customers.customer_id"]
    }
    _scan(tmp_path)
    # The stubs stay as placeholder nodes, so each trace stops at the placeholder's
    # own column and never reaches a real table it was not proven to be.
    assert _column_sources(tmp_path, "dbo.v_other", "customer_id") == ["other_db.dbo.customers.customer_id"]
    assert _column_sources(tmp_path, "dbo.v_customers", "customer_id") == [
        "coop_dev_lh.dbo.customers.customer_id"
    ]
    assert _column_sources(tmp_path, "dbo.customers", "customer_id") == ["dbo.customers.customer_id"]


def _drop_lakehouse_source(tmp_path: Path) -> None:
    config = tmp_path / "coop-data-doc.yml"
    text = config.read_text(encoding="utf-8")
    line = "  dev_lakehouse: {server: lh.example, database: Coop_Dev_LH, repo: lakehouse, environment: dev}\n"
    assert line in text
    config.write_text(text.replace(line, ""), encoding="utf-8", newline="\n")


@pytest.mark.parametrize("first_jobs", ["1", "4"])
def test_the_fold_does_not_write_itself_into_the_parse_cache(tmp_path: Path, first_jobs: str):
    """The fold rewrites column metadata after parsing. A warm replay (and a parallel
    cold parse) built nodes that shared that metadata with the parse-cache entries,
    so the rewritten names were saved in the cache under the unchanged file's hash.
    Once the fold no longer applies, a warm scan must still match a cold one."""
    estate(
        tmp_path,
        {
            "live/lakehouse/Tables/dbo.customers.sql": LH_TABLE,
            "live/warehouse/Tables/dbo.staging.sql": WH_STAGING,
            "live/warehouse/Views/dbo.v_customers.sql": WH_VIEW_DBO,
            "live/warehouse/Stored Procedures/dbo.load_customers.sql": WH_LOADER,
        },
    )
    cache_file = tmp_path / ".coop-data-doc-parse-cache.json"
    first = _scan(tmp_path, "--jobs", first_jobs)  # no cache yet: a cold parse (a pool at --jobs 4)
    first_cache = cache_file.read_bytes()
    assert _scan(tmp_path) == first  # warm replay, folded again
    assert cache_file.read_bytes() == first_cache, "the fold changed the parse cache"

    _drop_lakehouse_source(tmp_path)
    warm = _scan(tmp_path)  # unchanged files: replayed from the cache
    cold = _scan(tmp_path, "--no-parse-cache")
    assert json.loads(cold)["nodes"]["view:dbo.v_customers"]["metadata"]["column_lineage"] == {
        "customer_id": ["coop_dev_lh.dbo.customers.customer_id"]
    }
    assert warm == cold


def test_the_fold_renames_only_the_folded_object_not_longer_names_that_start_with_it(tmp_path: Path):
    """`coop_dev_lh.dbo.[customers.v2]` and the four-part `coop_dev_lh.dbo.customers.orders`
    start with the folded name `coop_dev_lh.dbo.customers.` but are other objects: they keep
    their placeholders, and their column sources must keep pointing at them."""
    config = estate(
        tmp_path,
        {
            "live/lakehouse/Tables/dbo.customers.sql": LH_TABLE,
            "live/warehouse/Views/dbo.v_customers.sql": WH_VIEW_DBO,
            "live/warehouse/Views/dbo.v_dotted.sql": (
                "CREATE VIEW dbo.v_dotted AS SELECT id FROM coop_dev_lh.dbo.[customers.v2];\n"
            ),
            "live/warehouse/Views/dbo.v_four.sql": (
                "CREATE VIEW dbo.v_four AS SELECT id FROM coop_dev_lh.dbo.customers.orders;\n"
            ),
        },
    )
    graph, ids, _flows, _warnings = build(config)
    assert graph.nodes[ids[("dbo", "v_customers")]].metadata["column_lineage"] == {
        "customer_id": ["dbo.customers.customer_id"]
    }
    assert graph.nodes[ids[("dbo", "v_dotted")]].metadata["column_lineage"] == {
        "id": ["coop_dev_lh.dbo.customers.v2.id"]
    }
    assert graph.nodes[ids[("dbo", "v_four")]].metadata["column_lineage"] == {
        "id": ["coop_dev_lh.dbo.customers.orders.id"]
    }


def test_a_writer_reading_a_folded_reference_traces_to_the_real_table(tmp_path: Path):
    """The fold rewrites dml_column_lineage source values too, not only its keys."""
    estate(
        tmp_path,
        {
            "live/lakehouse/Tables/dbo.customers.sql": LH_TABLE,
            "live/warehouse/Tables/dbo.target.sql": "CREATE TABLE dbo.target (customer_id int);\n",
            "live/warehouse/Stored Procedures/dbo.load_target.sql": (
                "CREATE PROCEDURE dbo.load_target AS\nBEGIN\n"
                "    INSERT INTO dbo.target (customer_id) SELECT customer_id FROM coop_dev_lh.dbo.customers;\nEND;\n"
            ),
        },
    )
    graph = json.loads(_scan(tmp_path))
    proc = graph["nodes"]["stored_proc:dbo.load_target"]["metadata"]["dml_column_lineage"]
    assert proc == {"gold_table:dbo.target": {"customer_id": ["dbo.customers.customer_id"]}}
    assert _column_sources(tmp_path, "dbo.target", "customer_id") == ["dbo.customers.customer_id"]


def test_two_writers_with_their_own_sources_into_a_folded_reference_both_count(tmp_path: Path):
    """Each writer reads a different table, so the trace shows both only if neither
    writer's re-keyed lineage replaced the other's."""
    estate(
        tmp_path,
        {
            "live/lakehouse/Tables/dbo.customers.sql": LH_TABLE,
            "live/warehouse/Tables/dbo.staging.sql": WH_STAGING,
            "live/warehouse/Tables/dbo.staging_2.sql": WH_STAGING.replace("staging", "staging_2"),
            "live/warehouse/Stored Procedures/dbo.load_customers.sql": WH_LOADER,
            "live/warehouse/Stored Procedures/dbo.load_customers_2.sql": WH_LOADER_2,
        },
    )
    _scan(tmp_path)
    assert _column_sources(tmp_path, "dbo.customers", "customer_id") == [
        "dbo.staging.customer_id",
        "dbo.staging_2.customer_id",
    ]
