"""`coop-data-doc snapshot`: a live dev database's catalog written as source files.

The database is a fake connection that answers the four catalog queries, so the
suite stays offline. What is proven here: the files a snapshot writes are read by
the unchanged pipeline (nodes, columns, edges), a snapshot is all or nothing, it
only ever deletes its own files, it refuses anything that is not a dev source or
not its own folder, and the pipeline never loads the database code."""

import contextlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_cli import run

from coop_data_doc import live
from coop_data_doc.cli import run_pipeline
from coop_data_doc.config import Config, ConfigError

NOW = datetime(2026, 11, 24, 6, 0, 0, tzinfo=timezone.utc)

OBJECTS = [
    (1, "silver", "customers", "U "),
    (2, "sales", "dim_customer", "V "),
    (3, "dbo", "usp_load_customers", "P "),
    (4, "dbo", "fn_region", "IF"),
    (5, "queryinsights", "exec_requests_history", "V "),  # the platform's: never written
    (8, "sqlsc", "ObjectLock", "U "),  # coop-sql-source-control's bookkeeping: never written
]
MODULES = [
    (
        2,
        (
            "CREATE VIEW [sales].[dim_customer] AS\r\n"
            "SELECT c.customer_id, c.customer_name FROM silver.customers AS c;"
        ),
    ),
    (
        3,
        (
            "CREATE PROCEDURE dbo.usp_load_customers AS\n"
            "INSERT INTO silver.customers (customer_id, customer_name)\n"
            "SELECT customer_id, customer_name FROM staging.customers_raw;"
        ),
    ),
    (4, "CREATE FUNCTION dbo.fn_region() RETURNS TABLE AS RETURN (SELECT region FROM silver.customers);"),
    (5, "CREATE VIEW queryinsights.exec_requests_history AS SELECT 1 AS x;"),
]
COLUMNS = [
    (1, 2, "customer_name", "varchar", "sys", False, 100, 0, 0, True),
    (1, 1, "customer_id", "int", "sys", False, 4, 10, 0, False),
    (1, 3, "region", "nvarchar", "sys", False, 40, 0, 0, True),
    (1, 4, "balance", "decimal", "sys", False, 9, 18, 2, True),
    (8, 1, "object_name", "varchar", "sys", False, 200, 0, 0, False),
]
DEPENDENCIES = [
    ("sales", "dim_customer", "V ", "silver", "customers", "U ", None, None),
    ("dbo", "usp_load_customers", "P ", "staging", "customers_raw", None, None, None),
    ("dbo", "fn_region", "IF", "silver", "customers", "U ", "OtherDb", None),
    ("queryinsights", "exec_requests_history", "V ", "sys", "objects", "V ", None, None),
]


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rows = []

    def execute(self, sql):
        self.conn.executed.append(sql)
        table = self.conn.tables
        for key, query in (
            ("objects", live.OBJECTS_SQL),
            ("modules", live.MODULES_SQL),
            ("columns", live.COLUMNS_SQL),
            ("dependencies", live.DEPENDENCIES_SQL),
        ):
            if sql == query:
                answer = table[key]
                if isinstance(answer, Exception):
                    raise answer
                self.rows = list(answer)
                return
        raise AssertionError(f"unexpected statement: {sql}")

    def fetchall(self):
        return self.rows

    def close(self):
        pass


class FakeConnection:
    def __init__(self, **tables):
        self.tables = {
            "objects": OBJECTS,
            "modules": MODULES,
            "columns": COLUMNS,
            "dependencies": DEPENDENCIES,
            **tables,
        }
        self.executed = []
        self.closed = False

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        self.closed = True


def workspace(tmp_path: Path, environment: str = "dev") -> Path:
    config = tmp_path / "coop-data-doc.yml"
    config.write_text(
        f"""\
project_name: Live Estate
repos:
  warehouse:
    path: ./live/warehouse
    include: ["**/*.sql"]
live_sources:
  dev_wh:
    server: example.datawarehouse.fabric.microsoft.com
    database: Dev Warehouse
    repo: warehouse
    environment: {environment}
output:
  dir: ./data-docs
  site_dir: ./site
""",
        encoding="utf-8",
    )
    return config


def load(config_path: Path) -> Config:
    """The config as the snapshot command loads it (the folder may not exist yet)."""
    from coop_data_doc.cli import _load_config_lenient

    config = _load_config_lenient(config_path)
    config._base_dir = config_path.parent
    return config


def take(config_path: Path, conn=None, **kwargs):
    conn = conn or FakeConnection()
    return live.snapshot_source(
        load(config_path), "dev_wh", connect=lambda source: conn, now=kwargs.pop("now", NOW), **kwargs
    )


def tree(folder: Path) -> dict[str, str]:
    return {
        p.relative_to(folder).as_posix(): p.read_text(encoding="utf-8")
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


def test_snapshot_writes_one_file_per_object_and_the_pipeline_reads_them(tmp_path: Path):
    config_path = workspace(tmp_path)
    conn = FakeConnection()
    result = take(config_path, conn)
    folder = tmp_path / "live" / "warehouse"

    assert conn.closed
    assert all(sql.lstrip().upper().startswith("SELECT") for sql in conn.executed)
    assert sorted(tree(folder)) == [
        ".coop-data-doc-snapshot.json",
        ".coop-data-doc-snapshot.lock",
        "Dependencies.json",
        "Functions/dbo.fn_region.sql",
        "Stored Procedures/dbo.usp_load_customers.sql",
        "Tables/silver.customers.sql",
        "Views/sales.dim_customer.sql",
    ]
    assert (folder / "Tables" / "silver.customers.sql").read_text(encoding="utf-8") == (
        "CREATE TABLE [silver].[customers] (\n"
        "    [customer_id] int NOT NULL,\n"
        "    [customer_name] varchar(100) NULL,\n"
        "    [region] nvarchar(20) NULL,\n"
        "    [balance] decimal(18, 2) NULL\n"
        ");\n"
    )
    # stored text, LF line endings, one trailing newline
    assert (folder / "Views" / "sales.dim_customer.sql").read_bytes() == (
        b"CREATE VIEW [sales].[dim_customer] AS\n"
        b"SELECT c.customer_id, c.customer_name FROM silver.customers AS c;\n"
    )
    assert result.counts == {"function": 1, "procedure": 1, "table": 1, "view": 1}
    assert (result.written, result.removed, result.unread, result.renamed) == (5, 0, [], [])
    assert result.dependencies == 3 and result.taken_at == "2026-11-24T06:00:00Z"

    graph, _, warnings = run_pipeline(Config.load(config_path), interactive=False)
    by_name = {(n.schema_name, n.name): node_id for node_id, n in graph.nodes.items()}
    table, view = by_name[("silver", "customers")], by_name[("sales", "dim_customer")]
    proc = by_name[("dbo", "usp_load_customers")]
    assert [c.name for c in graph.nodes[table].columns] == [
        "customer_id",
        "customer_name",
        "region",
        "balance",
    ]
    flows = {(e.flow()[0], e.flow()[1]) for e in graph.edges}
    assert (table, view) in flows  # the view reads the table
    assert (proc, table) in flows  # the procedure writes it
    # the snapshot's own dependency list is checked without being configured:
    # the cross-database reference the parse does not link is reported
    missed = [w.message for w in warnings if w.category == "catalog_dependency_unparsed"]
    assert any("otherdb" in m.lower() for m in missed), missed
    assert not [w for w in warnings if w.category == "catalog_dependencies_unreadable"]


def test_dependencies_file_has_the_sqlsc_shape(tmp_path: Path):
    take(workspace(tmp_path))
    document = json.loads((tmp_path / "live" / "warehouse" / "Dependencies.json").read_text(encoding="utf-8"))
    assert document["version"] == 1 and document["source"] == "sys.sql_expression_dependencies"
    assert document["dependencies"] == [
        {
            "object": {"schema": "dbo", "name": "fn_region", "type": "function"},
            "references": {"schema": "silver", "name": "customers", "type": "table", "database": "OtherDb"},
        },
        {
            "object": {"schema": "dbo", "name": "usp_load_customers", "type": "procedure"},
            "references": {"schema": "staging", "name": "customers_raw", "type": None},
        },
        {
            "object": {"schema": "sales", "name": "dim_customer", "type": "view"},
            "references": {"schema": "silver", "name": "customers", "type": "table"},
        },
    ]


def test_second_snapshot_of_an_unchanged_database_rewrites_nothing(tmp_path: Path):
    config_path = workspace(tmp_path)
    take(config_path)
    folder = tmp_path / "live" / "warehouse"
    before = {k: v for k, v in tree(folder).items() if k != live.MANIFEST}
    result = take(config_path, now=NOW + timedelta(days=7))
    assert (result.written, result.removed) == (0, 0)
    assert {k: v for k, v in tree(folder).items() if k != live.MANIFEST} == before
    assert live.read_manifest(folder)["taken_at"] == "2026-12-01T06:00:00Z"


def test_dropped_object_loses_its_file_and_changed_object_is_rewritten(tmp_path: Path):
    config_path = workspace(tmp_path)
    take(config_path)
    changed = [(2, "CREATE VIEW sales.dim_customer AS SELECT customer_id FROM silver.customers;")]
    conn = FakeConnection(objects=OBJECTS[:2], modules=changed, dependencies=DEPENDENCIES[:1])
    result = take(config_path, conn)
    folder = tmp_path / "live" / "warehouse"
    assert (result.written, result.removed) == (2, 2)  # the view + Dependencies.json; proc + function gone
    assert sorted(tree(folder)) == [
        ".coop-data-doc-snapshot.json",
        ".coop-data-doc-snapshot.lock",
        "Dependencies.json",
        "Tables/silver.customers.sql",
        "Views/sales.dim_customer.sql",
    ]


def test_a_folder_that_is_not_a_snapshot_is_refused_untouched(tmp_path: Path):
    config_path = workspace(tmp_path)
    folder = tmp_path / "live" / "warehouse"
    (folder / "Views").mkdir(parents=True)
    (folder / "Views" / "sales.dim_customer.sql").write_text("-- a person's file\n", encoding="utf-8")
    before = tree(folder)
    with pytest.raises(live.LiveError, match="not an empty folder or an earlier snapshot"):
        take(config_path)
    assert tree(folder) == before


def test_a_file_someone_added_to_a_snapshot_folder_stops_the_next_snapshot(tmp_path: Path):
    config_path = workspace(tmp_path)
    take(config_path)
    folder = tmp_path / "live" / "warehouse"
    (folder / "notes.md").write_text("mine\n", encoding="utf-8")
    before = tree(folder)
    with pytest.raises(live.LiveError, match="notes.md"):
        take(config_path, FakeConnection(objects=[]))
    assert tree(folder) == before


def test_manifest_cannot_point_a_removal_outside_the_folder(tmp_path: Path):
    config_path = workspace(tmp_path)
    take(config_path)
    folder = tmp_path / "live" / "warehouse"
    outside = tmp_path / "live" / "keep.sql"
    outside.write_text("keep\n", encoding="utf-8")
    manifest = live.read_manifest(folder)
    manifest["files"] += ["../keep.sql", str(outside)]
    (folder / live.MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    take(config_path)
    assert outside.read_text(encoding="utf-8") == "keep\n"


@pytest.mark.parametrize("environment", ["prod", "production", "test", '""'])
def test_only_a_dev_source_is_read(tmp_path: Path, environment: str):
    config_path = workspace(tmp_path, environment)

    def never(source):
        raise AssertionError("connected to a source that is not dev")

    with pytest.raises(live.LiveError, match="development database only"):
        live.snapshot_source(load(config_path), "dev_wh", connect=never, now=NOW)
    assert not (tmp_path / "live").exists()


@pytest.mark.parametrize("failing", ["objects", "modules", "columns"])
def test_a_failed_catalog_read_leaves_the_previous_snapshot_as_it_was(tmp_path: Path, failing: str):
    config_path = workspace(tmp_path)
    take(config_path)
    folder = tmp_path / "live" / "warehouse"
    before = tree(folder)
    conn = FakeConnection(**{failing: RuntimeError("[42000] permission denied\nmore detail")})
    with pytest.raises(live.LiveError, match="Could not read the catalog.*permission denied"):
        take(config_path, conn, now=NOW + timedelta(days=1))
    assert conn.closed
    assert tree(folder) == before


def test_a_platform_without_the_dependency_view_only_loses_the_check(tmp_path: Path):
    config_path = workspace(tmp_path)
    take(config_path)
    folder = tmp_path / "live" / "warehouse"
    conn = FakeConnection(dependencies=RuntimeError("Invalid object name 'sys.sql_expression_dependencies'."))
    result = take(config_path, conn)
    assert result.dependencies is None and "Invalid object name" in result.dependencies_error
    assert not (folder / "Dependencies.json").exists()  # last week's list would mislead
    assert result.counts == {"function": 1, "procedure": 1, "table": 1, "view": 1}
    _, _, warnings = run_pipeline(Config.load(config_path), interactive=False)
    assert not [w for w in warnings if w.category.startswith("catalog_")]


def test_objects_this_sign_in_cannot_read_and_renamed_modules_are_reported(tmp_path: Path):
    objects = [*OBJECTS[:4], (6, "dbo", "v_new_name", "V "), (7, "dbo", "empty_table", "U ")]
    modules = [
        (2, None),  # no VIEW DEFINITION permission, or encrypted
        MODULES[1],
        MODULES[2],
        (6, "/* CREATE VIEW dbo.commented */\nCREATE   OR ALTER VIEW [dbo].[v_old_name] AS SELECT 1 AS x;"),
    ]
    result = take(workspace(tmp_path), FakeConnection(objects=objects, modules=modules))
    assert result.unread == [
        {"schema": "dbo", "name": "empty_table", "type": "table", "why": "no columns visible"},
        {"schema": "sales", "name": "dim_customer", "type": "view", "why": "no definition visible"},
    ]
    assert result.renamed == [
        {"schema": "dbo", "name": "v_new_name", "type": "view", "declared": "v_old_name"}
    ]
    folder = tmp_path / "live" / "warehouse"
    assert not (folder / "Views" / "sales.dim_customer.sql").exists()
    manifest = live.read_manifest(folder)
    assert manifest["unread"] == result.unread and manifest["renamed"] == result.renamed


def test_if_older_than_skips_a_fresh_snapshot_without_connecting(tmp_path: Path):
    config_path = workspace(tmp_path)
    take(config_path)

    def never(source):
        raise AssertionError("connected although the snapshot is fresh")

    config = load(config_path)
    fresh = live.snapshot_source(
        config, "dev_wh", connect=never, now=NOW + timedelta(days=6, hours=23), if_older_than=7
    )
    assert fresh.skipped and fresh.taken_at == "2026-11-24T06:00:00Z"
    stale = take(config_path, now=NOW + timedelta(days=7, minutes=1), if_older_than=7)
    assert not stale.skipped and stale.taken_at == "2026-12-01T06:01:00Z"


def test_a_manifest_with_a_utf8_bom_is_still_the_snapshots_own(tmp_path: Path):
    """Windows tools write a byte-order mark. The offline pipeline reads past it
    (``coverage``), so ``snapshot`` must too: the folder is still its own, and the
    manifest's age still lets ``--if-older-than`` skip a fresh read."""
    config_path = workspace(tmp_path)
    take(config_path)
    folder = tmp_path / "live" / "warehouse"
    path = folder / live.MANIFEST
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())

    manifest = live.read_manifest(folder)
    assert manifest is not None and manifest["taken_at"] == "2026-11-24T06:00:00Z"
    assert live.age_days(folder, NOW + timedelta(days=1)) == 1

    def never(source):
        raise AssertionError("connected although the snapshot is fresh")

    fresh = live.snapshot_source(
        load(config_path), "dev_wh", connect=never, now=NOW + timedelta(days=1), if_older_than=7
    )
    assert fresh.skipped and fresh.taken_at == "2026-11-24T06:00:00Z"
    # A read over the BOM manifest is not refused as a foreign folder.
    again = take(config_path, now=NOW + timedelta(days=8), if_older_than=7)
    assert not again.skipped and again.taken_at == "2026-12-02T06:00:00Z"
    assert not path.read_bytes().startswith(b"\xef\xbb\xbf")  # the writer itself writes none


def _repoint(config_path: Path, **fields: str) -> None:
    text = config_path.read_text(encoding="utf-8")
    for key, value in fields.items():
        before = {
            "database": "    database: Dev Warehouse\n",
            "server": "    server: example.datawarehouse.fabric.microsoft.com\n",
        }[key]
        assert before in text
        text = text.replace(before, f"    {key}: {value}\n")
    config_path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize("field", ["database", "server"])
def test_a_repointed_source_is_read_even_when_its_folder_is_fresh(tmp_path: Path, field: str):
    """The folder's age says nothing about a database it was never read from (#126)."""
    config_path = workspace(tmp_path)
    take(config_path)
    folder = tmp_path / "live" / "warehouse"
    assert live.read_manifest(folder)["database"] == "Dev Warehouse"
    _repoint(config_path, **{field: "replacement.example"})

    conn = FakeConnection()
    result = take(config_path, conn, now=NOW + timedelta(hours=1), if_older_than=7)
    assert not result.skipped and conn.executed, "the replacement was read"
    manifest = live.read_manifest(folder)
    assert manifest[field] == "replacement.example" and manifest["taken_at"] == "2026-11-24T07:00:00Z"
    # The same target again, within the window: fresh, no connection.
    again = take(config_path, now=NOW + timedelta(hours=2), if_older_than=7)
    assert again.skipped and again.taken_at == "2026-11-24T07:00:00Z"


def test_a_manifest_without_server_and_database_is_never_fresh(tmp_path: Path):
    config_path = workspace(tmp_path)
    take(config_path)
    path = tmp_path / "live" / "warehouse" / ".coop-data-doc-snapshot.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    del manifest["server"], manifest["database"]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    result = take(config_path, now=NOW + timedelta(hours=1), if_older_than=7)
    assert (
        not result.skipped
        and live.read_manifest(tmp_path / "live" / "warehouse")["database"] == "Dev Warehouse"
    )


def test_the_docs_show_no_read_date_for_a_repointed_source_until_it_is_read(tmp_path: Path):
    config_path = workspace(tmp_path)
    take(config_path)
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    assert "read from the dev database on 2026-11-24" in (tmp_path / "data-docs" / "index.md").read_text(
        encoding="utf-8"
    )
    _repoint(config_path, database="Replacement Warehouse")
    # A refresh that fails leaves the previous snapshot, which is not of this database.
    broken = FakeConnection()
    broken.tables["objects"] = RuntimeError("login timeout")
    with pytest.raises(live.LiveError, match="login timeout"):
        take(config_path, broken, now=NOW + timedelta(hours=1))
    assert live.read_manifest(tmp_path / "live" / "warehouse")["database"] == "Dev Warehouse"
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    graph = json.loads((tmp_path / "data-docs" / "graph.json").read_text(encoding="utf-8"))
    assert "live_snapshot" not in graph["coverage"]["sources"]["warehouse"]
    assert "read from the dev database" not in (tmp_path / "data-docs" / "index.md").read_text(
        encoding="utf-8"
    )
    # Once the replacement is read, its day shows.
    take(config_path, now=NOW + timedelta(days=1))
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    assert "read from the dev database on 2026-11-25" in (tmp_path / "data-docs" / "index.md").read_text(
        encoding="utf-8"
    )


def test_an_interrupted_snapshot_is_retried_not_trusted(tmp_path: Path, monkeypatch):
    config_path = workspace(tmp_path)
    take(config_path)
    folder = tmp_path / "live" / "warehouse"
    real = live.atomic_write_text
    calls = {"n": 0}

    def fail_on_third(path, text):
        calls["n"] += 1
        if calls["n"] == 3:
            raise OSError("disk full")
        real(path, text)

    monkeypatch.setattr(live, "atomic_write_text", fail_on_third)
    changed = [(object_id, (text or "") + "\n-- changed") for object_id, text in MODULES]
    with pytest.raises(live.LiveError, match="disk full"):
        take(config_path, FakeConnection(modules=changed), now=NOW + timedelta(days=1))
    monkeypatch.setattr(live, "atomic_write_text", real)
    # the folder is still a snapshot folder, but it does not count as taken
    assert live.age_days(folder, NOW + timedelta(days=1)) is None
    result = take(config_path, now=NOW + timedelta(days=1), if_older_than=7)
    assert not result.skipped
    assert "-- changed" not in (folder / "Views" / "sales.dim_customer.sql").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("name", "max_length", "precision", "scale", "expected"),
    [
        ("varchar", 50, 0, 0, "varchar(50)"),
        ("varchar", -1, 0, 0, "varchar(max)"),
        ("nvarchar", 100, 0, 0, "nvarchar(50)"),
        ("nvarchar", -1, 0, 0, "nvarchar(max)"),
        ("varbinary", 16, 0, 0, "varbinary(16)"),
        ("decimal", 9, 18, 4, "decimal(18, 4)"),
        ("datetime2", 8, 27, 6, "datetime2(6)"),
        ("INT", 4, 10, 0, "int"),
        ("uniqueidentifier", 16, 0, 0, "uniqueidentifier"),
        ("My Type", 4, 0, 0, "[My Type]"),
    ],
)
def test_type_text(name, max_length, precision, scale, expected):
    assert live.type_text(name, max_length, precision, scale) == expected


# SSMS database-diagram support objects. Same names coop-sql-source-control
# skips (catalog.py _DIAGRAM_OBJECTS): the table plus the procedures and
# function SSMS installs in dbo.
_DIAGRAM_OBJECTS = (
    ("U ", "sysdiagrams"),
    ("P ", "sp_upgraddiagrams"),
    ("P ", "sp_helpdiagrams"),
    ("P ", "sp_helpdiagramdefinition"),
    ("P ", "sp_creatediagram"),
    ("P ", "sp_renamediagram"),
    ("P ", "sp_alterdiagram"),
    ("P ", "sp_dropdiagram"),
    ("FN", "fn_diagramobjects"),
)


def test_ssms_diagram_objects_are_not_scripted(tmp_path: Path):
    """dbo.sysdiagrams and the sp_*diagram* / fn_diagramobjects helpers are
    SSMS's, not the estate's. A same-named table in another schema is kept."""
    objects = [(100 + i, "dbo", name, code) for i, (code, name) in enumerate(_DIAGRAM_OBJECTS)]
    objects += [(200, "sales", "sysdiagrams", "U "), (201, "dbo", "usp_keep", "P ")]
    modules = [
        (100 + i, f"CREATE PROCEDURE dbo.{name} AS SELECT 1;")
        for i, (code, name) in enumerate(_DIAGRAM_OBJECTS)
        if code != "U "
    ]
    modules.append((201, "CREATE PROCEDURE dbo.usp_keep AS SELECT 1;"))
    columns = [
        (100, 1, "name", "sysname", "sys", False, 256, 0, 0, True),
        (200, 1, "diagram_name", "nvarchar", "sys", False, 200, 0, 0, False),
    ]
    result = take(
        workspace(tmp_path),
        FakeConnection(objects=objects, modules=modules, columns=columns, dependencies=[]),
    )
    folder = tmp_path / "live" / "warehouse"
    written = {path.name for path in folder.rglob("*.sql")}
    for _code, name in _DIAGRAM_OBJECTS:
        assert f"dbo.{name}.sql" not in written
    assert "sales.sysdiagrams.sql" in written
    assert "dbo.usp_keep.sql" in written
    assert result.counts == {"procedure": 1, "table": 1}
    assert result.unread == []


def test_user_defined_alias_keeps_schema_and_case(tmp_path: Path):
    """A [sales].[Phone] alias must not be scripted as the lowercased bare name.

    System types stay the base type (lowercased, with length). The column list
    has to carry the type's schema and whether it is user-defined, which is
    what sqlsc's catalog read selects.
    """
    assert "SCHEMA_NAME(t.schema_id)" in live.COLUMNS_SQL
    assert "t.is_user_defined" in live.COLUMNS_SQL
    assert live.type_text("INT", 4, 10, 0, type_schema="sys", user_defined=False) == "int"
    assert live.type_text("Phone", 40, 0, 0, type_schema="sales", user_defined=True) == "[sales].[Phone]"
    objects = [(1, "dbo", "people", "U ")]
    columns = [(1, 1, "phone", "Phone", "sales", True, 40, 0, 0, False)]
    result = take(
        workspace(tmp_path),
        FakeConnection(objects=objects, modules=[], columns=columns, dependencies=[]),
    )
    text = (tmp_path / "live" / "warehouse" / "Tables" / "dbo.people.sql").read_text(encoding="utf-8")
    assert text == ("CREATE TABLE [dbo].[people] (\n    [phone] [sales].[Phone] NOT NULL\n);\n")
    assert result.counts == {"table": 1}


def test_file_names_escape_what_windows_refuses():
    assert live.relative_path("my.schema", "a/b:c", "V") == "Views/my%2Eschema.a%2Fb%3Ac.sql"
    assert live.relative_path("dbo", "ends.", "U") == "Tables/dbo.ends%2E.sql"
    assert live.relative_path("dbo", "naïve %", "P") == "Stored Procedures/dbo.naïve %25.sql"


def test_names_that_differ_only_by_case_do_not_overwrite_each_other(tmp_path: Path):
    objects = [(1, "dbo", "Orders", "U "), (2, "dbo", "orders", "U ")]
    columns = [
        (1, 1, "a", "int", "sys", False, 4, 10, 0, False),
        (2, 1, "b", "int", "sys", False, 4, 10, 0, False),
    ]
    result = take(workspace(tmp_path), FakeConnection(objects=objects, modules=[], columns=columns))
    assert result.counts == {"table": 1}
    assert [u["why"] for u in result.unread] == ["file name collides"]


class MemoryFiles:
    """A folder tree held in memory, so one test runs on a filesystem that tells
    ``Widget`` from ``widget`` and on one that does not, whatever this machine's does."""

    def __init__(self, case_sensitive: bool):
        self.case_sensitive = case_sensitive
        # parts as first spelled -> text, or None for a directory
        self.entries: dict[tuple[str, ...], str | None] = {(): None}
        self.written: list[str] = []
        self.unlinked: list[str] = []

    def key(self, parts: tuple[str, ...]) -> tuple[str, ...] | None:
        """The spelling the entry at ``parts`` is stored under; None when nothing is there."""
        if self.case_sensitive:
            return parts if parts in self.entries else None
        # by Unicode case folding, as such filesystems do: the long s is an s to them
        folded = tuple(part.casefold() for part in parts)
        return next((k for k in self.entries if tuple(p.casefold() for p in k) == folded), None)

    def files(self) -> dict[str, str]:
        return {"/".join(k): text for k, text in sorted(self.entries.items()) if text is not None}


class MemoryPath:
    """The part of ``pathlib.Path`` the snapshot writer uses, over a ``MemoryFiles``."""

    def __init__(self, files: MemoryFiles, parts: tuple[str, ...] = ()):
        self.files, self.parts = files, parts

    def __str__(self) -> str:
        return "/".join(("memory:", *self.parts))

    def __truediv__(self, relative: str) -> "MemoryPath":
        return MemoryPath(self.files, self.parts + tuple(p for p in relative.split("/") if p))

    @property
    def name(self) -> str:
        return self.parts[-1]

    @property
    def parent(self) -> "MemoryPath":
        return MemoryPath(self.files, self.parts[:-1])

    def resolve(self) -> "MemoryPath":
        return self

    def relative_to(self, other: "MemoryPath") -> None:
        if self.parts[: len(other.parts)] != other.parts:
            raise ValueError(f"{self} is not in {other}")

    def _key(self) -> tuple[str, ...]:
        key = self.files.key(self.parts)
        if key is None:
            raise FileNotFoundError(str(self))
        return key

    def exists(self) -> bool:
        return self.files.key(self.parts) is not None

    def is_file(self) -> bool:
        return self.exists() and self.files.entries[self._key()] is not None

    def iterdir(self) -> list["MemoryPath"]:
        here = self._key()
        return [
            MemoryPath(self.files, k)
            for k in sorted(self.files.entries)
            if k and self.files.key(k[:-1]) == here
        ]

    def mkdir(self, parents: bool = False, exist_ok: bool = False) -> None:
        for depth in range(len(self.parts) + 1):
            if self.files.key(self.parts[:depth]) is None:
                self.files.entries[self.parts[:depth]] = None

    def read_text(self, encoding: str | None = None) -> str:
        text = self.files.entries[self._key()]
        if text is None:
            raise IsADirectoryError(str(self))
        return text

    def write_text(self, text: str) -> None:
        # replacing a file under another spelling of its name keeps the one file
        key = self.files.key(self.parts)
        self.files.entries[self.parts if key is None else key] = text
        self.files.written.append("/".join(self.parts))

    def unlink(self) -> None:
        del self.files.entries[self._key()]
        self.files.unlinked.append("/".join(self.parts))

    def samefile(self, other: "MemoryPath") -> bool:
        return self._key() == other._key()

    def stat(self) -> SimpleNamespace:
        # the spelling an entry is stored under stands in for its inode
        return SimpleNamespace(st_dev=0, st_ino=self._key())


_STEADY = "Stored Procedures/dbo.usp_steady.sql"


def _renamed_only_in_case(table: str, view: str) -> live.Catalog:
    """A table, a view whose stored CREATE never changes (as after ``sp_rename``) and
    a procedure that is never renamed."""
    objects = [(1, "dbo", table, "U "), (2, "dbo", view, "V "), (3, "dbo", "usp_steady", "P ")]
    modules = [
        (2, "CREATE VIEW dbo.Gadget AS SELECT 1 AS x;"),
        (3, "CREATE PROCEDURE dbo.usp_steady AS SELECT 1;"),
    ]
    columns = [(1, 1, "id", "int", "sys", False, 4, 10, 0, False)]
    return live.read_catalog(
        FakeConnection(objects=objects, modules=modules, columns=columns, dependencies=[])
    )


@pytest.mark.parametrize("case_sensitive", [True, False])
def test_an_object_renamed_only_in_case_leaves_one_file(monkeypatch, case_sensitive: bool):
    """`dbo.Widget` read again as `dbo.widget`. Where the filesystem tells the two
    spellings apart the old file is a second file the crawler would still read, so it
    is removed. Where it does not, both spellings are the one current file, which must
    not be deleted."""
    monkeypatch.setattr(live, "atomic_write_text", lambda path, text: path.write_text(text))
    files = MemoryFiles(case_sensitive)
    monkeypatch.setattr(live, "_writer_lock", lambda *_: contextlib.nullcontext())
    folder = MemoryPath(files)

    def snapshot(table: str, view: str) -> live.SnapshotResult:
        return live.write_snapshot("dev_wh", load_source(), folder, _renamed_only_in_case(table, view), NOW)

    first = snapshot("Widget", "Gadget")
    assert (first.written, first.removed) == (4, 0)
    assert sorted(files.files()) == [
        ".coop-data-doc-snapshot.json",
        "Dependencies.json",
        _STEADY,
        "Tables/dbo.Widget.sql",
        "Views/dbo.Gadget.sql",
    ]

    second = snapshot("widget", "gadget")
    new_table = "CREATE TABLE [dbo].[widget] (\n    [id] int NOT NULL\n);\n"
    if case_sensitive:
        assert (second.written, second.removed) == (2, 2)
        assert files.unlinked == ["Tables/dbo.Widget.sql", "Views/dbo.Gadget.sql"]
        assert sorted(files.files()) == [
            ".coop-data-doc-snapshot.json",
            "Dependencies.json",
            _STEADY,
            "Tables/dbo.widget.sql",
            "Views/dbo.gadget.sql",
        ]
    else:
        # one file under either spelling: the table's is rewritten in place, the
        # view's is already right, and nothing is deleted
        assert (second.written, second.removed) == (1, 0)
        assert files.unlinked == []
        assert sorted(files.files()) == [
            ".coop-data-doc-snapshot.json",
            "Dependencies.json",
            _STEADY,
            "Tables/dbo.Widget.sql",
            "Views/dbo.Gadget.sql",
        ]
    assert (folder / "Tables/dbo.widget.sql").read_text() == new_table
    assert (folder / "Views/dbo.gadget.sql").read_text() == "CREATE VIEW dbo.Gadget AS SELECT 1 AS x;\n"
    # the manifest names each current file once, under its current spelling
    assert live.read_manifest(folder)["files"] == [
        "Dependencies.json",
        _STEADY,
        "Tables/dbo.widget.sql",
        "Views/dbo.gadget.sql",
    ]

    settled, unlinked = files.files(), list(files.unlinked)
    third = snapshot("widget", "gadget")
    assert (third.written, third.removed) == (0, 0)
    assert files.unlinked == unlinked
    assert {k: v for k, v in files.files().items() if k != live.MANIFEST} == {
        k: v for k, v in settled.items() if k != live.MANIFEST
    }
    # the procedure that was never renamed was written once and never touched again
    assert files.written.count(_STEADY) == 1 and _STEADY not in files.unlinked

    # dropping the object afterwards removes its one file under either spelling
    catalog = _renamed_only_in_case("widget", "gadget")
    catalog.objects = [o for o in catalog.objects if o[2] != "widget"]
    dropped = live.write_snapshot("dev_wh", load_source(), folder, catalog, NOW)
    assert dropped.removed == 1
    assert not (folder / "Tables/dbo.widget.sql").exists()
    assert not (folder / "Tables/dbo.Widget.sql").exists()


def test_an_object_renamed_only_in_case_leaves_one_file_on_this_filesystem(tmp_path: Path):
    """The same rename through the real writer on this machine's filesystem, whichever
    kind it is: one file holding the current definition, and a quiet third refresh."""
    config_path = workspace(tmp_path)
    columns = [(1, 1, "id", "int", "sys", False, 4, 10, 0, False)]
    steady = (2, "dbo", "usp_steady", "P ")
    modules = [(2, "CREATE PROCEDURE dbo.usp_steady AS SELECT 1;")]

    def conn(table: str) -> FakeConnection:
        return FakeConnection(
            objects=[(1, "dbo", table, "U "), steady], modules=modules, columns=columns, dependencies=[]
        )

    take(config_path, conn("Widget"))
    folder = tmp_path / "live" / "warehouse"
    ignores_case = (folder / "Tables" / "DBO.WIDGET.SQL").exists()
    procedure = folder / "Stored Procedures" / "dbo.usp_steady.sql"
    untouched = (procedure.read_bytes(), procedure.stat().st_mtime_ns, procedure.stat().st_ino)

    second = take(config_path, conn("widget"))
    assert (second.written, second.removed) == ((1, 0) if ignores_case else (1, 1))
    tables = [p.name for p in (folder / "Tables").iterdir()]
    assert [name.lower() for name in tables] == ["dbo.widget.sql"]
    if not ignores_case:
        assert tables == ["dbo.widget.sql"]
    assert (folder / "Tables" / "dbo.widget.sql").read_text(encoding="utf-8") == (
        "CREATE TABLE [dbo].[widget] (\n    [id] int NOT NULL\n);\n"
    )
    assert live.read_manifest(folder)["files"] == [
        "Dependencies.json",
        "Stored Procedures/dbo.usp_steady.sql",
        "Tables/dbo.widget.sql",
    ]

    before = {k: v for k, v in tree(folder).items() if k != live.MANIFEST}
    third = take(config_path, conn("widget"))
    assert (third.written, third.removed) == (0, 0)
    assert {k: v for k, v in tree(folder).items() if k != live.MANIFEST} == before
    assert (procedure.read_bytes(), procedure.stat().st_mtime_ns, procedure.stat().st_ino) == untouched


LONG_S = "\u017f"  # the long s: `str.lower` leaves it alone, Unicode case folding makes it an s


@pytest.mark.parametrize("case_sensitive", [True, False])
def test_a_rename_only_the_filesystem_calls_a_case_change_keeps_the_current_file(
    monkeypatch, case_sensitive: bool
):
    """`dbo.S` read again as `dbo.ſ`. Lowercased, the two file names differ, and on a
    filesystem that ignores case by Unicode case folding they are one file: the one
    just written, which must not be deleted. Where they are two files the old one goes."""
    monkeypatch.setattr(live, "atomic_write_text", lambda path, text: path.write_text(text))
    assert "S".lower() != LONG_S.lower() and "S".casefold() == LONG_S.casefold()
    files = MemoryFiles(case_sensitive)
    monkeypatch.setattr(live, "_writer_lock", lambda *_: contextlib.nullcontext())
    folder = MemoryPath(files)
    old, new = "Tables/dbo.S.sql", f"Tables/dbo.{LONG_S}.sql"

    def snapshot(table: str) -> live.SnapshotResult:
        catalog = _renamed_only_in_case(table, "Gadget")
        return live.write_snapshot("dev_wh", load_source(), folder, catalog, NOW)

    first = snapshot("S")
    assert (first.written, first.removed) == (4, 0)
    assert old in files.files()

    second = snapshot(LONG_S)
    if case_sensitive:
        assert (second.written, second.removed) == (1, 1)
        assert files.unlinked == [old]
        assert not (folder / old).exists()
        assert new in files.files()
    else:
        # the old spelling is the file just written: rewritten in place, never unlinked
        assert files.unlinked == []
        assert (second.written, second.removed) == (1, 0)
        assert old in files.files() and new not in files.files()
        assert (folder / old).samefile(folder / new)
    assert (folder / new).read_text() == f"CREATE TABLE [dbo].[{LONG_S}] (\n    [id] int NOT NULL\n);\n"
    assert live.read_manifest(folder)["files"] == ["Dependencies.json", _STEADY, new, "Views/dbo.Gadget.sql"]

    settled, unlinked = files.files(), list(files.unlinked)
    third = snapshot(LONG_S)
    assert (third.written, third.removed) == (0, 0)
    assert files.unlinked == unlinked
    assert {k: v for k, v in files.files().items() if k != live.MANIFEST} == {
        k: v for k, v in settled.items() if k != live.MANIFEST
    }
    assert files.written.count(_STEADY) == 1 and _STEADY not in files.unlinked

    # dropping the object afterwards removes its one file under either spelling
    catalog = _renamed_only_in_case(LONG_S, "Gadget")
    catalog.objects = [o for o in catalog.objects if o[2] != LONG_S]
    dropped = live.write_snapshot("dev_wh", load_source(), folder, catalog, NOW)
    assert dropped.removed == 1
    assert not (folder / new).exists() and not (folder / old).exists()


def test_a_rename_only_the_filesystem_calls_a_case_change_on_this_filesystem(tmp_path: Path):
    """The same rename through the real writer on this machine's filesystem, whether
    or not it takes `S` and the long s for one name: the current file is there after
    the rename, holding the current definition, and a third refresh changes nothing."""
    config_path = workspace(tmp_path)
    columns = [(1, 1, "id", "int", "sys", False, 4, 10, 0, False)]

    def conn(table: str) -> FakeConnection:
        return FakeConnection(objects=[(1, "dbo", table, "U ")], modules=[], columns=columns, dependencies=[])

    take(config_path, conn("S"))
    tables = tmp_path / "live" / "warehouse" / "Tables"
    one_name = (tables / f"dbo.{LONG_S}.sql").exists()

    second = take(config_path, conn(LONG_S))
    assert (second.written, second.removed) == ((1, 0) if one_name else (1, 1))
    assert [p.name.casefold() for p in tables.iterdir()] == ["dbo.s.sql"]
    assert (tables / f"dbo.{LONG_S}.sql").read_text(encoding="utf-8") == (
        f"CREATE TABLE [dbo].[{LONG_S}] (\n    [id] int NOT NULL\n);\n"
    )
    assert (tables / "dbo.S.sql").exists() == one_name
    assert live.read_manifest(tables.parent)["files"] == ["Dependencies.json", f"Tables/dbo.{LONG_S}.sql"]

    third = take(config_path, conn(LONG_S))
    assert (third.written, third.removed) == (0, 0)
    assert (tables / f"dbo.{LONG_S}.sql").is_file()


def test_connection_string_is_read_only_and_holds_no_password():
    source = load_source()
    text = live.connection_string(source, "ODBC Driver 18 for SQL Server")
    assert "ApplicationIntent=ReadOnly" in text and "Encrypt=yes" in text
    assert "Server={tcp:example.datawarehouse.fabric.microsoft.com,1433}" in text
    assert "Database={Dev Warehouse}" in text
    assert "PWD" not in text.upper() and "UID" not in text.upper()
    windows = source.model_copy(update={"auth": "windows", "server": "localhost"})
    assert "Trusted_Connection=yes" in live.connection_string(windows, "ODBC Driver 18 for SQL Server")


def load_source():
    from coop_data_doc.config import LiveSource

    return LiveSource(
        server="example.datawarehouse.fabric.microsoft.com", database="Dev Warehouse", repo="warehouse"
    )


def test_pick_driver_wants_18_or_newer():
    assert live.pick_driver(["SQL Server", "ODBC Driver 17 for SQL Server"]) is None
    assert (
        live.pick_driver(["ODBC Driver 18 for SQL Server", "ODBC Driver 19 for SQL Server"])
        == "ODBC Driver 19 for SQL Server"
    )


def test_config_rejects_a_password_an_unknown_repo_and_a_shared_folder(tmp_path: Path):
    config_path = workspace(tmp_path)
    (tmp_path / "live" / "warehouse").mkdir(parents=True)
    text = config_path.read_text(encoding="utf-8")
    config_path.write_text(
        text.replace("    repo: warehouse\n", "    repo: warehouse\n    password: x\n"), "utf-8"
    )
    with pytest.raises(ConfigError, match="live_sources.dev_wh.password"):
        Config.load(config_path)
    config_path.write_text(text.replace("repo: warehouse", "repo: nowhere"), "utf-8")
    with pytest.raises(ConfigError, match="not under `repos`"):
        Config.load(config_path)
    second = text.replace(
        "output:",
        "  other:\n    server: s\n    database: d\n    repo: warehouse\n    environment: dev\noutput:",
    )
    config_path.write_text(second, "utf-8")
    with pytest.raises(ConfigError, match="both write to repo 'warehouse'"):
        Config.load(config_path)


def test_cli_snapshot_json_and_build(tmp_path: Path, monkeypatch):
    workspace(tmp_path)
    monkeypatch.setattr(live, "open_connection", lambda source: FakeConnection())
    result = run(["snapshot", "--json", "--build", "--if-older-than", "7"], tmp_path)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["command"] == "snapshot"
    assert payload["sources"][0]["counts"] == {"function": 1, "procedure": 1, "table": 1, "view": 1}
    assert payload["sources"][0]["skipped"] is False
    assert (tmp_path / "data-docs" / "graph.json").is_file()  # --build ran
    assert (tmp_path / "site" / "index.html").is_file()

    def never(source):
        raise AssertionError("connected although the snapshot is fresh")

    monkeypatch.setattr(live, "open_connection", never)
    again = run(["snapshot", "--json", "--if-older-than", "7"], tmp_path)
    assert again.exit_code == 0 and json.loads(again.stdout)["sources"][0]["skipped"] is True


def test_the_docs_say_which_day_dev_was_read_and_count_no_power_bi_links(tmp_path: Path):
    config_path = workspace(tmp_path)
    take(config_path)
    built = run(["build", "--non-interactive"], tmp_path)
    assert built.exit_code == 0, built.output
    # no Power BI table in the docs: nothing to link, so no "0 cross-repo links"
    assert "lineage edges" in built.output and "cross-repo links" not in built.output
    graph = json.loads((tmp_path / "data-docs" / "graph.json").read_text(encoding="utf-8"))
    assert graph["coverage"]["sources"]["warehouse"]["live_snapshot"] == "2026-11-24"
    assert "live_snapshot" not in graph["coverage"]["sources"]["sql"]
    index = (tmp_path / "data-docs" / "index.md").read_text(encoding="utf-8")
    assert "read from the dev database on 2026-11-24" in index
    first = (tmp_path / "data-docs" / "graph.json").read_bytes()

    # a second read on the same day leaves the docs byte-identical
    take(config_path, now=NOW.replace(hour=23))
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    assert (tmp_path / "data-docs" / "graph.json").read_bytes() == first

    # a manifest that cannot be read shows no date at all
    (tmp_path / "live" / "warehouse" / ".coop-data-doc-snapshot.json").write_text("{", encoding="utf-8")
    # (it fails closed: its unread list is unknown, so the build is rejected and
    # the docs published before it, with their date, stay)
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 2
    assert (tmp_path / "data-docs" / "graph.json").read_bytes() == first


def test_cli_reports_a_missing_source_and_no_sources(tmp_path: Path):
    config_path = workspace(tmp_path)
    result = run(["snapshot", "nope"], tmp_path)
    assert result.exit_code == 1 and "No live source named 'nope'" in result.output
    text = config_path.read_text(encoding="utf-8")
    config_path.write_text(text[: text.index("live_sources:")] + text[text.index("output:") :], "utf-8")
    (tmp_path / "live" / "warehouse").mkdir(parents=True)
    result = run(["snapshot"], tmp_path)
    assert result.exit_code == 1 and "No live_sources in the config" in result.output


def test_missing_driver_packages_give_one_actionable_line(tmp_path: Path, monkeypatch):
    workspace(tmp_path)
    monkeypatch.setitem(sys.modules, "pyodbc", None)  # import pyodbc -> ImportError
    result = run(["snapshot"], tmp_path)
    assert result.exit_code == 1
    assert "coop-data-doc[live]" in result.output and "Traceback" not in result.output


def test_config_set_and_show_config_keep_live_sources(tmp_path: Path):
    config_path = workspace(tmp_path)
    (tmp_path / "live" / "warehouse").mkdir(parents=True)
    result = run(["config-set", "--from-json", "-"], tmp_path, input='{"project_name": "Renamed"}')
    assert result.exit_code == 0, result.output
    config = Config.load(config_path)
    assert config.project_name == "Renamed"
    assert config.live_sources["dev_wh"].model_dump() == {
        "server": "example.datawarehouse.fabric.microsoft.com",
        "database": "Dev Warehouse",
        "repo": "warehouse",
        "environment": "dev",
        "auth": "entra",
        "tenant_id": None,
    }
    shown = json.loads(run(["show-config"], tmp_path).stdout)
    assert shown["live_sources"]["dev_wh"]["database"] == "Dev Warehouse"
    patch = {
        "live_sources": {"lake": {"server": "s", "database": "d", "repo": "warehouse", "environment": "dev"}}
    }
    result = run(["config-set", "--from-json", "-"], tmp_path, input=json.dumps(patch))
    assert result.exit_code == 0, result.output
    assert sorted(Config.load(config_path).live_sources) == ["lake"]


def test_the_pipeline_never_loads_the_database_code(tmp_path: Path):
    config_path = workspace(tmp_path)
    take(config_path)
    script = (
        "import sys\n"
        "from coop_data_doc.cli import run_pipeline\n"
        "from coop_data_doc.config import Config\n"
        f"run_pipeline(Config.load({str(config_path)!r}), interactive=False)\n"
        "bad = [m for m in ('coop_data_doc.live', 'pyodbc', 'azure.identity') if m in sys.modules]\n"
        "sys.exit(repr(bad) if bad else 0)\n"
    )
    src = str(Path(__file__).resolve().parent.parent / "src")
    done = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        check=False,
        text=True,
        # the whole environment: Windows cannot load its socket provider without SystemRoot
        env={**os.environ, "PYTHONPATH": src, "COOP_DATA_DOC_JOBS": "1"},
    )
    assert done.returncode == 0, done.stderr


class _Done:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = ""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def test_without_azure_identity_the_token_comes_from_the_azure_cli(monkeypatch):
    import shutil

    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return _Done(0, stdout="tok-123\n")

    monkeypatch.setitem(sys.modules, "azure.identity", None)  # import -> ImportError
    monkeypatch.setattr(shutil, "which", lambda name: "/bin/az" if name == "az" else None)
    monkeypatch.setattr(subprocess, "run", fake_run)
    source = load_source()
    source.tenant_id = "11111111-2222-3333-4444-555555555555"

    assert live._entra_token(source) == "tok-123"
    assert calls == [
        [
            "/bin/az",
            "account",
            "get-access-token",
            "--resource",
            "https://database.windows.net/",
            "--query",
            "accessToken",
            "--output",
            "tsv",
            "--tenant",
            "11111111-2222-3333-4444-555555555555",
        ]
    ]


def test_azure_cli_failures_are_one_line_and_never_show_a_token(monkeypatch):
    import shutil

    monkeypatch.setitem(sys.modules, "azure.identity", None)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(live.LiveError, match="Azure CLI"):
        live._entra_token(load_source())

    monkeypatch.setattr(shutil, "which", lambda name: "/bin/az")
    monkeypatch.setattr(
        subprocess, "run", lambda command, **kw: _Done(1, stderr="ERROR: Please run 'az login'.\nmore")
    )
    with pytest.raises(live.LiveError) as caught:
        live._entra_token(load_source())
    assert "az login" in str(caught.value) and "more" not in str(caught.value)


def test_a_token_handed_over_in_the_environment_is_used_as_is(monkeypatch):
    monkeypatch.setenv(live.TOKEN_ENV, "  handed-token\n")
    monkeypatch.setitem(sys.modules, "azure.identity", None)
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: pytest.fail("no sign-in when a token is handed over")
    )
    assert live._entra_token(load_source()) == "handed-token"


@pytest.mark.parametrize(
    ("manifest", "matches"),
    [
        ({"server": "wh.example", "database": "Coop Dev"}, True),
        ({"server": " WH.Example ", "database": "coop dev\t"}, True),  # trimmed, any case
        ({"server": "wh.example", "database": "Coop Dev 2"}, False),
        ({"server": "wh.example"}, False),  # database missing
        ({"server": "wh.example", "database": "  "}, False),  # database blank
        ({"server": "wh.example", "database": 7}, False),  # not text
        ({"server": None, "database": "Coop Dev"}, False),
        (["wh.example", "Coop Dev"], False),  # not a manifest object
    ],
)
def test_snapshot_is_of_compares_trimmed_names_in_any_case_and_needs_both(manifest, matches):
    from coop_data_doc.coverage import snapshot_is_of

    assert snapshot_is_of(manifest, "wh.example", "Coop Dev") is matches


# --------------------------------------------------------------------------
# issue #137: an object the read listed but could not read is an omission, not a
# deletion. The manifest's `unread` is what a later, separate run has to go on.
# --------------------------------------------------------------------------

ESTATE_OBJECTS = [*OBJECTS[:2], (9, "dbo", "v_region", "V ")]
ESTATE_MODULES = [MODULES[0], (9, "CREATE VIEW dbo.v_region AS SELECT region FROM silver.customers;")]
ESTATE_DEPENDENCIES = [DEPENDENCIES[0], ("dbo", "v_region", "V ", "silver", "customers", "U ", None, None)]
UNREAD_VIEW = {"schema": "dbo", "name": "v_region", "type": "view", "why": "no definition visible"}
UNREAD_FILE = "Views/dbo.v_region.sql"


def estate(tmp_path: Path, extra: str = "") -> Path:
    """A live warehouse and the model that loads it, both declared complete."""
    tables = tmp_path / "pbi" / "Sales.SemanticModel" / "definition" / "tables"
    tables.mkdir(parents=True)
    (tables / "Customers.tmdl").write_text(
        """table Customers
    column customer_id
        dataType: int64
    partition Customers = m
        source =
            let
                Source = Sql.Database("server", "db"),
                Data = Source{[Schema="sales",Item="dim_customer"]}[Data]
            in Data
""",
        encoding="utf-8",
    )
    config_path = workspace(tmp_path)
    text = config_path.read_text(encoding="utf-8")
    text = text.replace("live_sources:", "  powerbi:\n    path: ./pbi\nlive_sources:")
    text += (
        "coverage:\n"
        "  warehouse: {state: complete, scope: dev warehouse}\n"
        "  sql: {state: complete, scope: dev warehouse}\n"
        "  powerbi: {state: complete, scope: the model}\n"
    )
    config_path.write_text(text + extra, encoding="utf-8")
    return config_path


def whole_read() -> FakeConnection:
    return FakeConnection(objects=ESTATE_OBJECTS, modules=ESTATE_MODULES, dependencies=ESTATE_DEPENDENCIES)


def partial_read() -> FakeConnection:
    """The same listing; this sign-in no longer sees one view's definition."""
    return FakeConnection(
        objects=ESTATE_OBJECTS, modules=[MODULES[0], (9, None)], dependencies=ESTATE_DEPENDENCIES
    )


def evidence(config_path: Path):
    from coop_data_doc.coverage import evidence_summary

    graph, _, warnings = run_pipeline(Config.load(config_path), interactive=False)
    return graph, evidence_summary(graph), [w for w in warnings if w.category == "snapshot_object_unread"]


def test_an_unread_object_is_not_a_complete_read_in_a_later_build_or_check(tmp_path: Path):
    config_path = estate(tmp_path)
    take(config_path, whole_read())
    graph, summary, unread = evidence(config_path)
    assert (graph.coverage["observed"], summary["complete"], unread) == ("scanned", True, [])
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    docs = tmp_path / "data-docs"
    published = {p.relative_to(docs).as_posix(): p.read_bytes() for p in docs.rglob("*") if p.is_file()}
    assert "view:dbo.v_region" in json.loads(published["graph.json"])["nodes"]

    # The next day's read still lists the view but gets no definition for it.
    result = take(config_path, partial_read(), now=NOW + timedelta(days=1))
    folder = tmp_path / "live" / "warehouse"
    assert result.unread == [UNREAD_VIEW] and not (folder / UNREAD_FILE).exists()
    assert live.read_manifest(folder)["taken_at"] == "2026-11-25T06:00:00Z"

    # Every later run reads the omission from the manifest: no snapshot ran here.
    graph, summary, unread = evidence(config_path)
    assert [(w.file, w.category) for w in unread] == [(UNREAD_FILE, "snapshot_object_unread")]
    assert "view dbo.v_region" in unread[0].message and "no definition visible" in unread[0].message
    assert graph.coverage["observed"] == "degraded"
    assert graph.coverage["sources"]["warehouse"]["live_snapshot_unread"] == [
        {**UNREAD_VIEW, "file": UNREAD_FILE}
    ]
    assert summary["complete"] is False and summary["state"] != "complete"

    rejected = f"snapshot_object_unread: {UNREAD_FILE}"
    for args in (["build", "--non-interactive"], ["build", "--non-interactive", "--strict"], ["scan"]):
        result = run(args, tmp_path)
        assert result.exit_code == 2 and f"scan rejected: {rejected}" in result.output, result.output
    for args in (["check"], ["check", "--lenient"]):
        result = run(args, tmp_path)
        assert result.exit_code == 2 and f"check: {rejected}" in result.output, result.output
    # The previous docs stay as published: the view is not dropped as if deleted,
    # and they still give the day of the read they describe, not the partial one.
    assert {
        p.relative_to(docs).as_posix(): p.read_bytes() for p in docs.rglob("*") if p.is_file()
    } == published
    index = published["index.md"].decode("utf-8")
    assert "read from the dev database on 2026-11-24" in index and "2026-11-25" not in index


def test_snapshot_build_warns_at_once_and_keeps_the_previous_docs(tmp_path: Path, monkeypatch):
    estate(tmp_path)
    monkeypatch.setattr(live, "open_connection", lambda source: whole_read())
    assert run(["snapshot", "--build"], tmp_path).exit_code == 0
    before = (tmp_path / "data-docs" / "graph.json").read_bytes()

    monkeypatch.setattr(live, "open_connection", lambda source: partial_read())
    result = run(["snapshot", "--build"], tmp_path)
    assert (
        "warning: view dbo.v_region is not documented: no definition visible to this sign-in."
        in result.output
    )
    assert result.exit_code == 2, result.output
    assert f"scan rejected: snapshot_object_unread: {UNREAD_FILE}" in result.output
    assert (tmp_path / "data-docs" / "graph.json").read_bytes() == before
    # without --build the snapshot itself is done: its warnings never change the exit code
    assert run(["snapshot"], tmp_path).exit_code == 0


def test_an_object_that_is_readable_again_clears_the_omission(tmp_path: Path):
    config_path = estate(tmp_path)
    take(config_path, whole_read())
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    take(config_path, partial_read(), now=NOW + timedelta(days=1))
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 2

    take(config_path, whole_read(), now=NOW + timedelta(days=2))
    graph, summary, unread = evidence(config_path)
    assert (graph.coverage["observed"], summary["complete"], unread) == ("scanned", True, [])
    assert "live_snapshot_unread" not in graph.coverage["sources"]["warehouse"]
    assert run(["build", "--non-interactive", "--strict"], tmp_path).exit_code == 0
    published = json.loads((tmp_path / "data-docs" / "graph.json").read_text(encoding="utf-8"))
    assert "view:dbo.v_region" in published["nodes"]
    assert published["coverage"]["sources"]["warehouse"]["live_snapshot"] == "2026-11-26"
    assert run(["check"], tmp_path).exit_code == 0


def test_an_object_dropped_from_the_database_is_a_deletion_not_an_omission(tmp_path: Path):
    config_path = estate(tmp_path)
    take(config_path, whole_read())
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    page = next((tmp_path / "data-docs").rglob("*v_region*.md"))

    # A complete read of a database that no longer has the view.
    dropped = FakeConnection(
        objects=ESTATE_OBJECTS[:2], modules=ESTATE_MODULES[:1], dependencies=ESTATE_DEPENDENCIES[:1]
    )
    result = take(config_path, dropped, now=NOW + timedelta(days=1))
    assert (result.removed, result.unread) == (1, [])
    graph, summary, unread = evidence(config_path)
    assert (graph.coverage["observed"], summary["complete"], unread) == ("scanned", True, [])
    assert run(["build", "--non-interactive", "--strict"], tmp_path).exit_code == 0
    published = json.loads((tmp_path / "data-docs" / "graph.json").read_text(encoding="utf-8"))
    assert "view:dbo.v_region" not in published["nodes"] and not page.exists()
    assert "view:sales.dim_customer" in published["nodes"]
    assert run(["check"], tmp_path).exit_code == 0


@pytest.mark.parametrize(
    "edit",
    [
        ("ignore_schemas: [dbo]\n", None),
        ("include_schemas: [silver, sales]\n", None),
        (None, ('include: ["**/*.sql"]', 'include: ["**/*.sql"]\n    exclude: ["Views/dbo.v_region.sql"]')),
        (None, ('include: ["**/*.sql"]', 'include: ["Tables/**/*.sql", "Views/sales.*.sql"]')),
        (None, ("database: Dev Warehouse", "database: Another Warehouse")),
    ],
    ids=["ignored schema", "schema not included", "file excluded", "file not included", "not this database"],
)
def test_an_unread_object_outside_what_is_documented_is_not_an_omission(tmp_path: Path, edit):
    from coop_data_doc.coverage import snapshot_omissions

    config_path = estate(tmp_path)
    take(config_path, partial_read())
    assert snapshot_omissions(Config.load(config_path)) == {
        "warehouse": [{**UNREAD_VIEW, "file": UNREAD_FILE}]
    }
    appended, replaced = edit
    text = config_path.read_text(encoding="utf-8") + (appended or "")
    if replaced:
        assert replaced[0] in text
        text = text.replace(*replaced)
    config_path.write_text(text, encoding="utf-8")
    config = Config.load(config_path)
    assert snapshot_omissions(config) == {}
    graph, _, warnings = run_pipeline(config, interactive=False)
    assert graph.coverage["observed"] == "scanned"
    assert not [w for w in warnings if w.category == "snapshot_object_unread"]
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0


def test_the_files_that_were_read_still_parse_beside_an_unread_object(tmp_path: Path):
    """The setup wizard reads its schema choices from this graph."""
    from coop_data_doc.cli import build_graph

    config_path = estate(tmp_path)
    take(config_path, partial_read())
    graph, warnings = build_graph(Config.load(config_path))
    assert {"gold_table:silver.customers", "view:sales.dim_customer"} <= set(graph.nodes)
    assert [w.category for w in warnings if w.file == UNREAD_FILE] == ["snapshot_object_unread"]
    assert graph.coverage["observed"] == "degraded"


def test_the_offline_name_of_an_unread_objects_file_is_the_snapshots(tmp_path: Path):
    from coop_data_doc import coverage

    assert coverage._SNAPSHOT_MANIFEST == live.MANIFEST
    assert {word: folder for folder, word in live._TYPES.values()} == coverage._SNAPSHOT_FOLDERS
    names = ["orders", "ends.", "naïve %", "a/b\\c", 'q"<>:|?*', "tab\there", "trailing ", "Ünï.cödé"]
    for code, (_, word) in live._TYPES.items():
        for schema in names:
            for name in names:
                assert coverage._snapshot_file(schema, name, word) == live.relative_path(schema, name, code)


# --------------------------------------------------------------------------
# issue #137, review round 2: the gaps an independent review found in the gate.
# --------------------------------------------------------------------------


def published_docs(tmp_path: Path) -> dict[str, bytes]:
    docs = tmp_path / "data-docs"
    return {p.relative_to(docs).as_posix(): p.read_bytes() for p in docs.rglob("*") if p.is_file()}


def test_a_snapshot_that_finishes_mid_run_does_not_clear_what_that_run_missed(tmp_path: Path, monkeypatch):
    """The manifest is read once per run. A recovery snapshot that finishes after a
    run's crawl missed the view must not empty that run's omission list."""
    from coop_data_doc import cli, coverage

    config_path = estate(tmp_path)
    take(config_path, whole_read())
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    published = published_docs(tmp_path)
    assert "view:dbo.v_region" in json.loads(published["graph.json"])["nodes"]
    take(config_path, partial_read(), now=NOW + timedelta(days=1))

    real = coverage.snapshot_omissions
    reads = []

    def read(*args):
        found = real(*args)
        reads.append(found)
        if len(reads) == 1:
            # the recovery snapshot finishes here: after this run's crawl (the view's
            # file was not there) and after its first read of the manifest
            take(config_path, whole_read(), now=NOW + timedelta(days=2))
        return found

    monkeypatch.setattr(coverage, "snapshot_omissions", read)
    monkeypatch.setattr(cli, "snapshot_omissions", read, raising=False)

    result = run(["build", "--non-interactive"], tmp_path)
    assert reads == [{"warehouse": [{**UNREAD_VIEW, "file": UNREAD_FILE}]}]  # one read, not two
    assert result.exit_code == 2, result.output
    assert f"scan rejected: snapshot_object_unread: {UNREAD_FILE}" in result.output
    assert published_docs(tmp_path) == published  # the view is not dropped as if deleted

    # The next run starts from the recovered snapshot: one read again, nothing unread.
    assert run(["build", "--non-interactive", "--strict"], tmp_path).exit_code == 0
    assert reads[1:] == [{}]
    assert "view:dbo.v_region" in json.loads(published_docs(tmp_path)["graph.json"])["nodes"]
    assert run(["check"], tmp_path).exit_code == 0
    assert reads[2:] == [{}]


@pytest.mark.parametrize(
    ("second_root", "prefix"),
    [("./live/warehouse", ""), ("./live", "warehouse/")],
    ids=["same folder", "parent folder"],
)
def test_an_unread_object_another_repo_over_the_folder_documents_is_an_omission(
    tmp_path: Path, second_root: str, prefix: str
):
    """The live source's own repo reads only Tables/; a second repo over the same
    folder publishes the views. Its view going unread is still an omission."""
    from coop_data_doc.coverage import snapshot_omissions

    config_path = estate(tmp_path)
    text = config_path.read_text(encoding="utf-8")
    own = '    include: ["**/*.sql"]\n'
    second = f'  views:\n    path: {second_root}\n    include: ["{prefix}Views/**/*.sql"]\n'
    assert own in text
    config_path.write_text(text.replace(own, '    include: ["Tables/**/*.sql"]\n' + second), encoding="utf-8")

    take(config_path, whole_read())
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    published = published_docs(tmp_path)
    nodes = json.loads(published["graph.json"])["nodes"]
    assert nodes["view:dbo.v_region"]["source_file"] == f"{prefix}{UNREAD_FILE}"  # through `views`

    take(config_path, partial_read(), now=NOW + timedelta(days=1))
    config = Config.load(config_path)
    assert snapshot_omissions(config) == {"warehouse": [{**UNREAD_VIEW, "file": UNREAD_FILE}]}
    graph, summary, unread = evidence(config_path)
    assert [(w.file, w.category) for w in unread] == [(UNREAD_FILE, "snapshot_object_unread")]
    # the way out is the repo that reads the file, not the live source's own
    assert "repos.views.exclude" in unread[0].message and "repos.warehouse" not in unread[0].message
    assert graph.coverage["observed"] == "degraded" and summary["complete"] is False
    for args in (["build", "--non-interactive"], ["check"]):
        result = run(args, tmp_path)
        assert result.exit_code == 2, result.output
        assert f"snapshot_object_unread: {UNREAD_FILE}" in result.output
    assert published_docs(tmp_path) == published  # the view's page is not removed

    # Left out of the repo that read it, no configured crawl would read it: not an omission.
    text = config_path.read_text(encoding="utf-8")
    config_path.write_text(
        text.replace(second, second + f'    exclude: ["{prefix}Views/dbo.v_region.sql"]\n'), encoding="utf-8"
    )
    assert snapshot_omissions(Config.load(config_path)) == {}
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    assert "view:dbo.v_region" not in json.loads(published_docs(tmp_path)["graph.json"])["nodes"]


def test_a_manifest_that_cannot_be_opened_is_not_an_empty_unread_list(tmp_path: Path, monkeypatch):
    """The build account reads the SQL files but is denied the manifest. After a
    partial snapshot that must not publish the missing view as a deletion."""
    from coop_data_doc.coverage import snapshot_omissions

    config_path = estate(tmp_path)
    take(config_path, whole_read())
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    published = published_docs(tmp_path)
    assert "view:dbo.v_region" in json.loads(published["graph.json"])["nodes"]
    take(config_path, partial_read(), now=NOW + timedelta(days=1))

    real = Path.read_text

    def denied(self, *args, **kwargs):
        if self.name == live.MANIFEST:
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", denied)
        graph, _, warnings = run_pipeline(Config.load(config_path), interactive=False)
        unreadable = [w for w in warnings if w.category == "file_unreadable"]
        assert [w.file for w in unreadable] == [live.MANIFEST]
        assert "dev_wh" in unreadable[0].message and "Permission denied" in unreadable[0].message
        assert graph.coverage["observed"] == "degraded"
        rejected = f"file_unreadable: {live.MANIFEST}"
        for args in (["build", "--non-interactive"], ["build", "--non-interactive", "--strict"], ["scan"]):
            result = run(args, tmp_path)
            assert result.exit_code == 2 and f"scan rejected: {rejected}" in result.output, result.output
        for args in (["check"], ["check", "--lenient"]):
            result = run(args, tmp_path)
            assert result.exit_code == 2 and f"check: {rejected}" in result.output, result.output
        # the previously published files survive: the view is not silently dropped
        assert published_docs(tmp_path) == published

    # With the manifest readable again the run reports what that snapshot left out.
    result = run(["build", "--non-interactive"], tmp_path)
    assert result.exit_code == 2 and f"snapshot_object_unread: {UNREAD_FILE}" in result.output
    assert published_docs(tmp_path) == published

    # A manifest that is not there at all (never snapshotted) says nothing and is no failure.
    (tmp_path / "live" / "warehouse" / live.MANIFEST).unlink()
    found: list = []
    assert snapshot_omissions(Config.load(config_path), found) == {} and found == []


def test_an_oversized_file_elsewhere_does_not_hide_an_unread_object(tmp_path: Path, monkeypatch):
    """A recorded unread view beside an unrelated oversized SQL file: both are
    reported, by a standalone check and build, and nothing is published."""
    from coop_data_doc import crawler
    from coop_data_doc.cli import build_graph

    config_path = estate(tmp_path)
    text = config_path.read_text(encoding="utf-8")
    config_path.write_text(
        text.replace(
            "live_sources:", '  scripts:\n    path: ./scripts\n    include: ["**/*.sql"]\nlive_sources:'
        ),
        encoding="utf-8",
    )
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "small.sql").write_text("CREATE VIEW dbo.v_small AS SELECT 1 AS x;\n", "utf-8")
    take(config_path, whole_read())
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    published = published_docs(tmp_path)

    take(config_path, partial_read(), now=NOW + timedelta(days=1))
    monkeypatch.setattr(crawler, "MAX_FILE_BYTES", 4096)
    (tmp_path / "scripts" / "big.sql").write_text("-- padding\n" * 500, encoding="utf-8")

    graph, warnings = build_graph(Config.load(config_path))
    gate = [
        (w.category, w.file) for w in warnings if w.category in ("file_too_large", "snapshot_object_unread")
    ]
    assert gate == [("file_too_large", "big.sql"), ("snapshot_object_unread", UNREAD_FILE)]
    assert not graph.nodes  # still a stop before parsing, as for any file the crawl left out
    assert graph.coverage["observed"] == "degraded"

    for args, prefix in (
        (["check"], "check"),
        (["check", "--lenient"], "check"),
        (["build", "--non-interactive"], "scan rejected"),
        (["build", "--non-interactive", "--strict"], "scan rejected"),
    ):
        result = run(args, tmp_path)
        assert result.exit_code == 2, result.output
        assert f"{prefix}: file_too_large: big.sql" in result.output, result.output
        assert f"{prefix}: snapshot_object_unread: {UNREAD_FILE}" in result.output, result.output
    assert published_docs(tmp_path) == published

    # A crawl that itself fails is still the hard stop it was: nothing is parsed.
    def broken_walk(root, **kwargs):
        kwargs["onerror"](PermissionError(13, "denied", str(root)))
        return iter(())

    monkeypatch.setattr(crawler.os, "walk", broken_walk)
    graph, warnings = build_graph(Config.load(config_path))
    assert "crawl_incomplete" in {w.category for w in warnings} and not graph.nodes
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 2
    assert published_docs(tmp_path) == published


# --------------------------------------------------------------------------
# issue #137, review round 3: the crawl and the unread list are one snapshot's.
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [["build", "--non-interactive"], ["build", "--non-interactive", "--strict"], ["scan"], ["check"]],
    ids=["build", "build --strict", "scan", "check"],
)
def test_a_recovery_that_finishes_right_after_the_crawl_does_not_clear_what_the_crawl_missed(
    tmp_path: Path, monkeypatch, args
):
    """The crawl lists the folder of the partial snapshot (no file for the view).
    A recovery snapshot finishes before the run reads the manifest: its empty
    unread list is not about the files that were crawled."""
    from coop_data_doc import cli

    config_path = estate(tmp_path)
    take(config_path, whole_read())
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    published = published_docs(tmp_path)
    assert "view:dbo.v_region" in json.loads(published["graph.json"])["nodes"]
    take(config_path, partial_read(), now=NOW + timedelta(days=1))

    real = cli.crawl
    crawls = []

    def crawl_then_recover(config):
        inventory, warnings = real(config)
        crawls.append({entry.path for entry in inventory.entries if entry.repo_key == "warehouse"})
        if len(crawls) == 1:
            # the recovery snapshot finishes here: immediately after the real crawl
            # returned, before this run reads the manifest's unread list
            take(config_path, whole_read(), now=NOW + timedelta(days=2))
        return inventory, warnings

    monkeypatch.setattr(cli, "crawl", crawl_then_recover)

    result = run(args, tmp_path)
    assert UNREAD_FILE not in crawls[0]  # this run's inventory lacks the view
    folder = tmp_path / "live" / "warehouse"
    assert live.read_manifest(folder)["unread"] == [] and (folder / UNREAD_FILE).is_file()
    assert result.exit_code == 2, result.output
    assert f"crawl_incomplete: {live.MANIFEST}" in result.output, result.output
    assert published_docs(tmp_path) == published  # the view's page survives

    # The next run crawls the recovered snapshot from the start and publishes it.
    assert run(["build", "--non-interactive", "--strict"], tmp_path).exit_code == 0
    assert UNREAD_FILE in crawls[1]
    assert "view:dbo.v_region" in json.loads(published_docs(tmp_path)["graph.json"])["nodes"]
    assert run(["check"], tmp_path).exit_code == 0


def test_the_unread_list_is_refused_when_the_manifest_is_not_the_one_the_crawl_began_under(tmp_path: Path):
    from coop_data_doc.coverage import snapshot_generations, snapshot_omissions

    config_path = estate(tmp_path)
    config = load(config_path)  # the folder is not there before the first snapshot
    listed = {"warehouse": [{**UNREAD_VIEW, "file": UNREAD_FILE}]}

    # No snapshot yet, then the first one finishes while the crawl runs.
    before = snapshot_generations(config)
    assert before == {"dev_wh": None}
    take(config_path, partial_read())
    found: list = []
    assert snapshot_omissions(config, found, before) == {}
    assert [(w.category, w.file) for w in found] == [("crawl_incomplete", live.MANIFEST)]
    assert "dev_wh" in found[0].message and "warehouse" in found[0].message

    # The same manifest on both sides of the crawl: its list is the crawl's.
    before = snapshot_generations(config)
    found = []
    assert snapshot_omissions(config, found, before) == listed and found == []

    # A partial snapshot replaced by a recovery, and a whole one by a partial one.
    take(config_path, whole_read(), now=NOW + timedelta(days=1))
    assert snapshot_omissions(config, found, before) == {}
    assert [w.category for w in found] == ["crawl_incomplete"]
    before = snapshot_generations(config)
    take(config_path, partial_read(), now=NOW + timedelta(days=2))
    found = []
    assert snapshot_omissions(config, found, before) == {}
    assert [w.category for w in found] == ["crawl_incomplete"]

    # Without the crawl's generation (a caller that does not crawl) the list is read as it is.
    assert snapshot_omissions(config) == listed


def test_a_snapshot_whose_last_manifest_write_failed_is_not_a_complete_read(tmp_path: Path, monkeypatch):
    """The writer removed the unread view's file and then failed to write the
    finished manifest. What is left is its pending manifest (no taken_at, no
    server or database, no unread list). A later, separate build must not publish
    the missing view as deleted."""
    from coop_data_doc.cli import build_graph
    from coop_data_doc.coverage import snapshot_omissions

    config_path = estate(tmp_path)
    take(config_path, whole_read())
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    published = published_docs(tmp_path)
    assert "view:dbo.v_region" in json.loads(published["graph.json"])["nodes"]

    folder = tmp_path / "live" / "warehouse"
    real = live.atomic_write_text

    def fail_the_finished_manifest(path, text):
        if Path(path).name == live.MANIFEST and json.loads(text)["taken_at"] is not None:
            raise OSError("disk full")
        real(path, text)

    with monkeypatch.context() as patch:
        patch.setattr(live, "atomic_write_text", fail_the_finished_manifest)
        with pytest.raises(live.LiveError, match="disk full"):
            take(config_path, partial_read(), now=NOW + timedelta(days=1))
    # the view's file is gone already; the manifest is the writer's pending one
    assert not (folder / UNREAD_FILE).exists()
    pending = json.loads((folder / live.MANIFEST).read_text(encoding="utf-8"))
    assert pending["taken_at"] is None and UNREAD_FILE in pending["files"]
    assert not {"server", "database", "unread"} & set(pending)

    # No snapshot is running: this is a standalone run, long after.
    config = Config.load(config_path)
    found: list = []
    assert snapshot_omissions(config, found) == {}
    assert [(w.category, w.file) for w in found] == [("crawl_incomplete", live.MANIFEST)]
    assert "dev_wh" in found[0].message and "did not finish" in found[0].message
    graph, warnings = build_graph(config)
    assert [w.file for w in warnings if w.category == "crawl_incomplete"] == [live.MANIFEST]
    assert graph.coverage["observed"] == "degraded" and not graph.nodes

    rejected = f"crawl_incomplete: {live.MANIFEST}"
    for args in (["build", "--non-interactive"], ["build", "--non-interactive", "--strict"], ["scan"]):
        result = run(args, tmp_path)
        assert result.exit_code == 2 and f"scan rejected: {rejected}" in result.output, result.output
    for args in (["check"], ["check", "--lenient"]):
        result = run(args, tmp_path)
        assert result.exit_code == 2 and f"check: {rejected}" in result.output, result.output
    assert published_docs(tmp_path) == published  # the view's page is still there

    # A snapshot that finishes replaces the pending manifest. The view is still
    # unread, and now that is on record: the ordinary omission.
    take(config_path, partial_read(), now=NOW + timedelta(days=2))
    result = run(["build", "--non-interactive"], tmp_path)
    assert result.exit_code == 2 and f"snapshot_object_unread: {UNREAD_FILE}" in result.output
    assert "crawl_incomplete" not in result.output
    assert published_docs(tmp_path) == published

    # Readable again: the docs build, with the view.
    take(config_path, whole_read(), now=NOW + timedelta(days=3))
    assert run(["build", "--non-interactive", "--strict"], tmp_path).exit_code == 0
    assert "view:dbo.v_region" in json.loads(published_docs(tmp_path)["graph.json"])["nodes"]
    assert run(["check"], tmp_path).exit_code == 0


# --------------------------------------------------------------------------
# issue #137, review round 4: one snapshot is told from the next by the
# generation its manifest carries, not by the manifest's text.
# --------------------------------------------------------------------------


def without_generation(manifest: dict) -> dict:
    return {key: value for key, value in manifest.items() if key != "generation"}


@pytest.mark.parametrize(
    "args",
    [["build", "--non-interactive"], ["build", "--non-interactive", "--strict"], ["scan"], ["check"]],
    ids=["build", "build --strict", "scan", "check"],
)
def test_a_recovery_within_the_second_of_the_snapshot_a_run_began_under_does_not_clear_what_its_crawl_missed(
    tmp_path: Path, monkeypatch, args
):
    """The run takes the manifest of a whole read. A partial snapshot lands before
    its crawl (no file for the view) and a recovery right after it, in the same
    second as the first read: the manifest is the same text again, with an empty
    unread list, but it is not the snapshot the crawl listed."""
    from coop_data_doc import cli

    config_path = estate(tmp_path)
    take(config_path, whole_read())
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    published = published_docs(tmp_path)
    assert "view:dbo.v_region" in json.loads(published["graph.json"])["nodes"]
    folder = tmp_path / "live" / "warehouse"
    began_under = json.loads((folder / live.MANIFEST).read_text(encoding="utf-8"))

    real = cli.crawl
    crawls = []

    def crawl_between_two_snapshots(config):
        first = not crawls
        if first:
            # this run has taken the manifest's generation; its crawl has not begun
            take(config_path, partial_read(), now=NOW + timedelta(milliseconds=300))
        inventory, warnings = real(config)
        crawls.append({entry.path for entry in inventory.entries if entry.repo_key == "warehouse"})
        if first:
            # the recovery finishes right after the crawl, before the manifest is
            # read for its unread list, and within the second of the first read
            take(config_path, whole_read(), now=NOW + timedelta(milliseconds=600))
        return inventory, warnings

    monkeypatch.setattr(cli, "crawl", crawl_between_two_snapshots)

    result = run(args, tmp_path)
    assert UNREAD_FILE not in crawls[0]  # this run's inventory lacks the view
    recovered = json.loads((folder / live.MANIFEST).read_text(encoding="utf-8"))
    assert recovered["unread"] == [] and (folder / UNREAD_FILE).is_file()
    assert without_generation(recovered) == without_generation(began_under)  # the same text otherwise
    assert result.exit_code == 2, result.output
    assert f"crawl_incomplete: {live.MANIFEST}" in result.output, result.output
    assert published_docs(tmp_path) == published  # the view's page survives
    assert recovered["generation"] > began_under["generation"]

    # The next run crawls the recovered snapshot from the start and publishes it.
    assert run(["build", "--non-interactive", "--strict"], tmp_path).exit_code == 0
    assert UNREAD_FILE in crawls[1]
    assert "view:dbo.v_region" in json.loads(published_docs(tmp_path)["graph.json"])["nodes"]
    assert run(["check"], tmp_path).exit_code == 0


def test_every_manifest_a_snapshot_writes_has_a_generation_of_its_own(tmp_path: Path, monkeypatch):
    """Also when the clock does not move between two writes, or steps back."""
    from types import SimpleNamespace

    config_path = workspace(tmp_path)
    folder = tmp_path / "live" / "warehouse"
    real = live.atomic_write_text
    manifests = []

    def record(path, text):
        if Path(path).name == live.MANIFEST:
            manifests.append(json.loads(text))
        real(path, text)

    monkeypatch.setattr(live, "atomic_write_text", record)
    monkeypatch.setattr(live, "time", SimpleNamespace(time_ns=lambda: 1_000))
    take(config_path)
    take(config_path)  # the same database at the same moment
    # each snapshot writes the manifest twice: unfinished first, finished last
    assert [m["taken_at"] for m in manifests] == [None, "2026-11-24T06:00:00Z"] * 2
    assert [m["generation"] for m in manifests] == [1_000, 1_001, 1_002, 1_003]
    assert without_generation(manifests[1]) == without_generation(manifests[3])
    assert live.read_manifest(folder)["generation"] == 1_003

    monkeypatch.setattr(live, "time", SimpleNamespace(time_ns=lambda: 5_000))  # the clock moved on
    take(config_path)
    monkeypatch.setattr(live, "time", SimpleNamespace(time_ns=lambda: 10))  # and was set back
    take(config_path)
    assert [m["generation"] for m in manifests[4:]] == [5_000, 5_001, 5_002, 5_003]

    # Over a manifest an older tool wrote (no generation): the clock.
    legacy = without_generation(live.read_manifest(folder))
    (folder / live.MANIFEST).write_text(json.dumps(legacy, indent=2) + "\n", encoding="utf-8")
    take(config_path)
    assert [m["generation"] for m in manifests[8:]] == [10, 11]


def test_the_unread_list_is_paired_with_the_crawl_by_generation_not_by_manifest_text(tmp_path: Path):
    from coop_data_doc.coverage import snapshot_generations, snapshot_omissions

    config_path = estate(tmp_path)
    take(config_path, partial_read())
    config = Config.load(config_path)
    path = tmp_path / "live" / "warehouse" / live.MANIFEST
    listed = {"warehouse": [{**UNREAD_VIEW, "file": UNREAD_FILE}]}

    # A second snapshot of the same database at the same moment: the same text
    # but for the generation, and not the snapshot the crawl began under.
    first = json.loads(path.read_text(encoding="utf-8"))
    before = snapshot_generations(config)
    assert before == {"dev_wh": first["generation"]}
    take(config_path, partial_read())
    second = json.loads(path.read_text(encoding="utf-8"))
    assert without_generation(second) == without_generation(first)
    found: list = []
    assert snapshot_omissions(config, found, before) == {}
    assert [(w.category, w.file) for w in found] == [("crawl_incomplete", live.MANIFEST)]
    found = []
    assert snapshot_omissions(config, found, snapshot_generations(config)) == listed and found == []

    # A manifest from before the writer numbered them has only its text to go by.
    legacy = json.dumps(without_generation(second), indent=2) + "\n"
    path.write_text(legacy, encoding="utf-8")
    before = snapshot_generations(config)
    assert before == {"dev_wh": legacy}
    assert snapshot_omissions(config, found, before) == listed and found == []
    # ... and is never taken for the numbered one a snapshot then writes over it.
    take(config_path, partial_read())
    assert snapshot_omissions(config, found, before) == {}
    assert [w.category for w in found] == ["crawl_incomplete"]


def test_the_read_date_in_coverage_is_of_the_snapshot_the_unread_list_came_from(tmp_path: Path, monkeypatch):
    """A next-day snapshot finishes right after a run read an empty unread list. It
    leaves every file as it was and lists one new view it could not read. The docs
    that run publishes are of the first snapshot, and say so: not a complete read
    under the date of the partial one."""
    from coop_data_doc import cli

    config_path = estate(tmp_path)
    take(config_path, whole_read())
    folder = tmp_path / "live" / "warehouse"
    files = {k: v for k, v in tree(folder).items() if k != live.MANIFEST}
    next_day = FakeConnection(
        objects=[*ESTATE_OBJECTS, (10, "dbo", "v_new", "V ")],
        modules=[*ESTATE_MODULES, (10, None)],
        dependencies=ESTATE_DEPENDENCIES,
    )

    real = cli.snapshot_omissions
    reads = []

    def read(*args):
        found = real(*args)
        reads.append(found)
        if len(reads) == 1:
            # the next day's snapshot finishes here: after this run read the manifest
            take(config_path, next_day, now=NOW + timedelta(days=1))
        return found

    monkeypatch.setattr(cli, "snapshot_omissions", read)

    result = run(["build", "--non-interactive"], tmp_path)
    assert reads == [{}]
    manifest = live.read_manifest(folder)
    assert manifest["taken_at"] == "2026-11-25T06:00:00Z" and [u["name"] for u in manifest["unread"]] == [
        "v_new"
    ]
    assert {k: v for k, v in tree(folder).items() if k != live.MANIFEST} == files  # no file changed
    assert result.exit_code == 0, result.output
    published = published_docs(tmp_path)
    coverage = json.loads(published["graph.json"])["coverage"]
    assert coverage["observed"] == "scanned"
    assert coverage["sources"]["warehouse"]["live_snapshot"] == "2026-11-24"
    assert "live_snapshot_unread" not in coverage["sources"]["warehouse"]
    index = published["index.md"].decode("utf-8")
    assert "read from the dev database on 2026-11-24" in index and "2026-11-25" not in index

    # The next run reads the later snapshot from the start: its date, and its omission.
    result = run(["build", "--non-interactive"], tmp_path)
    assert reads[1] == {"warehouse": [{**UNREAD_VIEW, "name": "v_new", "file": "Views/dbo.v_new.sql"}]}
    assert result.exit_code == 2, result.output
    assert "scan rejected: snapshot_object_unread: Views/dbo.v_new.sql" in result.output
    assert published_docs(tmp_path) == published
    graph, _, _ = run_pipeline(Config.load(config_path), interactive=False)
    assert graph.coverage["sources"]["warehouse"]["live_snapshot"] == "2026-11-25"
    assert graph.coverage["observed"] == "degraded"


def test_an_unfinished_snapshot_of_one_source_does_not_hide_what_another_source_could_not_read(
    tmp_path: Path, monkeypatch
):
    """Two live sources. One's last snapshot finished and names a view it could not
    read; the other's stopped part way and left its pending manifest. Both are
    reported, by a standalone check and build, and nothing is published."""
    from coop_data_doc import crawler
    from coop_data_doc.cli import build_graph

    config_path = estate(tmp_path)
    text = config_path.read_text(encoding="utf-8")
    text = text.replace(
        "live_sources:", '  lake:\n    path: ./live/lake\n    include: ["**/*.sql"]\nlive_sources:'
    ).replace(
        "output:",
        "  dev_lake:\n    server: example.datawarehouse.fabric.microsoft.com\n"
        "    database: Dev Lakehouse\n    repo: lake\n    environment: dev\noutput:",
    )
    config_path.write_text(text, encoding="utf-8")

    def take_lake(**kwargs):
        conn = FakeConnection(objects=[(1, "bronze", "events", "U ")], modules=[], dependencies=[])
        return live.snapshot_source(load(config_path), "dev_lake", connect=lambda source: conn, **kwargs)

    take(config_path, whole_read())
    take_lake(now=NOW)
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    published = published_docs(tmp_path)
    assert "view:dbo.v_region" in json.loads(published["graph.json"])["nodes"]

    # The warehouse's next read finishes without the view; the lake's does not finish.
    take(config_path, partial_read(), now=NOW + timedelta(days=1))
    real = live.atomic_write_text

    def fail_the_finished_manifest(path, text):
        if Path(path).name == live.MANIFEST and json.loads(text)["taken_at"] is not None:
            raise OSError("disk full")
        real(path, text)

    with monkeypatch.context() as patch:
        patch.setattr(live, "atomic_write_text", fail_the_finished_manifest)
        with pytest.raises(live.LiveError, match="disk full"):
            take_lake(now=NOW + timedelta(days=1))
    assert live.read_manifest(tmp_path / "live" / "lake")["taken_at"] is None
    assert live.read_manifest(tmp_path / "live" / "warehouse")["unread"] == [UNREAD_VIEW]

    graph, warnings = build_graph(Config.load(config_path))
    gate = [
        (w.category, w.file) for w in warnings if w.category in ("crawl_incomplete", "snapshot_object_unread")
    ]
    assert gate == [("crawl_incomplete", live.MANIFEST), ("snapshot_object_unread", UNREAD_FILE)]
    assert "dev_lake" in next(w.message for w in warnings if w.category == "crawl_incomplete")
    assert not graph.nodes  # still a stop before parsing
    assert graph.coverage["observed"] == "degraded"
    assert graph.coverage["sources"]["warehouse"]["live_snapshot_unread"] == [
        {**UNREAD_VIEW, "file": UNREAD_FILE}
    ]

    for args, prefix in (
        (["check"], "check"),
        (["check", "--lenient"], "check"),
        (["build", "--non-interactive"], "scan rejected"),
        (["build", "--non-interactive", "--strict"], "scan rejected"),
        (["scan"], "scan rejected"),
    ):
        result = run(args, tmp_path)
        assert result.exit_code == 2, result.output
        assert f"{prefix}: crawl_incomplete: {live.MANIFEST}" in result.output, result.output
        assert f"{prefix}: snapshot_object_unread: {UNREAD_FILE}" in result.output, result.output
    assert published_docs(tmp_path) == published

    # A crawl that itself fails is still the hard stop it was: it returns at once.
    def broken_walk(root, **kwargs):
        kwargs["onerror"](PermissionError(13, "denied", str(root)))
        return iter(())

    monkeypatch.setattr(crawler.os, "walk", broken_walk)
    graph, warnings = build_graph(Config.load(config_path))
    assert "crawl_incomplete" in {w.category for w in warnings} and not graph.nodes
    assert "snapshot_object_unread" not in {w.category for w in warnings}
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 2
    assert published_docs(tmp_path) == published


# --------------------------------------------------------------------------
# A manifest that is there but corrupt: its unread list is unknown, not empty.
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [b"\xff\xfe{\x00", b"", b"{", b"[]"],
    ids=["invalid-utf8", "empty", "truncated-json", "not-an-object"],
)
def test_a_manifest_that_is_there_but_corrupt_stops_the_run_like_an_unreadable_one(
    tmp_path: Path, content: bytes
):
    from coop_data_doc.coverage import snapshot_generations, snapshot_omissions

    config_path = estate(tmp_path)
    take(config_path, whole_read())
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    published = published_docs(tmp_path)
    assert "view:dbo.v_region" in json.loads(published["graph.json"])["nodes"]
    # The next read leaves the view out; then its manifest is damaged on disk.
    take(config_path, partial_read(), now=NOW + timedelta(days=1))
    manifest = tmp_path / "live" / "warehouse" / live.MANIFEST
    manifest.write_bytes(content)

    graph, _, warnings = run_pipeline(Config.load(config_path), interactive=False)
    unreadable = [w for w in warnings if w.category == "file_unreadable"]
    assert [w.file for w in unreadable] == [live.MANIFEST]
    assert "dev_wh" in unreadable[0].message
    assert graph.coverage["observed"] == "degraded"
    rejected = f"file_unreadable: {live.MANIFEST}"
    for args in (["build", "--non-interactive"], ["build", "--non-interactive", "--strict"], ["scan"]):
        result = run(args, tmp_path)
        assert result.exit_code == 2 and f"scan rejected: {rejected}" in result.output, result.output
    for args in (["check"], ["check", "--lenient"]):
        result = run(args, tmp_path)
        assert result.exit_code == 2 and f"check: {rejected}" in result.output, result.output
    # the view is not published as deleted
    assert published_docs(tmp_path) == published

    # A corrupt manifest before the crawl is never "no manifest" after it.
    config = Config.load(config_path)
    crawled = snapshot_generations(config)
    assert crawled["dev_wh"] is not None
    manifest.unlink()
    found: list = []
    assert snapshot_omissions(config, found, crawled) == {}
    assert [(w.category, w.file) for w in found] == [("crawl_incomplete", live.MANIFEST)]


def test_a_manifest_with_a_utf8_bom_is_read_as_before(tmp_path: Path):
    """Windows tools write a byte-order mark; the manifest still counts."""
    config_path = estate(tmp_path)
    manifest = tmp_path / "live" / "warehouse" / live.MANIFEST
    take(config_path, whole_read())
    manifest.write_bytes(b"\xef\xbb\xbf" + manifest.read_bytes())
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    graph = json.loads((tmp_path / "data-docs" / "graph.json").read_text(encoding="utf-8"))
    assert graph["coverage"]["sources"]["warehouse"]["live_snapshot"] == "2026-11-24"
    published = published_docs(tmp_path)

    # A partial read with a BOM still reports what it left out, exactly as without one.
    take(config_path, partial_read(), now=NOW + timedelta(days=1))
    plain = run(["build", "--non-interactive"], tmp_path)
    manifest.write_bytes(b"\xef\xbb\xbf" + manifest.read_bytes())
    _, summary, unread = evidence(config_path)
    assert [(w.file, w.category) for w in unread] == [(UNREAD_FILE, "snapshot_object_unread")]
    assert summary["complete"] is False
    with_bom = run(["build", "--non-interactive"], tmp_path)
    assert plain.exit_code == with_bom.exit_code == 2
    assert f"scan rejected: snapshot_object_unread: {UNREAD_FILE}" in with_bom.output, with_bom.output
    assert "file_unreadable" not in with_bom.output
    assert published_docs(tmp_path) == published


@pytest.mark.parametrize("case_sensitive", [True, False])
def test_a_filesystem_without_inode_numbers_still_removes_a_dropped_file(monkeypatch, case_sensitive: bool):
    """``os.stat`` reports ``st_ino == 0`` on some filesystems (a Windows fallback,
    some virtual ones). Every file then looks like every other by device and inode,
    so a dropped object's file must not be taken for a current one; and the current
    file is still never unlinked under another spelling of its name."""
    monkeypatch.setattr(live, "atomic_write_text", lambda path, text: path.write_text(text))

    def no_inode(self):
        self._key()  # still FileNotFoundError when nothing is there
        return SimpleNamespace(st_dev=0, st_ino=0)

    monkeypatch.setattr(MemoryPath, "stat", no_inode)
    files = MemoryFiles(case_sensitive)
    monkeypatch.setattr(live, "_writer_lock", lambda *_: contextlib.nullcontext())
    folder = MemoryPath(files)

    def snapshot(catalog: live.Catalog) -> live.SnapshotResult:
        return live.write_snapshot("dev_wh", load_source(), folder, catalog, NOW)

    assert snapshot(_renamed_only_in_case("Widget", "Gadget")).removed == 0

    # Renamed only in case: the current file is never unlinked. Without inode
    # numbers only the case-folded names are left to go by, so the old spelling is
    # taken for the current file and kept (where the filesystem tells the two
    # apart, that leaves the old spelling's file in place: kept, never guessed away).
    renamed = snapshot(_renamed_only_in_case("widget", "gadget"))
    assert renamed.removed == 0 and files.unlinked == []
    assert (folder / "Tables/dbo.widget.sql").read_text() == (
        "CREATE TABLE [dbo].[widget] (\n    [id] int NOT NULL\n);\n"
    )
    assert (folder / "Views/dbo.gadget.sql").exists() and (folder / _STEADY).exists()

    # Dropped: its current file goes, the other objects' files stay.
    catalog = _renamed_only_in_case("widget", "gadget")
    catalog.objects = [o for o in catalog.objects if o[2] != "widget"]
    dropped = snapshot(catalog)
    assert dropped.removed == 1
    assert files.unlinked == ["Tables/dbo.widget.sql"]
    assert not (folder / "Tables/dbo.widget.sql").exists()
    assert (folder / "Views/dbo.gadget.sql").exists() and (folder / _STEADY).exists()


def test_a_current_file_whose_stat_has_no_inode_is_not_unlinked_under_its_old_spelling(monkeypatch):
    """Issue #141: on a filesystem that ignores case, a renamed-only-in-case object's
    old spelling is the current file. If the stat of the new spelling falls back to
    ``st_ino == 0`` (a transient sharing violation on Windows) while the stat of the
    old spelling still reports the real inode, the two must not be taken for two
    files: the current file stays."""
    monkeypatch.setattr(live, "atomic_write_text", lambda path, text: path.write_text(text))
    files = MemoryFiles(case_sensitive=False)
    monkeypatch.setattr(live, "_writer_lock", lambda *_: contextlib.nullcontext())
    folder = MemoryPath(files)

    def snapshot(table: str, view: str) -> live.SnapshotResult:
        return live.write_snapshot("dev_wh", load_source(), folder, _renamed_only_in_case(table, view), NOW)

    assert snapshot("Widget", "Gadget").removed == 0
    real_stat = MemoryPath.stat

    def flaky_stat(self):
        if self.parts[-1:] == ("dbo.widget.sql",):  # the new spelling, exactly
            self._key()
            return SimpleNamespace(st_dev=0, st_ino=0)
        return real_stat(self)

    monkeypatch.setattr(MemoryPath, "stat", flaky_stat)
    renamed = snapshot("widget", "Gadget")
    assert renamed.removed == 0 and files.unlinked == []
    assert (folder / "Tables/dbo.widget.sql").read_text() == (
        "CREATE TABLE [dbo].[widget] (\n    [id] int NOT NULL\n);\n"
    )


def test_snapshot_excludes_other_process_until_final_replace(tmp_path, monkeypatch):
    folder = tmp_path / "warehouse"
    original = live.atomic_write_text
    monkeypatch.setattr(live, "time", SimpleNamespace(time_ns=lambda: 10))
    child = """
from coop_data_doc import live
from pathlib import Path
from datetime import datetime, timezone
import sys
live.time.time_ns = lambda: 1
source = live.LiveSource(server='example', database='Dev', repo='warehouse')
try:
    live.write_snapshot('dev_wh', source, Path(sys.argv[1]), live.Catalog(), datetime.now(timezone.utc))
except live.LiveError as exc:
    assert 'lock' in str(exc), exc
    print('busy')
else:
    print('written')
"""

    def attempt():
        return subprocess.check_output(
            [sys.executable, "-c", child, str(folder)], text=True, timeout=30
        ).strip()

    def replace(path, text):
        if path.name == live.MANIFEST and json.loads(text)["taken_at"]:
            assert attempt() == "busy"
        original(path, text)

    monkeypatch.setattr(live, "atomic_write_text", replace)
    live.write_snapshot("dev_wh", load_source(), folder, live.Catalog(), NOW)
    assert attempt() == "written"
    assert live.read_manifest(folder)["generation"] == 13
