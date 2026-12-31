import io
import json
import zipfile
from pathlib import Path

from coop_data_doc.config import Config, RepoConfig
from coop_data_doc.crawler import FileEntry, FileKind, crawl
from coop_data_doc.graph import LineageGraph, to_json_str
from coop_data_doc.parsers.dax import extract_refs, extract_table_names, extract_whole_row_tables
from coop_data_doc.parsers.mcode import extract_source
from coop_data_doc.parsers.pbir import (
    link_visual_bindings,
    parse_legacy_reports,
    parse_pbir,
    parse_pbir_definitions,
)
from coop_data_doc.parsers.pbix import parse_pbix
from coop_data_doc.parsers.tmdl import parse_tmdl

FIXTURES = Path(__file__).parent / "fixtures"


def pbi_inventory():
    config = Config(
        repos={
            "powerbi": RepoConfig(
                path=str(FIXTURES / "repo_pbi"),
                include=[
                    "**/*.tmdl",
                    "**/*.bim",
                    "**/report.json",
                    "**/visual.json",
                    "**/page.json",
                    "**/definition.pbir",
                    "**/*.pbix",
                ],
            )
        }
    )
    inventory, _ = crawl(config)
    return inventory


def parse_all() -> tuple[LineageGraph, list]:
    graph = LineageGraph()
    inventory = pbi_inventory()
    warnings = parse_tmdl(inventory.by_kind(FileKind.TMDL), graph)
    warnings += parse_pbir(
        inventory.by_kind(FileKind.PBIR_VISUAL),
        inventory.by_kind(FileKind.PBIR_PAGE),
        inventory.by_kind(FileKind.PBIR_REPORT),
        graph,
    )
    warnings += parse_legacy_reports(inventory.by_kind(FileKind.REPORT_JSON_LEGACY), graph)
    warnings += parse_pbir_definitions(inventory.by_kind(FileKind.PBIR_DEFINITION), graph)
    warnings += link_visual_bindings(graph)
    return graph, warnings


def edge_keys(graph: LineageGraph) -> set[tuple[str, str, str]]:
    return {edge.key() for edge in graph.edges}


def parse_all_collapsed() -> tuple[LineageGraph, list]:
    """parse_all() plus the report->model wiring and visual fold, i.e. the final
    report-node shape the renderer sees."""
    from coop_data_doc.parsers.pbir import collapse_visuals, link_reports_to_models

    graph, warnings = parse_all()
    link_reports_to_models(graph)
    collapse_visuals(graph)
    return graph, warnings


# ---- mcode unit tests ------------------------------------------------------


def test_mcode_sql_database():
    ref, sqls = extract_source(
        'let Source = Sql.Database("srv", "gold"), '
        'd = Source{[Schema="sales",Item="dim_customer"]}[Data] in d'
    )
    assert sqls == []
    assert ref.schema_name == "sales"
    assert ref.object_name == "dim_customer"
    assert ref.raw_kind == "sql_database"


def test_mcode_native_query():
    ref, sqls = extract_source(
        'let Source = Sql.Database("srv", "gold"), '
        'q = Value.NativeQuery(Source, "SELECT a FROM sales.v_orders_star") in q'
    )
    assert ref.raw_kind == "native_query"
    assert sqls == ["SELECT a FROM sales.v_orders_star"]


def test_mcode_sql_database_query_option():
    # issue #36: Desktop's "SQL statement" import box generates an options
    # record on the connector itself — same handling as Value.NativeQuery.
    ref, sqls = extract_source(
        'let Source = Sql.Database("srv", "gold", '
        '[Query="SELECT a FROM sales.fact_sales", CommandTimeout=#duration(0,0,5,0)]) in Source'
    )
    assert ref is not None and ref.raw_kind == "native_query"
    assert sqls == ["SELECT a FROM sales.fact_sales"]


def test_mcode_query_option_escaped_quotes_and_parens():
    # "" escapes inside the query are unescaped, and parens inside the SQL
    # string must not truncate the call-span scan.
    ref, sqls = extract_source(
        'let Source = Sql.Database("srv", "gold", '
        '[Query="SELECT COUNT(a) AS ""n"" FROM mart.t WHERE (a > 0)"]) in Source'
    )
    assert ref is not None and ref.raw_kind == "native_query"
    assert sqls == ['SELECT COUNT(a) AS "n" FROM mart.t WHERE (a > 0)']


def test_mcode_query_option_let_bound():
    # the query bound to a `let` variable resolves via the bindings machinery
    ref, sqls = extract_source(
        'let Q = "SELECT a FROM mart.t", Source = Sql.Database("srv", "gold", [Query=Q]) in Source'
    )
    assert ref is not None and ref.raw_kind == "native_query"
    assert sqls == ["SELECT a FROM mart.t"]


def test_mcode_options_record_without_query_still_navigates():
    # an options record WITHOUT Query (e.g. CreateNavigationProperties) must
    # not shadow the navigation-record resolution
    ref, sqls = extract_source(
        'let Source = Sql.Database("srv", "gold", [CreateNavigationProperties=false]), '
        'd = Source{[Schema="sales",Item="dim_customer"]}[Data] in d'
    )
    assert sqls == []
    assert ref is not None and ref.raw_kind == "sql_database"
    assert (ref.schema_name, ref.object_name) == ("sales", "dim_customer")


def test_mcode_lakehouse():
    ref, _ = extract_source(
        "let Source = Lakehouse.Contents(), "
        'w = Source{[Name="gold_lakehouse"]}[Data], '
        't = w{[Name="fact_sales"]}[Data] in t'
    )
    assert ref.raw_kind == "lakehouse"
    assert ref.object_name == "fact_sales"
    assert ref.schema_name == "gold_lakehouse"


def test_mcode_unresolved():
    ref, sqls = extract_source('let Source = OData.Feed("https://x.example") in Source')
    assert ref is None and sqls == []


def test_mcode_let_variable_indirection():
    # the real PBIP template: schema/table bound to `let` variables
    ref, sqls = extract_source(
        "let\n"
        '    LocalTable = "Date",\n'
        '    LocalSchema = "common",\n'
        "    Source = Sql.Database(SQLServer, SQLDatabase),\n"
        "    Data = Source{[Schema=LocalSchema,Item=LocalTable]}[Data]\n"
        "in\n    Data"
    )
    assert sqls == []
    assert ref.raw_kind == "sql_database"
    assert ref.schema_name == "common"
    assert ref.object_name == "date"


def test_mcode_static_calculation_table():
    ref, _ = extract_source(
        "let Source = Table.FromRows(Json.Document(Binary.Decompress("
        'Binary.FromText("i45W", BinaryEncoding.Base64), Compression.Deflate))) in Source'
    )
    assert ref is not None and ref.raw_kind == "static"


# ---- dax unit tests --------------------------------------------------------


def test_extract_table_names_reads_table_arguments():
    # #105: a table named as a table argument, quoted or bare, in any case; never a
    # comment, a string literal, a bracketed name, an unknown word or a VAR's name
    tables = {"orders", "returns", "filter"}
    assert extract_table_names("COUNTROWS(Orders)", tables) == {"orders"}
    assert extract_table_names("SUMX('Orders', 1) + COUNTROWS(FILTER(returns, TRUE()))", tables) == {
        "orders",
        "returns",
        "filter",  # a word spelled like a table counts: it errs toward used
    }
    assert extract_table_names("SUM(Orders[Id]) // Returns", tables) == {"orders"}
    assert extract_table_names('"Orders" & [Returns] /* Orders */', tables) == set()
    assert extract_table_names("VAR Orders = 1 RETURN Orders + COUNTROWS(Returns)", tables) == {"returns"}
    assert extract_table_names("COUNTROWS('O''Brien')", {"obrien"}) == {"obrien"}


def test_dax_refs():
    measures, tables = extract_refs("DIVIDE([Total Sales], fact_sales[order_total])")
    assert measures == {"Total Sales"}
    assert tables == {"fact_sales"}


def test_dax_quoted_table_and_strings_ignored():
    measures, tables = extract_refs(
        "IF('My Table'[flag] = \"[Not A Ref]\", [Real Measure], 0) // [comment ref]"
    )
    assert measures == {"Real Measure"}
    assert tables == {"my table"}


def test_dax_comment_marker_inside_string_does_not_corrupt_refs():
    """'//' inside a string literal (URLs, doc links) must not be treated as a
    comment: stripping it unbalances the quotes, hides real measure refs, and
    leaks string contents as phantom table candidates."""
    measures, tables = extract_refs(
        'VAR url = "https://contoso.com/help"\n'
        'VAR note = "see [Internal Note] for details"\n'
        "RETURN [Total Sales] + 0"
    )
    assert measures == {"Total Sales"}
    assert "Internal Note" not in measures
    assert "see" not in tables and "return" not in tables


def test_dax_escaped_quotes_and_keyword_before_bracket():
    # a "" escape inside a string must not flip which text counts as code,
    # and a keyword like RETURN before [X] is a measure ref, not table RETURN
    measures, tables = extract_refs('VAR t = "say ""hi"" [Nope]" RETURN [Net Total]')
    assert measures == {"Net Total"}
    assert tables == set()


def test_dax_leading_measure_reference_detected():
    # A [Measure] at the START of the expression (nothing before '[') was dropped because
    # `"" in "_')]"` is True in Python, so a measure used only via `[Ref] * x` looked unused.
    measures, tables = extract_refs("[Total Sales] * 1.1")
    assert measures == {"Total Sales"}
    assert tables == set()
    # a leading measure and a following Table[Column] are still told apart
    measures2, tables2 = extract_refs("[Leading Measure] + fact_sales[order_total]")
    assert measures2 == {"Leading Measure"}
    assert tables2 == {"fact_sales"}


def test_measure_referenced_by_another_measure_is_not_flagged_unused():
    # End-to-end: a measure whose only consumer references it at the start of a DAX
    # expression must count as USED, not shown as a dead measure.
    from coop_data_doc.graph.model import Edge, EdgeType, Node, NodeType
    from coop_data_doc.parsers.dax import link_measures
    from coop_data_doc.render.markdown import _used_measure_ids

    g = LineageGraph()
    g.add_node(Node(id="semantic_model:x", node_type=NodeType.SEMANTIC_MODEL, name="x", schema_name="x"))
    g.add_node(
        Node(
            id="measure:x.base",
            node_type=NodeType.MEASURE,
            name="base",
            schema_name="x",
            metadata={"dax": "SUM(t[c])"},
        )
    )
    g.add_node(
        Node(
            id="measure:x.derived",
            node_type=NodeType.MEASURE,
            name="derived",
            schema_name="x",
            metadata={"dax": "[base] * 1.1"},
        )
    )
    g.add_node(
        Node(
            id="measure:x.shown",
            node_type=NodeType.MEASURE,
            name="shown",
            schema_name="x",
            metadata={"dax": ""},
        )
    )
    g.add_node(Node(id="report:r", node_type=NodeType.REPORT, name="r"))
    g.add_edge(Edge(source_id="report:r", target_id="measure:x.shown", edge_type=EdgeType.VISUALIZES))
    link_measures(g, "x")
    used = _used_measure_ids(g)
    assert ("measure:x.derived", "measure:x.base", "references") in edge_keys(g)
    assert "measure:x.base" in used  # referenced by `derived` -> USED (was wrongly unused)
    assert "measure:x.shown" in used  # shown in a report -> USED
    assert "measure:x.derived" not in used  # nothing references it -> correctly unused


# ---- TMDL model ------------------------------------------------------------


def test_tmdl_model_structure():
    graph, _ = parse_all()
    assert "semantic_model:sales" in graph.nodes
    for table in ("dim_customer", "fact_sales", "orders_native", "ext_unresolved"):
        node_id = f"pbi_table:sales.{table}"
        assert node_id in graph.nodes
        assert (node_id, "semantic_model:sales", "feeds") in edge_keys(graph)
    columns = {c.name: c.data_type for c in graph.nodes["pbi_table:sales.dim_customer"].columns}
    assert columns == {"customer_id": "int64", "customer_name": "string"}
    # relationships come from two files: the active one from model.tmdl
    # (older style) and the inactive one from a dedicated relationships.tmdl
    # (current Power BI default), merged and sorted by (from, to).
    relationships = graph.nodes["semantic_model:sales"].metadata["relationships"]
    assert relationships == [
        {
            "from": "fact_sales.customer_id",
            "to": "dim_customer.customer_id",
            "active": True,
            "bidirectional": False,
            "from_cardinality": "many",
            "to_cardinality": "one",
        },
        {
            "from": "fact_sales.order_id",
            "to": "orders_native.order_id",
            "active": False,
            "bidirectional": False,
            "from_cardinality": "many",
            "to_cardinality": "one",
        },
    ]


def test_tmdl_relationships_without_model_file(tmp_path):
    # an export with relationships.tmdl but NO model.tmdl: relationships are
    # still collected, and the model's source_file falls back to it
    from coop_data_doc.parsers.tmdl import parse_tmdl

    defn = tmp_path / "Solo.SemanticModel" / "definition"
    (defn / "tables").mkdir(parents=True)
    (defn / "relationships.tmdl").write_text(
        "relationship abc\n\tfromColumn: fact.k\n\ttoColumn: dim.k\n", encoding="utf-8"
    )
    (defn / "tables" / "fact.tmdl").write_text("table fact\n\tcolumn k\n", encoding="utf-8")
    config = Config(repos={"pbi": RepoConfig(path=str(tmp_path), include=["**/*.tmdl"])})
    inventory, _ = crawl(config)
    g = LineageGraph()
    parse_tmdl(inventory.by_kind(FileKind.TMDL), g)
    model = g.nodes["semantic_model:solo"]
    assert model.metadata["relationships"] == [
        {
            "from": "fact.k",
            "to": "dim.k",
            "active": True,
            "bidirectional": False,
            "from_cardinality": "many",
            "to_cardinality": "one",
        }
    ]
    assert model.source_file.endswith("relationships.tmdl")


def test_tmdl_relationship_cardinality(tmp_path):
    # issue #147: fromCardinality/toCardinality are kept (TOM defaults many/one)
    defn = tmp_path / "Card.SemanticModel" / "definition"
    (defn / "tables").mkdir(parents=True)
    (defn / "relationships.tmdl").write_text(
        "relationship r1\n\tfromColumn: fact.k\n\ttoColumn: dim.k\n\n"
        "relationship r2\n\tfromCardinality: many\n\ttoCardinality: many\n"
        "\tcrossFilteringBehavior: bothDirections\n\tfromColumn: fact.b\n\ttoColumn: bridge.b\n\n"
        "relationship r3\n\tfromCardinality: one\n\tfromColumn: fact.x\n\ttoColumn: ext.x\n",
        encoding="utf-8",
    )
    (defn / "tables" / "fact.tmdl").write_text("table fact\n\tcolumn k\n", encoding="utf-8")
    config = Config(repos={"pbi": RepoConfig(path=str(tmp_path), include=["**/*.tmdl"])})
    inventory, _ = crawl(config)
    g = LineageGraph()
    parse_tmdl(inventory.by_kind(FileKind.TMDL), g)
    cards = {
        rel["to"]: (rel["from_cardinality"], rel["to_cardinality"], rel["bidirectional"])
        for rel in g.nodes["semantic_model:card"].metadata["relationships"]
    }
    assert cards == {
        "dim.k": ("many", "one", False),
        "bridge.b": ("many", "many", True),
        "ext.x": ("one", "one", False),
    }


def test_tmdl_calculated_column_kept_and_does_not_corrupt_previous(tmp_path):
    # issue #8: `column Name = <DAX>` (a calculated column) must appear in the contract
    # with its OWN dataType, and its property lines must not bleed into the prior column.
    from coop_data_doc.parsers.tmdl import parse_tmdl

    defn = tmp_path / "Calc.SemanticModel" / "definition"
    (defn / "tables").mkdir(parents=True)
    (defn / "tables" / "Sales.tmdl").write_text(
        "table Sales\n"
        "\tcolumn Amount\n"
        "\t\tdataType: decimal\n"
        "\t\tsummarizeBy: sum\n"
        "\n"
        "\tcolumn Margin = [Amount] - [Cost]\n"
        "\t\tdataType: double\n"
        "\n"
        "\tcolumn MultiLine =\n"
        "\t\t\tIF(\n"
        "\t\t\t\t[Amount] > 0,\n"
        "\t\t\t\t[Amount],\n"
        "\t\t\t\t0\n"
        "\t\t\t)\n"
        "\t\tdataType: int64\n",
        encoding="utf-8",
    )
    config = Config(repos={"pbi": RepoConfig(path=str(tmp_path), include=["**/*.tmdl"])})
    inventory, _ = crawl(config)
    g = LineageGraph()
    parse_tmdl(inventory.by_kind(FileKind.TMDL), g)
    table = g.nodes["pbi_table:calc.sales"]
    cols = {c.name: c for c in table.columns}
    assert set(cols) == {"amount", "margin", "multiline"}  # all three present, none dropped
    assert cols["amount"].data_type == "decimal"  # NOT overwritten by Margin's dataType
    assert cols["margin"].data_type == "double"
    assert cols["multiline"].data_type == "int64"  # a multi-line expr didn't corrupt state
    assert "CALCULATED" in cols["margin"].constraints
    assert "CALCULATED" in cols["multiline"].constraints
    assert "CALCULATED" not in cols["amount"].constraints  # a plain column is not tagged


def _parse_one_tmdl_table(tmp_path, model: str, text: str):
    defn = tmp_path / f"{model}.SemanticModel" / "definition"
    (defn / "tables").mkdir(parents=True)
    (defn / "tables" / "t.tmdl").write_text(text, encoding="utf-8")
    config = Config(repos={"pbi": RepoConfig(path=str(tmp_path), include=["**/*.tmdl"])})
    inventory, _ = crawl(config)
    g = LineageGraph()
    warnings = parse_tmdl(inventory.by_kind(FileKind.TMDL), g)
    return g, warnings


def test_tmdl_bare_property_ends_the_expression_and_marks_hidden(tmp_path):
    # issue #144: `isHidden` with no value (= true) and `annotation …` lines are
    # properties, not more DAX; the bare form still marks the column hidden
    g, _ = _parse_one_tmdl_table(
        tmp_path,
        "Sales",
        "table Fact\n"
        "\tcolumn CustKey\n"
        "\t\tdataType: int64\n"
        "\t\tisHidden\n"
        "\n"
        "\tcolumn Shown\n"
        "\t\tdataType: int64\n"
        "\t\tisHidden: false\n"
        "\n"
        "\tmeasure 'Total A' = SUM(Fact[A])\n"
        "\t\tisHidden\n"
        "\t\tformatString: 0\n"
        "\n"
        "\tmeasure 'Total B' = SUM(Fact[A])\n"
        '\t\tannotation PBI_FormatHint = {"isGeneralNumber":true}\n'
        "\n"
        "\tmeasure 'Total C' =\n"
        "\t\t\tVAR isActive = SUM(Fact[A]) > 0\n"
        "\t\t\tRETURN\n"
        "\t\t\t\tisActive\n"
        "\t\tisHidden\n"
        "\t\tchangedProperty = IsHidden\n"
        "\n"
        "\tcolumn Calc = [A] * 2\n"
        "\t\tisHidden\n"
        "\t\tdataType: double\n",
    )
    assert g.nodes["measure:sales.total a"].metadata["dax"] == "SUM(Fact[A])"
    assert g.nodes["measure:sales.total b"].metadata["dax"] == "SUM(Fact[A])"
    # a bare identifier at the body's own depth is DAX, not a property
    assert (
        g.nodes["measure:sales.total c"].metadata["dax"]
        == "VAR isActive = SUM(Fact[A]) > 0\nRETURN\nisActive"
    )
    table = g.nodes["pbi_table:sales.fact"]
    assert table.metadata["calculated_columns"]["calc"] == "[A] * 2"
    assert table.metadata["hidden_columns"] == ["calc", "custkey"]
    assert {c.name: c.data_type for c in table.columns}["calc"] == "double"


def test_tmdl_expression_body_ends_only_on_real_tmdl_lines(tmp_path):
    # issue #144 follow-up: a `kpi` child object ends the body like a bare boolean;
    # a DAX line that only starts with a TMDL keyword (`annotation[V]`) stays DAX; a
    # VAR returned shallower than the expression's first line is still DAX
    g, _ = _parse_one_tmdl_table(
        tmp_path,
        "Sales",
        "table Fact\n"
        "\tmeasure 'With KPI' = SUM(Fact[A])\n"
        "\t\tkpi\n"
        "\t\t\ttargetExpression = 100\n"
        "\t\t\tstatusExpression =\n"
        "\t\t\t\t\tVAR x = 1\n"
        "\t\t\t\t\tRETURN x\n"
        "\n"
        "\tmeasure 'Annotation table' =\n"
        "\t\t\tSUMX(\n"
        "\t\t\t\tannotation,\n"
        "\t\t\t\tannotation[V])\n"
        "\t\tlineageTag: x\n"
        "\n"
        "\tmeasure 'Shallow return' =\n"
        "\t\t\t\tVAR isOk = 1\n"
        "\t\t\tRETURN\n"
        "\t\t\tisOk\n"
        "\t\tisHidden\n"
        "\n"
        "\tcolumn Calc = [A] * 2\n"
        "\t\tvariation Variation\n"
        "\t\t\tisDefault\n"
        "\t\t\trelationship: r1\n",
    )
    assert g.nodes["measure:sales.with kpi"].metadata["dax"] == "SUM(Fact[A])"
    assert g.nodes["measure:sales.annotation table"].metadata["dax"] == "SUMX(\nannotation,\nannotation[V])"
    assert g.nodes["measure:sales.shallow return"].metadata["dax"] == "VAR isOk = 1\nRETURN\nisOk"
    table = g.nodes["pbi_table:sales.fact"]
    assert table.metadata["calculated_columns"]["calc"] == "[A] * 2"


def test_tmdl_escaped_quotes_in_names(tmp_path):
    # issue #145: TMDL escapes a quote inside a quoted name by doubling it
    g, warnings = _parse_one_tmdl_table(
        tmp_path,
        "Sales",
        "table 'Bob''s'\n"
        "\tcolumn A\n"
        "\t\tdataType: int64\n"
        "\n"
        "\tmeasure 'Bob''s total' = SUM('Bob''s'[A])\n"
        "\t\tformatString: 0\n"
        "\n"
        "\tcolumn 'Order ''Date'''\n"
        "\t\tdataType: dateTime\n"
        "\tcolumn Next\n"
        "\t\tdataType: string\n",
    )
    assert not warnings
    table = next(n for n in g.nodes.values() if n.id.startswith("pbi_table:"))
    assert table.display_name == "Bob's"
    measure = next(n for n in g.nodes.values() if n.id.startswith("measure:"))
    assert measure.display_name == "Bob's total"
    assert measure.metadata["dax"] == "SUM('Bob''s'[A])"
    assert {c.name: c.data_type for c in table.columns} == {
        "a": "int64",
        "order date": "dateTime",
        "next": "string",
    }


def test_tmdl_unreadable_object_header_warns(tmp_path):
    # issue #145: a measure/column header no pattern reads is reported, never dropped
    # silently; a hierarchy level's `column: X` property is not a header
    g, warnings = _parse_one_tmdl_table(
        tmp_path,
        "Sales",
        "table Fact\n"
        "\tmeasure 'Unterminated name = SUM(Fact[A])\n"
        "\thierarchy H\n"
        "\t\tlevel Year\n"
        "\t\t\tcolumn: Year\n",
    )
    assert [w.category for w in warnings] == ["tmdl_parse"]
    assert "line 2" in warnings[0].message and "measure" in warnings[0].message
    assert not any(n.id.startswith("measure:") for n in g.nodes.values())


def test_tmdl_sibling_block_property_does_not_reach_the_previous_column(tmp_path):
    # a hierarchy's bare `isHidden` belongs to the hierarchy: the column above it stays
    # visible, so the table is not a measure-only table
    g, warnings = _parse_one_tmdl_table(
        tmp_path,
        "Sales",
        "table T\n"
        "\tcolumn A\n"
        "\t\tdataType: string\n"
        "\t\tsourceColumn: A\n"
        "\n"
        "\thierarchy H\n"
        "\t\tisHidden\n"
        "\t\tdataType: int64\n"
        "\n"
        "\t\tlevel L\n"
        "\t\t\tcolumn: A\n"
        "\n"
        "\tmeasure 'Z' = SUM(T[A])\n",
    )
    assert not warnings
    table = g.nodes["pbi_table:sales.t"]
    assert "hidden_columns" not in table.metadata
    assert "measure_table" not in table.metadata
    assert {c.name: c.data_type for c in table.columns} == {"a": "string"}


def test_tmdl_hidden_column_stays_hidden_and_still_makes_a_measure_table(tmp_path):
    g, warnings = _parse_one_tmdl_table(
        tmp_path,
        "Sales",
        "table T\n"
        "\tcolumn A\n"
        "\t\tdataType: string\n"
        "\t\tisHidden\n"
        "\t\tsourceColumn: A\n"
        "\n"
        "\thierarchy H\n"
        "\t\tlevel L\n"
        "\t\t\tcolumn: A\n"
        "\n"
        "\tmeasure 'Z' = SUM(T[A])\n",
    )
    assert not warnings
    table = g.nodes["pbi_table:sales.t"]
    assert table.metadata["hidden_columns"] == ["a"]
    assert table.metadata["measure_table"] is True


def test_tmdl_variation_block_property_does_not_reach_its_column(tmp_path):
    # a `variation` child block's own lines are not the column's properties; a column
    # property written after the block still is
    g, warnings = _parse_one_tmdl_table(
        tmp_path,
        "Sales",
        "table T\n"
        "\tcolumn Date\n"
        "\t\tdataType: dateTime\n"
        "\t\tsourceColumn: Date\n"
        "\n"
        "\t\tvariation Variation\n"
        "\t\t\tisDefault\n"
        "\t\t\tisHidden\n"
        "\t\t\tdataType: string\n"
        "\t\t\trelationship: r1\n"
        "\n"
        "\tcolumn Later\n"
        "\t\tvariation Variation\n"
        "\t\t\tisDefault\n"
        "\t\t\tisHidden\n"
        "\n"
        "\t\tdataType: int64\n"
        "\n"
        "\tmeasure 'Z' = SUM(T[A])\n",
    )
    assert not warnings
    table = g.nodes["pbi_table:sales.t"]
    assert "hidden_columns" not in table.metadata
    assert "measure_table" not in table.metadata
    assert {c.name: c.data_type for c in table.columns} == {"date": "dateTime", "later": "int64"}


def _tmdl_measure_dax(tmp_path, *measure_lines: str) -> str:
    """The stored DAX of the one measure in a table `Fact` made of these lines."""
    g, warnings = _parse_one_tmdl_table(tmp_path, "Sales", "table Fact\n" + "".join(measure_lines))
    assert not warnings
    (measure,) = [n for n in g.nodes.values() if n.id.startswith("measure:")]
    assert "hidden_columns" not in g.nodes["pbi_table:sales.fact"].metadata
    return measure.metadata["dax"]


def test_tmdl_bare_word_deeper_than_the_properties_is_dax(tmp_path):
    # the VAR returned on its own line sits deeper than a property can: it is DAX even
    # when the expression starts on the header line; the `isHidden` after it is not
    dax = _tmdl_measure_dax(
        tmp_path,
        "\tmeasure 'X' = VAR isActive = 1 RETURN\n",
        "\t\t\tisActive\n",
        "\t\tisHidden\n",
    )
    assert dax == "VAR isActive = 1 RETURN\nisActive"


def test_tmdl_bare_property_after_a_closing_bracket_at_property_depth(tmp_path):
    # the `)` at property depth closes the expression; the bare `isHidden` under it is
    # the measure's property, not one more DAX line
    dax = _tmdl_measure_dax(
        tmp_path,
        "\tmeasure 'X' = CALCULATE(\n",
        "\t\t\tSUM(Fact[A]),\n",
        "\t\t\tFact[B] = 1\n",
        "\t\t)\n",
        "\t\tisHidden\n",
    )
    assert dax == "CALCULATE(\nSUM(Fact[A]),\nFact[B] = 1\n)"


def test_tmdl_kpi_after_a_closing_bracket_at_body_depth_stays_a_child_object(tmp_path):
    dax = _tmdl_measure_dax(
        tmp_path,
        "\tmeasure 'X' = CALCULATE(\n",
        "\t\t\tSUM(Fact[A]),\n",
        "\t\t\tFact[B] = 1\n",
        "\t\t\t)\n",
        "\t\tkpi\n",
        "\t\t\ttargetExpression = 100\n",
        "\t\t\tstatusExpression = IF([X] > 100, 1, 0)\n",
    )
    assert dax == "CALCULATE(\nSUM(Fact[A]),\nFact[B] = 1\n)"


def test_tmdl_expression_common_shapes_unchanged(tmp_path):
    # the usual hand-formatted shape: body one level deeper, `)` back at property depth
    dax = _tmdl_measure_dax(
        tmp_path,
        "\tmeasure X = CALCULATE(\n",
        "\t\t\tSUM(Fact[A]),\n",
        "\t\t\tFact[B] = 1\n",
        "\t\t)\n",
        "\t\tformatString: 0\n",
        "\t\tlineageTag: x\n",
    )
    assert dax == "CALCULATE(\nSUM(Fact[A]),\nFact[B] = 1\n)"


def test_tmdl_expression_starting_on_the_line_after_the_header(tmp_path):
    dax = _tmdl_measure_dax(
        tmp_path,
        "\tmeasure X =\n",
        "\t\t\tVAR isBig = SUM(Fact[A]) > 10\n",
        "\t\t\tRETURN\n",
        "\t\t\t\tIF(\n",
        "\t\t\t\t\tisBig,\n",
        "\t\t\t\t\t1\n",
        "\t\t\t\t)\n",
        "\t\tisHidden\n",
        "\t\tformatString: 0\n",
    )
    assert dax == "VAR isBig = SUM(Fact[A]) > 10\nRETURN\nIF(\nisBig,\n1\n)"


def test_tmdl_property_like_line_inside_an_open_bracket_is_dax(tmp_path):
    # while a bracket of the expression is open, a line at property depth continues it
    # whatever it looks like; once the bracket closes, the next bare property ends it
    dax = _tmdl_measure_dax(
        tmp_path,
        "\tmeasure 'X' = IF(\n",
        "\t\tisActive\n",
        "\t\t, 1, 0)\n",
        "\t\tisHidden\n",
    )
    assert dax == "IF(\nisActive\n, 1, 0)"


def test_tmdl_brackets_in_strings_comments_and_names_do_not_keep_the_expression_open(tmp_path):
    dax = _tmdl_measure_dax(
        tmp_path,
        "\tmeasure 'X' = \"(\" & [Rate (%] & 'T ('[A] -- note (\n",
        '\t\t\t& "[" /* { */ // (\n',
        "\t\tisHidden\n",
        "\t\tformatString: 0\n",
    )
    assert dax == '"(" & [Rate (%] & \'T (\'[A] -- note (\n& "[" /* { */ // ('


def test_tmdl_space_indented_expression_still_ends_at_its_properties(tmp_path):
    # a file indented with spaces: the property depth is one level under the header,
    # not one character
    dax = _tmdl_measure_dax(
        tmp_path,
        "    measure X = CALCULATE(\n",
        "            SUM(Fact[A])\n",
        "        )\n",
        "        isHidden\n",
        "        formatString: 0\n",
    )
    assert dax == "CALCULATE(\nSUM(Fact[A])\n)"


def test_tmdl_measure_without_an_expression_is_kept(tmp_path):
    # a measure header with no `=` is valid TMDL (an empty expression): the measure is
    # documented with empty DAX and nothing is reported
    g, warnings = _parse_one_tmdl_table(
        tmp_path,
        "Sales",
        "table Fact\n"
        "\tcolumn A\n"
        "\t\tdataType: int64\n"
        "\n"
        "\tmeasure 'Blank'\n"
        "\t\tformatString: 0\n"
        "\n"
        "\tmeasure Bare\n"
        "\t\tisHidden\n"
        "\n"
        "\tmeasure 'After' = SUM(Fact[A])\n"
        "\t\tformatString: 0\n",
    )
    assert not warnings
    blank = g.nodes["measure:sales.blank"]
    assert blank.display_name == "Blank"
    assert blank.metadata["dax"] == "" and blank.metadata["home_table"] == "pbi_table:sales.fact"
    assert g.nodes["measure:sales.bare"].metadata["dax"] == ""
    assert g.nodes["measure:sales.after"].metadata["dax"] == "SUM(Fact[A])"
    table = g.nodes["pbi_table:sales.fact"]
    assert "hidden_columns" not in table.metadata and "measure_table" not in table.metadata


def test_tmdl_malformed_measure_header_without_an_expression_still_warns(tmp_path):
    g, warnings = _parse_one_tmdl_table(
        tmp_path,
        "Sales",
        "table Fact\n\tmeasure 'Bad name\n\t\tformatString: 0\n\tmeasure Two Words\n",
    )
    assert [w.category for w in warnings] == ["tmdl_parse", "tmdl_parse"]
    assert "line 2" in warnings[0].message and "line 4" in warnings[1].message
    assert not any(n.id.startswith("measure:") for n in g.nodes.values())


def test_tmdl_unterminated_quoted_name_is_not_taken_as_a_bare_name(tmp_path):
    # a name that opens a quote and never closes it is unreadable: it warns, and no
    # object named with the stray quote is documented
    g, warnings = _parse_one_tmdl_table(
        tmp_path,
        "Sales",
        "expression 'Unterminated = 1\n"
        "expression Good = 2\n"
        "table Fact\n"
        "\tcolumn A\n"
        "\t\tdataType: int64\n"
        "\tmeasure 'Unterminated = SUM(Fact[A])\n"
        "\tmeasure 'NoExpression\n"
        "\tcolumn 'Unterminated\n"
        "\t\tdataType: string\n",
    )
    assert [w.category for w in warnings] == ["tmdl_parse"] * 3
    assert [w.message.split(":")[0] for w in warnings] == ["line 6", "line 7", "line 8"]
    assert not any(n.id.startswith("measure:") for n in g.nodes.values())
    table = g.nodes["pbi_table:sales.fact"]
    assert {c.name: c.data_type for c in table.columns} == {"a": "int64"}
    assert g.nodes["semantic_model:sales"].metadata["expressions"] == {"good": "2"}


def test_tmdl_bare_name_stops_at_the_equals_sign(tmp_path):
    # `column Calc=1` is a calculated column `Calc`, not a plain column named `Calc=1`
    g, warnings = _parse_one_tmdl_table(
        tmp_path,
        "Sales",
        "expression Rate=3\n"
        "table Fact\n"
        "\tcolumn Calc=1\n"
        "\t\tdataType: int64\n"
        "\tcolumn 'A = B'\n"
        "\t\tdataType: string\n"
        "\tmeasure Total=SUM(Fact[Calc])\n"
        "\tmeasure 'C = D' = 1\n",
    )
    assert not warnings
    table = g.nodes["pbi_table:sales.fact"]
    assert {c.name: c.data_type for c in table.columns} == {"calc": "int64", "a = b": "string"}
    assert table.metadata["calculated_columns"] == {"calc": "1"}
    assert g.nodes["measure:sales.total"].metadata["dax"] == "SUM(Fact[Calc])"
    assert g.nodes["measure:sales.c = d"].metadata["dax"] == "1"
    assert g.nodes["semantic_model:sales"].metadata["expressions"] == {"rate": "3"}


def test_tmdl_child_block_body_lines_are_not_object_headers(tmp_path):
    # DAX lines inside a `kpi` or `formatStringDefinition` body that start with the
    # word `measure` or `column` are not unreadable measure/column headers
    g, warnings = _parse_one_tmdl_table(
        tmp_path,
        "Sales",
        "table Fact\n"
        "\tmeasure 'With KPI' = SUM(Fact[A])\n"
        "\t\tkpi\n"
        "\t\t\ttargetExpression = 100\n"
        "\t\t\tstatusExpression =\n"
        "\t\t\t\t\tVAR measure = [With KPI]\n"
        "\t\t\t\t\tVAR column = 100\n"
        "\t\t\t\t\tRETURN\n"
        "\t\t\t\t\t\tIF(\n"
        "\t\t\t\t\t\t\tmeasure > column,\n"
        "\t\t\t\t\t\t\t1,\n"
        "\t\t\t\t\t\t\t0\n"
        "\t\t\t\t\t\t)\n"
        "\n"
        "\tmeasure 'Formatted' = SUM(Fact[A])\n"
        "\t\tformatStringDefinition =\n"
        "\t\t\t\tVAR column = SELECTEDVALUE(Fact[Fmt])\n"
        "\t\t\t\tRETURN\n"
        '\t\t\t\t\tcolumn & "0"\n'
        "\t\tlineageTag: x\n",
    )
    assert not warnings
    assert g.nodes["measure:sales.with kpi"].metadata["dax"] == "SUM(Fact[A])"
    assert g.nodes["measure:sales.formatted"].metadata["dax"] == "SUM(Fact[A])"
    assert sorted(n.id for n in g.nodes.values() if n.id.startswith("measure:")) == [
        "measure:sales.formatted",
        "measure:sales.with kpi",
    ]
    assert g.nodes["pbi_table:sales.fact"].columns == []


def test_tmdl_calculation_item_body_lines_are_not_object_headers(tmp_path):
    g, warnings = _parse_one_tmdl_table(
        tmp_path,
        "Sales",
        "table 'Time Intelligence'\n"
        "\tcalculationGroup\n"
        "\t\tprecedence: 1\n"
        "\n"
        "\t\tcalculationItem Current = SELECTEDMEASURE()\n"
        "\n"
        "\t\tcalculationItem Doubled =\n"
        "\t\t\t\tVAR measure = SELECTEDMEASURE()\n"
        "\t\t\t\tRETURN\n"
        "\t\t\t\t\tmeasure * 2\n"
        "\n"
        "\tcolumn Name\n"
        "\t\tdataType: string\n",
    )
    assert not warnings
    assert not any(n.id.startswith("measure:") for n in g.nodes.values())
    table = g.nodes["pbi_table:sales.time intelligence"]
    assert {c.name: c.data_type for c in table.columns} == {"name": "string"}


def test_tmdl_level_column_property_with_a_space_before_the_colon(tmp_path):
    # `column : Year` in a hierarchy level is the level's property, as `column: Year` is;
    # a header no pattern reads, at the table's child depth, still warns (tabs or spaces)
    g, warnings = _parse_one_tmdl_table(
        tmp_path,
        "Sales",
        "table Fact\n"
        "\tcolumn Year\n"
        "\t\tdataType: int64\n"
        "\thierarchy H\n"
        "\t\tlevel Year\n"
        "\t\t\tcolumn : Year\n"
        "\tmeasure 'Unterminated name = SUM(Fact[A])\n"
        "\tcolumn 'Bad name\n"
        "\t\tdataType: string\n",
    )
    assert [w.category for w in warnings] == ["tmdl_parse", "tmdl_parse"]
    assert [w.message.split(":")[0] for w in warnings] == ["line 7", "line 8"]
    table = g.nodes["pbi_table:sales.fact"]
    assert {c.name: c.data_type for c in table.columns} == {"year": "int64"}

    g, warnings = _parse_one_tmdl_table(
        tmp_path / "spaces",
        "Sales",
        "table Fact\n    lineageTag: x\n    measure 'Unterminated name = SUM(Fact[A])\n",
    )
    assert [w.category for w in warnings] == ["tmdl_parse"]
    assert "line 3" in warnings[0].message


def test_tmdl_partition_sources():
    graph, warnings = parse_all()
    dim = graph.nodes["pbi_table:sales.dim_customer"]
    assert dim.metadata["partition_source"] == {
        "schema": "sales",
        "object": "dim_customer",
        "raw_kind": "sql_database",
    }
    native = graph.nodes["pbi_table:sales.orders_native"]
    assert native.metadata["native_query_tables"] == ["sales.v_orders_star"]
    assert native.metadata["partition_source"]["raw_kind"] == "native_query"
    # issue #36: the Sql.Database(..., [Query="…"]) options-record shape lands
    # on the exact same native-query path
    option = graph.nodes["pbi_table:sales.orders_query_option"]
    assert option.metadata["native_query_tables"] == ["sales.v_orders_star"]
    assert option.metadata["partition_source"] == {
        "schema": "sales",
        "object": "v_orders_star",
        "raw_kind": "native_query",
    }
    assert "partition_source_unresolved" not in option.metadata
    unresolved = graph.nodes["pbi_table:sales.ext_unresolved"]
    assert unresolved.metadata.get("partition_source_unresolved") is True
    assert any(w.category == "unresolved_partition_source" for w in warnings)


def test_tmdl_calculated_partition_lineage():
    # issue #30: a `partition X = calculated` table gets references edges to
    # the tables/measures its DAX derives from, plus the trust markers — it
    # must never render as a silent healthy table with no upstream.
    graph, warnings = parse_all()
    summary = graph.nodes["pbi_table:sales.sales_summary"]
    assert summary.metadata["partition_calculated"] is True
    assert summary.metadata["dax_refs_heuristic"] is True
    keys = edge_keys(graph)
    assert ("pbi_table:sales.sales_summary", "pbi_table:sales.fact_sales", "references") in keys
    assert ("pbi_table:sales.sales_summary", "measure:sales.total sales", "references") in keys
    assert "partition_source_unresolved" not in summary.metadata
    assert not any(
        w.category == "unresolved_partition_source" and "sales_summary" in w.message for w in warnings
    )


def test_tmdl_unknown_partition_type_flagged():
    # issue #30: an unrecognized partition flavor (policyRange here) must be
    # marked unresolved and warned — never silent (hard rule 4).
    graph, warnings = parse_all()
    weird = graph.nodes["pbi_table:sales.ext_weird"]
    assert weird.metadata.get("partition_source_unresolved") is True
    assert any(w.category == "unresolved_partition_source" and "ext_weird" in w.message for w in warnings)


def test_measure_dependencies():
    graph, _ = parse_all()
    keys = edge_keys(graph)
    spc = "measure:sales.sales per customer"
    assert (spc, "measure:sales.total sales", "references") in keys
    assert (spc, "measure:sales.customer count", "references") in keys
    assert (
        "measure:sales.total sales",
        "pbi_table:sales.fact_sales",
        "references",
    ) in keys
    assert graph.nodes[spc].metadata["dax_refs_heuristic"] is True


# ---- reports ---------------------------------------------------------------


def test_pbir_report_structure():
    graph, _ = parse_all()
    keys = edge_keys(graph)
    assert "report:sales" in graph.nodes
    page = "report_page:sales.customer overview"
    visual = "visual:sales.abc123"
    assert (page, "report:sales", "feeds") in keys
    assert (visual, page, "feeds") in keys
    assert graph.nodes[visual].metadata["visual_type"] == "card"
    assert (visual, "pbi_table:sales.dim_customer", "visualizes") in keys
    assert (visual, "measure:sales.customer count", "visualizes") in keys
    assert "pending_model_resolution" not in graph.nodes[visual].metadata


def test_legacy_report_structure():
    graph, _ = parse_all()
    keys = edge_keys(graph)
    assert "report:legacything" in graph.nodes
    visual = "visual:legacything.v1"
    assert (visual, "report_page:legacything.overview", "feeds") in keys
    assert (visual, "pbi_table:sales.dim_customer", "visualizes") in keys
    assert (visual, "measure:sales.customer count", "visualizes") in keys


def test_legacy_report_strips_dot_report_suffix_and_sets_display_name():
    # a legacy `<Name>.Report/report.json` gets `report:<name>` (no `.report`
    # suffix) with the original-case display_name, matching the PBIR scheme (#20).
    graph, _ = parse_all()
    keys = edge_keys(graph)
    assert "report:revenue report" in graph.nodes  # suffix stripped
    assert "report:revenue report.report" not in graph.nodes  # not the old literal-suffix id
    report = graph.nodes["report:revenue report"]
    assert report.display_name == "Revenue Report"  # original case preserved for rendering
    assert (report.id, "pbi_table:sales.dim_customer", "visualizes") in keys or (
        "visual:revenue report.rv1",
        "pbi_table:sales.dim_customer",
        "visualizes",
    ) in keys


def test_reports_carry_display_name():
    # both PBIR- and legacy-parsed reports keep an original-case display_name so
    # titles/link labels render cased, not lowercased (issue #20).
    graph, _ = parse_all()
    assert graph.nodes["report:sales"].display_name == "Sales"
    assert graph.nodes["report:legacything"].display_name == "LegacyThing"


def test_tmdl_measure_home_table_marker():
    # a table with measures and no visible data columns (only a hidden
    # RowNumber) is tagged measure_table; real data tables are not (issue #27).
    graph, _ = parse_all()
    assert graph.nodes["pbi_table:sales.ad hoc measures"].metadata.get("measure_table") is True
    assert "measure_table" not in graph.nodes["pbi_table:sales.fact_sales"].metadata  # has data columns
    assert "measure_table" not in graph.nodes["pbi_table:sales.dim_customer"].metadata  # no measures


def test_visual_filter_field_carries_filter_role():
    # a visual-level filterConfig field is tagged role="filter" and never
    # masquerades as a displayed (shown) field (issue #26).
    graph, _ = parse_all()
    bindings = graph.nodes["visual:sales.abc123"].metadata["bindings"]
    roles = {(b["entity"], b["role"]) for b in bindings}
    assert ("fact_sales", "filter") in roles  # the visual filter field
    assert ("dim_customer", "shown") in roles  # the displayed measure
    assert ("fact_sales", "shown") not in roles  # never shown


def test_pbir_filters_all_scopes_resolved():
    # report/page/visual-scoped filters on fact_sales (a table nothing displays)
    # each resolve to a dependency edge and a filter-role field ref; fact_sales is
    # never a SHOWN target (issue #26).
    graph, _ = parse_all_collapsed()
    keys = edge_keys(graph)
    refs = graph.nodes["report:sales"].metadata["field_refs"]
    filters = {(r["property"], r["scope"]) for r in refs if r["role"] == "filter"}
    assert ("order_total", "report") in filters
    assert ("customer_id", "page") in filters
    assert ("order_id", "visual") in filters
    # filter-only table is a dependency edge...
    assert ("report:sales", "pbi_table:sales.fact_sales", "visualizes") in keys
    # ...but NOT a shown target, and dim_customer stays shown
    assert not any(r["target"] == "pbi_table:sales.fact_sales" and r["role"] == "shown" for r in refs)
    assert any(r["target"] == "pbi_table:sales.dim_customer" and r["role"] == "shown" for r in refs)


def test_legacy_section_filter_becomes_page_filter():
    # a legacy sections[].filters (embedded JSON string) resolves to a page-scope
    # filter dependency, same as a PBIR page filter (issue #26).
    graph, _ = parse_all_collapsed()
    refs = graph.nodes["report:legacything"].metadata.get("field_refs", [])
    assert any(
        r["target"] == "pbi_table:sales.fact_sales" and r["role"] == "filter" and r["scope"] == "page"
        for r in refs
    )
    assert ("report:legacything", "pbi_table:sales.fact_sales", "visualizes") in edge_keys(graph)


def test_legacy_top_level_filter_becomes_report_filter():
    # a legacy top-level `filters` string is a report-scope filter (issue #26).
    graph, _ = parse_all_collapsed()
    refs = graph.nodes["report:legacything"].metadata.get("field_refs", [])
    assert any(r["role"] == "filter" and r["scope"] == "report" for r in refs)


def test_report_filter_globally_unique_cross_model_resolves():
    # a report/page filter on an entity unique to a model the report shows
    # NOTHING from is still provable — it must resolve (edge + field_ref), not be
    # silently dropped (issue #26, hard rule 4 — a single global candidate is not
    # a guess). Regression guard for the review's cross-model filter finding.
    from coop_data_doc.graph.model import Edge, EdgeType, Node, NodeType

    g = LineageGraph()
    for model, table in (("sales", "dim_customer"), ("governance", "auditlog")):
        g.add_node(Node(id=f"semantic_model:{model}", node_type=NodeType.SEMANTIC_MODEL, name=model))
        g.add_node(
            Node(id=f"pbi_table:{model}.{table}", node_type=NodeType.PBI_TABLE, name=table, schema_name=model)
        )
    g.add_node(
        Node(
            id="report:r",
            node_type=NodeType.REPORT,
            name="r",
            source_file="R.pbip",
            metadata={
                "pending_filters": [
                    {"entity": "auditlog", "property": "ts", "kind": "column", "scope": "report"}
                ]
            },
        )
    )
    g.add_node(Node(id="report_page:p", node_type=NodeType.REPORT_PAGE, name="p", schema_name="r"))
    g.add_node(
        Node(
            id="visual:v",
            node_type=NodeType.VISUAL,
            name="v",
            schema_name="r",
            source_file="R.pbip",
            metadata={"bindings": [_binding("dim_customer", "name")]},
        )
    )
    g.add_edge(Edge(source_id="visual:v", target_id="report_page:p", edge_type=EdgeType.FEEDS))
    g.add_edge(Edge(source_id="report_page:p", target_id="report:r", edge_type=EdgeType.FEEDS))
    warnings = link_visual_bindings(g)
    keys = edge_keys(g)
    assert ("report:r", "pbi_table:governance.auditlog", "visualizes") in keys  # provable -> edge
    assert ("semantic_model:governance", "report:r", "feeds") in keys  # downstream of the filtered model
    refs = g.nodes["report:r"].metadata["field_refs"]
    assert any(r["target"] == "pbi_table:governance.auditlog" and r["role"] == "filter" for r in refs)
    assert not any(w.category == "ambiguous_visual_binding" for w in warnings)


def test_pbir_non_object_json_degrades_to_warning(tmp_path: Path):
    # a report.json/page.json/visual.json that is valid JSON but not an object
    # (e.g. a top-level array) degrades to a pbir_parse warning — never raises
    # and aborts the build (hard rule 3). Regression guard for the review finding.
    from coop_data_doc.crawler import FileEntry

    bad = tmp_path / "report.json"
    bad.write_text("[]", encoding="utf-8")
    entry = FileEntry(
        path="X.Report/definition/report.json",
        abs_path=str(bad),
        repo_key="powerbi",
        kind=FileKind.PBIR_REPORT,
        size=bad.stat().st_size,
    )
    graph = LineageGraph()
    warnings = parse_pbir([], [], [entry], graph)  # must not raise
    assert any(w.category == "pbir_parse" for w in warnings)


def legacy_report_entry(tmp_path: Path, payload) -> FileEntry:
    """A standalone legacy report.json FileEntry with ``payload`` as content."""
    bad = tmp_path / "report.json"
    bad.write_text(json.dumps(payload), encoding="utf-8")
    return FileEntry(
        path="stray/report.json",
        abs_path=str(bad),
        repo_key="powerbi",
        kind=FileKind.REPORT_JSON_LEGACY,
        size=bad.stat().st_size,
    )


def test_legacy_report_top_level_array_degrades_to_warning(tmp_path: Path):
    # report.json is a generic filename other tools also emit — often a
    # top-level JSON array (e.g. a test-suite report). The default include
    # globs crawl ANY report.json, so an array one must degrade to a
    # report_json_parse warning, never crash the build with AttributeError
    # (hard rule 3, issue #41).
    graph = LineageGraph()
    warnings = parse_legacy_reports([legacy_report_entry(tmp_path, [{"suite": "x"}])], graph)
    assert [w.category for w in warnings] == ["report_json_parse"]
    assert warnings[0].file == "stray/report.json"
    assert graph.nodes == {}


def test_legacy_layout_non_dict_section_skipped(tmp_path: Path):
    # a sections entry that is a string (malformed layout) is skipped; the
    # well-formed sibling section still parses (hard rule 3, issue #41).
    payload = {"sections": ["oops", {"name": "real", "visualContainers": []}]}
    graph = LineageGraph()
    warnings = parse_legacy_reports([legacy_report_entry(tmp_path, payload)], graph)
    assert warnings == []
    assert "report_page:stray.real" in graph.nodes  # the good section survived
    assert len([n for n in graph.nodes.values() if n.node_type.value == "report_page"]) == 1


def test_legacy_layout_non_dict_container_skipped(tmp_path: Path):
    # a visualContainers entry that is a string is skipped without raising
    # (hard rule 3, issue #41).
    payload = {"sections": [{"name": "p1", "visualContainers": ["oops"]}]}
    graph = LineageGraph()
    warnings = parse_legacy_reports([legacy_report_entry(tmp_path, payload)], graph)
    assert warnings == []
    assert not any(n.node_type.value == "visual" for n in graph.nodes.values())


def test_legacy_layout_non_dict_visual_config_warns(tmp_path: Path):
    # an embedded config string that parses to valid-but-non-object JSON is as
    # unusable as unparseable JSON — the same 'unparseable visual config'
    # warning, never an AttributeError (hard rule 3, issue #41).
    payload = {"sections": [{"name": "p1", "visualContainers": [{"config": "[1, 2]"}]}]}
    graph = LineageGraph()
    warnings = parse_legacy_reports([legacy_report_entry(tmp_path, payload)], graph)
    assert [w.category for w in warnings] == ["report_json_parse"]
    assert "unparseable visual config" in warnings[0].message


def test_pbir_non_dict_visual_object_treated_as_absent(tmp_path: Path):
    # a visual.json whose "visual" value is a truthy non-object (malformed
    # export) is treated as {} — the visual node still exists, just untyped,
    # and nothing raises (hard rule 3, issue #41).
    from coop_data_doc.graph.model import NodeType

    v = tmp_path / "visual.json"
    v.write_text('{"name": "v1", "visual": "card"}', encoding="utf-8")
    entry = FileEntry(
        path="X.Report/definition/pages/p1/visuals/v1/visual.json",
        abs_path=str(v),
        repo_key="powerbi",
        kind=FileKind.PBIR_VISUAL,
        size=v.stat().st_size,
    )
    graph = LineageGraph()
    warnings = parse_pbir([entry], [], [], graph)  # must not raise
    assert warnings == []
    visual = next(n for n in graph.nodes.values() if n.node_type is NodeType.VISUAL)
    assert visual.metadata["visual_type"] == "unknown"
    assert visual.metadata["bindings"] == []


def test_visual_json_with_control_chars_parses(tmp_path: Path):
    # Power BI writes raw control characters (literal newlines/tabs) inside
    # JSON strings; strict parsers reject them. The tool must parse leniently —
    # a real-estate visual.json failed exactly this way.
    from coop_data_doc.crawler import FileEntry
    from coop_data_doc.graph.model import NodeType

    v = tmp_path / "visual.json"
    # a literal tab and newline INSIDE the JSON string values (chr-built so the
    # control characters are unambiguous in this test source)
    raw = '{"name": "v1", "visual": {"visualType": "card", "title": "a' + chr(9) + "b" + chr(10) + 'c"}}'
    v.write_text(raw, encoding="utf-8")
    entry = FileEntry(
        path="X.Report/definition/pages/p1/visuals/v1/visual.json",
        abs_path=str(v),
        repo_key="powerbi",
        kind=FileKind.PBIR_VISUAL,
        size=v.stat().st_size,
    )
    graph = LineageGraph()
    warnings = parse_pbir([entry], [], [], graph)
    assert not any(w.category == "pbir_parse" for w in warnings)
    assert any(n.node_type == NodeType.VISUAL for n in graph.nodes.values())


def test_stray_definition_pbir_outside_report_folder_skipped(tmp_path: Path):
    # a definition.pbir at the repo root (download debris) must not mint a junk
    # report node — warn and skip
    import json as _json

    from coop_data_doc.crawler import FileEntry
    from coop_data_doc.graph.model import NodeType

    f = tmp_path / "definition.pbir"
    f.write_text(
        _json.dumps({"datasetReference": {"byConnection": {"connectionString": 'initial catalog="M"'}}})
    )
    entry = FileEntry(
        path="definition.pbir",
        abs_path=str(f),
        repo_key="powerbi",
        kind=FileKind.PBIR_DEFINITION,
        size=f.stat().st_size,
    )
    graph = LineageGraph()
    warnings = parse_pbir_definitions([entry], graph)
    assert any(w.category == "pbir_stray_file" and "outside a *.Report folder" in w.message for w in warnings)
    assert not any(n.node_type == NodeType.REPORT for n in graph.nodes.values())


def test_declared_model_byconnection_local_match(tmp_path: Path):
    # a byConnection definition.pbir whose `initial catalog` matches a LOADED model
    # wires the direct feeds edge, no external warning (issue #19).
    from coop_data_doc.crawler import FileEntry
    from coop_data_doc.graph.model import Node, NodeType

    graph = LineageGraph()
    graph.add_node(
        Node(
            id="semantic_model:sales analytics",
            node_type=NodeType.SEMANTIC_MODEL,
            name="sales analytics",
            display_name="Sales Analytics",
        )
    )
    pbir = tmp_path / "definition.pbir"
    pbir.write_text(
        json.dumps(
            {
                "version": "4.0",
                "datasetReference": {
                    "byConnection": {
                        "connectionString": (
                            'Data Source="powerbi://api.powerbi.com/v1.0/myorg/WS";'
                            'initial catalog="Sales Analytics";integrated security=ClaimsToken'
                        )
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    entry = FileEntry(
        path="Rev.Report/definition.pbir",
        abs_path=str(pbir),
        repo_key="powerbi",
        kind=FileKind.PBIR_DEFINITION,
        size=pbir.stat().st_size,
    )
    warnings = parse_pbir_definitions([entry], graph)
    report = graph.nodes["report:rev"]
    assert report.metadata["declared_model"] == "sales analytics"
    assert ("semantic_model:sales analytics", "report:rev", "feeds") in edge_keys(graph)
    assert "declared_model_unresolved" not in report.metadata
    assert not any(w.category == "pbir_external_model" for w in warnings)


def test_declared_model_bypath_tolerates_backslashes():
    # Windows-authored definition.pbir paths use backslashes; the declared
    # model must still resolve (messy-estate hardening).
    from coop_data_doc.parsers.pbir import _declared_model_name

    data = {"datasetReference": {"byPath": {"path": "..\\Sales.SemanticModel"}}}
    assert _declared_model_name(data) == "Sales"


def test_pbir_definition_declares_model():
    # definition.pbir (byPath: ../Sales.SemanticModel) authoritatively binds the
    # report to its model: report node carries declared_model and a direct
    # semantic_model --feeds--> report edge (issue #19).
    graph, warnings = parse_all()
    report = graph.nodes["report:sales"]
    assert report.metadata["declared_model"] == "sales"
    assert ("semantic_model:sales", "report:sales", "feeds") in edge_keys(graph)
    assert not any(w.category == "pbir_external_model" for w in warnings)


def _declared_report_graph(bindings, declared: str):
    """_two_model_report_graph but with the report AUTHORITATIVELY declaring a
    model (as parse_pbir_definitions would from a definition.pbir)."""
    g = _two_model_report_graph(bindings)
    g.nodes["report:r1"].metadata["declared_model"] = declared
    return g


def test_declared_model_scopes_ambiguous_bindings():
    # issue #19: every entity name is ambiguous across models a and b, and there
    # is NO disambiguating context — but the report declares model a, so all
    # bindings resolve to a with no ambiguous_visual_binding warnings.
    g = _declared_report_graph([_binding("date", "year")], declared="a")
    warnings = link_visual_bindings(g)
    from coop_data_doc.parsers.pbir import collapse_visuals, link_reports_to_models

    link_reports_to_models(g)
    collapse_visuals(g)
    keys = edge_keys(g)
    assert ("report:r1", "pbi_table:a.date", "visualizes") in keys  # scoped to declared model a
    assert ("report:r1", "pbi_table:b.date", "visualizes") not in keys
    assert ("semantic_model:a", "report:r1", "feeds") in keys
    assert ("semantic_model:b", "report:r1", "feeds") not in keys
    assert not any(w.category == "ambiguous_visual_binding" for w in warnings)
    assert "unresolved_bindings" not in g.nodes["report:r1"].metadata


def test_declared_model_byconnection_external_warns(tmp_path: Path):
    # a byConnection catalog naming a model NOT in the repos yields a warning and
    # an external marker on the report — never a fabricated edge (hard rule 4).
    from coop_data_doc.crawler import FileEntry

    report_dir = tmp_path / "Published.Report"
    report_dir.mkdir()
    pbir = report_dir / "definition.pbir"
    pbir.write_text(
        json.dumps(
            {
                "version": "4.0",
                "datasetReference": {
                    "byConnection": {
                        "connectionString": (
                            'Data Source="powerbi://api.powerbi.com/v1.0/myorg/WS";'
                            'initial catalog="Not In Repos";integrated security=ClaimsToken'
                        )
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    entry = FileEntry(
        path="Published.Report/definition.pbir",
        abs_path=str(pbir),
        repo_key="powerbi",
        kind=FileKind.PBIR_DEFINITION,
        size=pbir.stat().st_size,
    )
    graph = LineageGraph()
    warnings = parse_pbir_definitions([entry], graph)
    report = graph.nodes["report:published"]
    assert report.metadata["declared_model"] == "not in repos"
    assert report.metadata["declared_model_unresolved"] is True
    assert any(w.category == "pbir_external_model" for w in warnings)
    # no edge to any guessed model
    assert not any(e.target_id == "report:published" and e.edge_type.value == "feeds" for e in graph.edges)


def test_declared_model_name_parsing():
    from coop_data_doc.parsers.pbir import _declared_model_name

    assert (
        _declared_model_name({"datasetReference": {"byPath": {"path": "../Sales.SemanticModel"}}}) == "Sales"
    )
    assert (
        _declared_model_name({"datasetReference": {"byPath": {"path": "../models/Finance.SemanticModel/"}}})
        == "Finance"
    )
    assert (
        _declared_model_name(
            {
                "datasetReference": {
                    "byConnection": {"connectionString": 'x="y";initial catalog="Sales Analytics";z=1'}
                }
            }
        )
        == "Sales Analytics"
    )
    assert _declared_model_name({"datasetReference": {}}) is None
    assert _declared_model_name({}) is None


# ---- pbix ------------------------------------------------------------------


def make_pbix(path: Path, with_layout: bool = True, with_mashup: bool = True) -> None:
    layout = {
        "sections": [
            {
                "name": "s1",
                "displayName": "Main",
                "visualContainers": [
                    {
                        "config": json.dumps(
                            {
                                "name": "vx",
                                "singleVisual": {
                                    "visualType": "table",
                                    "projections": {"Values": [{"queryRef": "orders.order_id"}]},
                                },
                            }
                        )
                    }
                ],
            }
        ]
    }
    section_m = (
        "section Section1;\n"
        'shared orders = let Source = Sql.Database("srv", "gold"), '
        'd = Source{[Schema="dbo",Item="orders"]}[Data] in d;\n'
    )
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as zf:
        zf.writestr("Formulas/Section1.m", section_m)
    with zipfile.ZipFile(path, "w") as zf:
        if with_layout:
            zf.writestr("Report/Layout", json.dumps(layout).encode("utf-16-le"))
        if with_mashup:
            zf.writestr("DataMashup", b"\x00\x00\x00\x00" + inner.getvalue())
        zf.writestr("DataModel", b"\x01\x02\x03")


def pbix_entry(path: Path) -> FileEntry:
    return FileEntry(
        path=path.name,
        abs_path=str(path),
        repo_key="powerbi",
        kind=FileKind.PBIX,
        size=path.stat().st_size,
    )


def test_pbix_best_effort(tmp_path: Path):
    pbix_path = tmp_path / "Minimal.pbix"
    make_pbix(pbix_path)
    graph = LineageGraph()
    warnings = parse_pbix([pbix_entry(pbix_path)], graph)
    assert "semantic_model:minimal" in graph.nodes
    table = graph.nodes["pbi_table:minimal.orders"]
    assert table.metadata["partition_source"] == {
        "schema": "dbo",
        "object": "orders",
        "raw_kind": "sql_database",
    }
    assert "report:minimal" in graph.nodes
    # mashup recovered the model, so no opaque-model warning
    assert not any(w.category == "pbix_opaque_model" for w in warnings)


def test_pbix_opaque_model_warns(tmp_path: Path):
    pbix_path = tmp_path / "Opaque.pbix"
    make_pbix(pbix_path, with_mashup=False)
    graph = LineageGraph()
    warnings = parse_pbix([pbix_entry(pbix_path)], graph)
    assert graph.nodes["semantic_model:opaque"].metadata["pbix_model_opaque"] is True
    assert any(w.category == "pbix_opaque_model" for w in warnings)


def test_pbix_non_object_layout_degrades_to_warning(tmp_path: Path):
    # a Report/Layout that decodes to valid JSON but not an object (a top-level
    # array) must degrade to a pbix_layout_parse warning — previously the
    # AttributeError escaped the except tuple and aborted the build (hard
    # rule 3, issue #41).
    pbix_path = tmp_path / "ArrayLayout.pbix"
    with zipfile.ZipFile(pbix_path, "w") as zf:
        zf.writestr("Report/Layout", json.dumps([1, 2]).encode("utf-16-le"))
    graph = LineageGraph()
    warnings = parse_pbix([pbix_entry(pbix_path)], graph)  # must not raise
    assert any(w.category == "pbix_layout_parse" for w in warnings)
    assert not any(n.node_type.value == "report" for n in graph.nodes.values())


def test_pbix_garbage_never_raises(tmp_path: Path):
    garbage = tmp_path / "Broken.pbix"
    garbage.write_bytes(b"this is not a zip at all")
    graph = LineageGraph()
    warnings = parse_pbix([pbix_entry(garbage)], graph)
    assert any(w.category == "pbix_unreadable" for w in warnings)
    assert graph.nodes == {}


# ---- determinism -----------------------------------------------------------


def test_determinism():
    first, _ = parse_all()
    second, _ = parse_all()
    assert to_json_str(first) == to_json_str(second)


def test_tmdl_imports_doc_comment_descriptions(tmp_path):
    from coop_data_doc.parsers.tmdl import parse_table_file

    tmdl = (
        "table Sales\n"
        "\t/// All booked sales orders.\n"
        "\tmeasure 'Total' = SUM(Sales[amt])\n"
        "\t/// TODO: Add description\n"
        "\tcolumn amt\n"
        "\t\tdataType: decimal\n"
        "\t/// The customer key.\n"
        "\tcolumn cust_id\n"
        "\t\tdataType: int64\n"
    )
    g = LineageGraph()

    class _E:
        path = "Sales.tmdl"
        repo_key = "powerbi"

    parse_table_file(tmdl, "Model", "semantic_model:model", _E(), g)
    measure = g.nodes["measure:model.total"]
    assert measure.metadata.get("description") == "All booked sales orders."
    cols = {c.name: c.description for c in g.nodes["pbi_table:model.sales"].columns}
    assert cols["amt"] == ""  # 'TODO: Add description' placeholder skipped
    assert cols["cust_id"] == "The customer key."


def test_mcode_analysis_services_database():
    from coop_data_doc.parsers.mcode import extract_source

    m = 'let Source = AnalysisServices.Database("powerbi://x/y", "Finance"), C = Source[Data] in C'
    ref, sql = extract_source(m)
    assert ref is not None and ref.raw_kind == "as_model" and ref.object_name == "Finance"
    assert sql == []


def test_composite_model_directquery_to_model_lineage():
    # an `entity` partition (mode: directQuery) points at a shared expression
    # whose M calls AnalysisServices.Database("…","Finance") — that must become
    # a feeds edge from the Finance model to this composite table.
    from coop_data_doc.graph.model import Node, NodeType
    from coop_data_doc.parsers.tmdl import link_composite_models, parse_table_file

    g = LineageGraph()
    g.add_node(
        Node(
            id="semantic_model:finance",
            node_type=NodeType.SEMANTIC_MODEL,
            name="finance",
            display_name="Finance",
        )
    )
    g.add_node(
        Node(
            id="semantic_model:finance + forecast",
            node_type=NodeType.SEMANTIC_MODEL,
            name="finance + forecast",
            display_name="Finance + Forecast",
        )
    )

    class _E:
        path = "Finance + Forecast.SemanticModel/definition/tables/Sector.tmdl"
        repo_key = "powerbi"

    class _EX:
        path = "Finance + Forecast.SemanticModel/definition/expressions.tmdl"
        repo_key = "powerbi"

    table_tmdl = (
        "table Sector\n"
        "\tcolumn id\n"
        "\t\tdataType: int64\n"
        "\tpartition Sector = entity\n"
        "\t\tmode: directQuery\n"
        "\t\tsource\n"
        "\t\t\tentityName: Sector\n"
        "\t\t\texpressionSource: 'DirectQuery to AS - Finance'\n"
    )
    expr_tmdl = (
        "expression 'DirectQuery to AS - Finance' =\n"
        "\t\tlet\n"
        '\t\t    Source = AnalysisServices.Database("powerbi://api.powerbi.com/v1.0/myorg/X", "Finance"),\n'
        "\t\t    Cube = Source[Data]\n"
        "\t\tin\n"
        "\t\t    Cube\n"
        "\tlineageTag: abc123\n"
    )
    model_id = "semantic_model:finance + forecast"
    parse_table_file(table_tmdl, "Finance + Forecast", model_id, _E(), g)
    parse_table_file(expr_tmdl, "Finance + Forecast", model_id, _EX(), g)

    table = g.nodes["pbi_table:finance + forecast.sector"]
    assert table.metadata.get("storage_mode") == "directquery"
    assert table.metadata["entity_source"]["expression"] == "DirectQuery to AS - Finance"
    assert g.nodes[model_id].metadata["expressions"]  # shared expression captured

    link_composite_models(g)
    keys = {(e.source_id, e.target_id, e.edge_type.value) for e in g.edges}
    assert ("semantic_model:finance", "pbi_table:finance + forecast.sector", "feeds") in keys


def test_tmdl_storage_mode_import_partition():
    from coop_data_doc.parsers.tmdl import parse_table_file

    tmdl = (
        "table Fact\n"
        "\tpartition Fact = m\n"
        "\t\tmode: import\n"
        "\t\tsource =\n"
        '\t\t\tlet Source = Sql.Database("s", "db"){[Schema="dbo",Item="fact"]}[Data] in Source\n'
    )
    g = LineageGraph()

    class _E:
        path = "M.SemanticModel/definition/tables/Fact.tmdl"
        repo_key = "powerbi"

    parse_table_file(tmdl, "M", "semantic_model:m", _E(), g)
    assert g.nodes["pbi_table:m.fact"].metadata.get("storage_mode") == "import"


def test_tmdl_multiline_measure_strips_fence_delimiters():
    # TMDL wraps multi-line measure expressions in ``` … ```. Those fence lines
    # must NOT end up in the stored DAX — otherwise the renderer's own ```dax
    # fence is split into two empty code boxes with the DAX leaking as text.
    from coop_data_doc.parsers.tmdl import parse_table_file

    tmdl = (
        "table Finance\n"
        "\tmeasure 'Forecast' = ```\n"
        "\t\t\t\n"
        "\t\t\tVAR x = SELECTEDVALUE('Rows'[Link])\n"
        "\t\t\tRETURN\n"
        "\t\t\tCALCULATE(\n"
        "\t\t\t    [Base],\n"
        "\t\t\t    KEEPFILTERS('Acct'[Id] = x)\n"
        "\t\t\t)\n"
        "\t\t\t\n"
        "\t\t\t```\n"
        "\t\tformatString: #,##0\n"
        "\tmeasure 'Simple' = SUM(Finance[amt])\n"
    )
    g = LineageGraph()

    class _E:
        path = "Finance.tmdl"
        repo_key = "powerbi"

    parse_table_file(tmdl, "Finance", "semantic_model:finance", _E(), g)
    dax = g.nodes["measure:finance.forecast"].metadata["dax"]
    assert "```" not in dax  # no stray fence delimiters
    assert dax.startswith("VAR x =")  # boilerplate indent stripped, body kept
    assert "    [Base]," in dax  # inner indentation preserved (dedented, not flattened)
    assert dax.rstrip().endswith(")")
    # the trailing property and the next measure are not swallowed by the fence
    assert g.nodes["measure:finance.simple"].metadata["dax"] == "SUM(Finance[amt])"


def test_tmdl_doc_comment_does_not_bleed_to_wrong_object(tmp_path):
    from coop_data_doc.parsers.tmdl import parse_table_file

    # a /// above a non-column construct (hierarchy/property) must NOT attach
    # to the next column
    tmdl = (
        "table Sales\n"
        "\t/// Geography drill-down hierarchy\n"
        "\thierarchy Geo\n"
        "\t\tlevel Country\n"
        "\tcolumn region\n"
        "\t\tdataType: string\n"
    )
    g = LineageGraph()

    class _E:
        path = "Sales.tmdl"
        repo_key = "powerbi"

    parse_table_file(tmdl, "Model", "semantic_model:model", _E(), g)
    cols = {c.name: c.description for c in g.nodes["pbi_table:model.sales"].columns}
    assert cols["region"] == ""  # the hierarchy's doc must not bleed onto region


def test_strip_m_comments_preserves_url_strings():
    from coop_data_doc.parsers.mcode import strip_m_comments

    out = strip_m_comments('X = "https://a/b", // trailing comment\nY = 1')
    assert '"https://a/b"' in out  # string survives intact
    assert "trailing" not in out  # the real comment is still stripped


def test_mcode_commented_out_as_database_is_not_a_source():
    # a commented-out AnalysisServices.Database line must never win over the
    # real Sql.Database navigation below it
    ref, sqls = extract_source(
        "let\n"
        '    // Source = AnalysisServices.Database("powerbi://api/x", "OldModel"),\n'
        '    Source = Sql.Database("srv", "gold"),\n'
        '    d = Source{[Schema="dbo",Item="orders"]}[Data]\n'
        "in d"
    )
    assert sqls == []
    assert ref is not None and ref.raw_kind == "sql_database"
    assert ref.schema_name == "dbo" and ref.object_name == "orders"


def test_native_query_with_no_extractable_tables_flagged_unresolved():
    """A Value.NativeQuery whose SQL yields zero real tables (ODBC {CALL},
    non-T-SQL passthrough, broken SQL) cannot be traced — the table must be
    marked unresolved and warned about, never left silently healthy-looking."""
    from coop_data_doc.parsers.tmdl import parse_table_file

    class _E:
        path = "M.SemanticModel/definition/tables/proc_fed.tmdl"
        repo_key = "powerbi"

    for native in (
        "{CALL dbo.usp_get_sales(2024)}",
        "definitely not sql at all",
    ):
        g = LineageGraph()
        tmdl = (
            "table proc_fed\n"
            "\tpartition proc_fed = m\n"
            "\t\tmode: import\n"
            "\t\tsource =\n"
            '\t\t\tlet Source = Sql.Database("s", "db"), '
            f'q = Value.NativeQuery(Source, "{native}") in q\n'
        )
        warnings = parse_table_file(tmdl, "M", "semantic_model:m", _E(), g)
        node = g.nodes["pbi_table:m.proc_fed"]
        assert node.metadata["native_query_tables"] == []
        assert node.metadata.get("partition_source_unresolved") is True
        assert any(w.category == "unresolved_partition_source" for w in warnings)


def test_query_option_multi_table_records_all_sources():
    # issue #36: a multi-table JOIN in the options-record Query lists every
    # source in native_query_tables (composite keys resolved by the linker),
    # exactly like the Value.NativeQuery path.
    from coop_data_doc.parsers.tmdl import parse_table_file

    class _E:
        path = "M.SemanticModel/definition/tables/joined.tmdl"
        repo_key = "powerbi"

    g = LineageGraph()
    tmdl = (
        "table joined\n"
        "\tpartition joined = m\n"
        "\t\tmode: import\n"
        "\t\tsource =\n"
        '\t\t\tlet Source = Sql.Database("s", "db", '
        '[Query="SELECT a.x, b.y FROM sales.a AS a JOIN sales.b AS b ON a.k = b.k"]) in Source\n'
    )
    warnings = parse_table_file(tmdl, "M", "semantic_model:m", _E(), g)
    node = g.nodes["pbi_table:m.joined"]
    assert node.metadata["native_query_tables"] == ["sales.a", "sales.b"]
    assert "partition_source" not in node.metadata  # multi-table: linker resolves each
    assert not any(w.category == "unresolved_partition_source" for w in warnings)


def test_tmdl_utf16_with_bom_parsed(tmp_path):
    import codecs

    from coop_data_doc.parsers.tmdl import parse_tmdl

    defn = tmp_path / "U16.SemanticModel" / "definition" / "tables"
    defn.mkdir(parents=True)
    tmdl = "table fact\n\tcolumn k\n\t\tdataType: int64\n"
    (defn / "fact.tmdl").write_bytes(codecs.BOM_UTF16_LE + tmdl.encode("utf-16-le"))
    config = Config(repos={"pbi": RepoConfig(path=str(tmp_path), include=["**/*.tmdl"])})
    inventory, _ = crawl(config)
    g = LineageGraph()
    warnings = parse_tmdl(inventory.by_kind(FileKind.TMDL), g)
    assert "pbi_table:u16.fact" in g.nodes
    assert [c.name for c in g.nodes["pbi_table:u16.fact"].columns] == ["k"]
    assert not any(w.category == "encoding_unreadable" for w in warnings)


def test_tmdl_undecodable_file_warns_not_silent(tmp_path):
    from coop_data_doc.parsers.tmdl import parse_tmdl

    defn = tmp_path / "U16.SemanticModel" / "definition" / "tables"
    defn.mkdir(parents=True)
    tmdl = "table fact\n\tcolumn k\n"
    (defn / "fact.tmdl").write_bytes(tmdl.encode("utf-16-le"))  # no BOM
    config = Config(repos={"pbi": RepoConfig(path=str(tmp_path), include=["**/*.tmdl"])})
    inventory, _ = crawl(config)
    g = LineageGraph()
    warnings = parse_tmdl(inventory.by_kind(FileKind.TMDL), g)
    encoding = [w for w in warnings if w.category == "encoding_unreadable"]
    assert len(encoding) == 1
    assert "pbi_table:u16.fact" not in g.nodes  # nothing guessed from garbage


def test_mcode_navigation_anchored_not_poisoned_by_let_step():
    from coop_data_doc.parsers.mcode import extract_source

    # a let step literally named Schema/Item must not poison the real source
    ref, _ = extract_source(
        "let\n"
        '    Schema = "junk",\n'
        '    Item = "junk",\n'
        "    Source = Sql.Database(S, D),\n"
        '    Data = Source{[Schema="sales", Item="dim_customer"]}[Data]\n'
        "in Data"
    )
    assert ref is not None and ref.schema_name == "sales" and ref.object_name == "dim_customer"


def _binding(entity, prop, kind="column"):
    return {"entity": entity, "property": prop, "kind": kind}


def _two_model_report_graph(bindings):
    """Two models (a, b) each with a `date` table; model a also has `sales`. One
    report -> page -> visual whose bindings are the given list."""
    from coop_data_doc.graph.model import Edge, EdgeType, Node, NodeType

    g = LineageGraph()
    for mid in ("a", "b"):
        g.add_node(
            Node(id=f"semantic_model:{mid}", node_type=NodeType.SEMANTIC_MODEL, name=mid, schema_name=mid)
        )
        g.add_node(
            Node(id=f"pbi_table:{mid}.date", node_type=NodeType.PBI_TABLE, name="date", schema_name=mid)
        )
    g.add_node(Node(id="pbi_table:a.sales", node_type=NodeType.PBI_TABLE, name="sales", schema_name="a"))
    g.add_node(Node(id="report:r1", node_type=NodeType.REPORT, name="r1", source_file="Report.pbip"))
    g.add_node(Node(id="report_page:p1", node_type=NodeType.REPORT_PAGE, name="p1"))
    g.add_node(
        Node(
            id="visual:v1",
            node_type=NodeType.VISUAL,
            name="v1",
            source_file="Report.pbip",
            metadata={"bindings": bindings},
        )
    )
    g.add_edge(Edge(source_id="visual:v1", target_id="report_page:p1", edge_type=EdgeType.FEEDS))
    g.add_edge(Edge(source_id="report_page:p1", target_id="report:r1", edge_type=EdgeType.FEEDS))
    return g


def test_auto_datetime_internals_skipped():
    # bindings to Power BI's hidden LocalDateTable_<guid> / DateTableTemplate_
    # machinery are dropped silently: no warning, no pending metadata
    g = _two_model_report_graph([_binding("localdatetable_274d1f6e-83c3-44ca-9148-9f454b4cbe12", "Year")])
    warnings = link_visual_bindings(g)
    assert warnings == []
    assert "pending_model_resolution" not in g.nodes["visual:v1"].metadata


def test_unmatched_entity_collapses_to_one_warning_per_report():
    # an entity matching NO documented table is not "ambiguous" — it gets the
    # unmatched_visual_entity category, once per (report, entity) even when
    # several visuals bind it
    from coop_data_doc.graph.model import Edge, EdgeType, Node, NodeType

    g = _two_model_report_graph([_binding("ghost_table", "X")])
    g.add_node(
        Node(
            id="visual:v2",
            node_type=NodeType.VISUAL,
            name="v2",
            source_file="Report.pbip",
            metadata={"bindings": [_binding("ghost_table", "Y")]},
        )
    )
    g.add_edge(Edge(source_id="visual:v2", target_id="report_page:p1", edge_type=EdgeType.FEEDS))
    warnings = link_visual_bindings(g)
    unmatched = [w for w in warnings if w.category == "unmatched_visual_entity"]
    assert len(unmatched) == 1
    assert "ghost_table" in unmatched[0].message and "2 binding(s)" in unmatched[0].message
    assert not any(w.category == "ambiguous_visual_binding" for w in warnings)


def test_ambiguous_binding_warning_names_owning_models():
    # a genuinely ambiguous entity (exists in a AND b, report has no context)
    # warns once per (report, entity) and names the owning models
    g = _two_model_report_graph([_binding("date", "Year")])
    warnings = link_visual_bindings(g)
    amb = [w for w in warnings if w.category == "ambiguous_visual_binding"]
    assert len(amb) == 1
    assert "a, b" in amb[0].message


def test_ambiguous_binding_resolved_by_report_context():
    # issue #11: `date` is shared by both models, but the report also binds model a's
    # unique `sales` table — that context resolves the `date` binding to model a.
    g = _two_model_report_graph([_binding("sales", "amount"), _binding("date", "year")])
    warnings = link_visual_bindings(g)
    from coop_data_doc.parsers.pbir import collapse_visuals, link_reports_to_models

    link_reports_to_models(g)
    collapse_visuals(g)
    keys = edge_keys(g)
    assert ("report:r1", "pbi_table:a.date", "visualizes") in keys  # resolved to model a
    assert ("report:r1", "pbi_table:b.date", "visualizes") not in keys  # NOT model b
    assert ("report:r1", "pbi_table:a.sales", "visualizes") in keys
    assert ("semantic_model:a", "report:r1", "feeds") in keys
    assert ("semantic_model:b", "report:r1", "feeds") not in keys  # linked to model a only
    assert not any(w.category == "ambiguous_visual_binding" for w in warnings)


def test_fully_ambiguous_binding_warns_and_marks_report():
    # A report whose ONLY binding is ambiguous with no disambiguating context: no guessed
    # edge, a warning is raised, and the report node carries unresolved_bindings after collapse.
    g = _two_model_report_graph([_binding("date", "year")])
    warnings = link_visual_bindings(g)
    from coop_data_doc.parsers.pbir import collapse_visuals, link_reports_to_models

    assert any(w.category == "ambiguous_visual_binding" for w in warnings)
    link_reports_to_models(g)
    collapse_visuals(g)
    keys = edge_keys(g)
    assert ("report:r1", "pbi_table:a.date", "visualizes") not in keys
    assert ("report:r1", "pbi_table:b.date", "visualizes") not in keys
    report = g.nodes["report:r1"]
    assert report.metadata.get("unresolved_bindings") == [_binding("date", "year")]


# --- issue #88: a joined or appended query keeps every navigation source ----

_JOIN_M = (
    "let\n"
    '    Source = Sql.Database("server", "db"),\n'
    '    Orders = Source{[Schema="sales", Item="Orders"]}[Data],\n'
    '    Customers = Source{[Schema="sales", Item="Customers"]}[Data],\n'
    '    Joined = Table.NestedJoin(Orders, {"CustomerId"}, Customers,\n'
    '        {"CustomerId"}, "Customer", JoinKind.LeftOuter)\n'
    "in Joined"
)


def _m_table_node(m_text: str, tmdl_name: str = "joined"):
    """Parse one TMDL table whose single M partition is ``m_text``."""
    from coop_data_doc.parsers.tmdl import parse_table_file

    class _E:
        path = f"M.SemanticModel/definition/tables/{tmdl_name}.tmdl"
        repo_key = "powerbi"

    g = LineageGraph()
    body = "\n".join("\t\t\t" + line for line in m_text.splitlines())
    tmdl = f"table {tmdl_name}\n\tpartition {tmdl_name} = m\n\t\tmode: import\n\t\tsource =\n{body}\n"
    warnings = parse_table_file(tmdl, "M", "semantic_model:m", _E(), g)
    return g.nodes[f"pbi_table:m.{tmdl_name}"], warnings


def _sources(node):
    return [(s["schema"], s["object"], s["raw_kind"]) for s in node.metadata.get("partition_sources", [])]


def test_mcode_join_keeps_every_navigation_source():
    from coop_data_doc.parsers.mcode import extract_sources

    refs, native = extract_sources(_JOIN_M)
    assert [(r.schema_name, r.object_name, r.raw_kind) for r in refs] == [
        ("sales", "orders", "sql_database"),
        ("sales", "customers", "sql_database"),
    ]
    assert native == []
    # The one-source view is unchanged: the first navigation source.
    ref, _ = extract_source(_JOIN_M)
    assert ref is not None and ref.object_name == "orders"
    node, warnings = _m_table_node(_JOIN_M)
    assert _sources(node) == [("sales", "customers", "sql_database"), ("sales", "orders", "sql_database")]
    assert "partition_source" not in node.metadata  # several sources: never the singular field
    assert "partition_source_unresolved" not in node.metadata
    assert not any(w.category == "unresolved_partition_source" for w in warnings)


def test_mcode_append_keeps_every_navigation_source_in_tmdl_and_bim(tmp_path):
    m = (
        "let\n"
        '    Source = Sql.Database("server", "db"),\n'
        '    ThisYear = Source{[Schema="sales", Item="Orders2026"]}[Data],\n'
        '    LastYear = Source{[Schema="archive", Item="Orders2025"]}[Data],\n'
        '    #"Appended Query" = Table.Combine({ThisYear, LastYear})\n'
        'in #"Appended Query"'
    )
    node, _ = _m_table_node(m, "orders")
    assert _sources(node) == [
        ("archive", "orders2025", "sql_database"),
        ("sales", "orders2026", "sql_database"),
    ]
    # The same M as a model.bim partition lands on the same attachment path.
    from coop_data_doc.parsers.bim import parse_bim

    model = {
        "name": "Legacy",
        "model": {
            "tables": [
                {
                    "name": "orders",
                    "partitions": [{"name": "orders", "source": {"type": "m", "expression": m.splitlines()}}],
                }
            ]
        },
    }
    path = tmp_path / "legacy.bim"
    path.write_text(json.dumps(model), encoding="utf-8")
    g = LineageGraph()
    warnings = parse_bim(
        [
            FileEntry(
                path=path.name,
                abs_path=str(path),
                repo_key="powerbi",
                kind=FileKind.BIM,
                size=path.stat().st_size,
            )
        ],
        g,
    )
    bim_node = g.nodes["pbi_table:legacy.orders"]
    assert _sources(bim_node) == [
        ("archive", "orders2025", "sql_database"),
        ("sales", "orders2026", "sql_database"),
    ]
    assert not any(w.category == "unresolved_partition_source" for w in warnings)


def test_mcode_unused_navigation_step_is_no_source():
    from coop_data_doc.parsers.mcode import extract_sources

    m = (
        "let\n"
        '    Source = Sql.Database("server", "db"),\n'
        '    Leftover = Source{[Schema="sales", Item="OldOrders"]}[Data],\n'
        '    Orders = Source{[Schema="sales", Item="Orders"]}[Data],\n'
        "    Kept = Table.SelectRows(Orders, each [Amount] > 0)\n"
        "in Kept"
    )
    refs, _ = extract_sources(m)
    assert [(r.schema_name, r.object_name) for r in refs] == [("sales", "orders")]
    node, _ = _m_table_node(m, "orders")
    assert _sources(node) == [("sales", "orders", "sql_database")]
    assert node.metadata["partition_source"] == {
        "schema": "sales",
        "object": "orders",
        "raw_kind": "sql_database",
    }
    # A string holding a comma, an `in` or a record-looking text does not cut the steps.
    tricky = (
        "let\n"
        '    Source = Sql.Database("server", "db"),\n'
        '    Note = "a, b in {[Schema=""x"", Item=""y""]}",\n'
        '    Orders = Source{[Schema="sales", Item="Orders"]}[Data]\n'
        "in Orders"
    )
    refs, _ = extract_sources(tricky)
    assert [(r.schema_name, r.object_name) for r in refs] == [("sales", "orders")]


def test_mcode_native_query_joined_to_a_navigation_keeps_both_families():
    from coop_data_doc.parsers.mcode import extract_sources

    m = (
        "let\n"
        '    Source = Sql.Database("server", "db"),\n'
        '    Native = Value.NativeQuery(Source, "SELECT k, v FROM sales.v_star"),\n'
        '    Dim = Source{[Schema="sales", Item="Customers"]}[Data],\n'
        '    Joined = Table.NestedJoin(Native, {"k"}, Dim, {"k"}, "c", JoinKind.Inner)\n'
        "in Joined"
    )
    refs, native = extract_sources(m)
    assert [(r.schema_name, r.object_name) for r in refs] == [("sales", "customers")]
    assert native == ["SELECT k, v FROM sales.v_star"]
    node, warnings = _m_table_node(m)
    assert node.metadata["native_query_tables"] == ["sales.v_star"]
    assert sorted(_sources(node)) == [
        ("sales", "customers", "sql_database"),
        ("sales", "v_star", "native_query"),
    ]
    assert not any(w.category == "unresolved_partition_source" for w in warnings)


# --- issue #93: a navigation inside the final `in` expression is a source ---


def test_mcode_navigation_in_final_expression_is_a_source():
    from coop_data_doc.parsers.mcode import extract_sources

    direct = 'let Source=Sql.Database("srv","db") in Source{[Schema="dbo",Item="Orders"]}[Data]'
    refs, native = extract_sources(direct)
    assert [(r.schema_name, r.object_name) for r in refs] == [("dbo", "orders")]
    assert native == []
    combined = (
        'let Source=Sql.Database("srv","db"), '
        'A=Source{[Schema="dbo",Item="A"]}[Data], '
        'Unused=Source{[Schema="dbo",Item="Old"]}[Data] '
        'in Table.Combine({A, Source{[Schema="dbo",Item="B"]}[Data]})'
    )
    refs, _ = extract_sources(combined)
    # every reachable navigation, the inline one included; the unused step stays out
    assert [(r.schema_name, r.object_name) for r in refs] == [("dbo", "a"), ("dbo", "b")]
    joined = (
        'let Source=Sql.Database("srv","db"), A=Source{[Schema="dbo",Item="A"]}[Data] '
        'in Table.NestedJoin(A, {"k"}, Source{[Schema="dbo",Item="B"]}[Data], {"k"}, "b", JoinKind.Inner)'
    )
    refs, _ = extract_sources(joined)
    assert [(r.schema_name, r.object_name) for r in refs] == [("dbo", "a"), ("dbo", "b")]
    # a commented-out navigation in the final expression is not a source
    commented = (
        'let Source=Sql.Database("srv","db"), A=Source{[Schema="dbo",Item="A"]}[Data] '
        'in A // Source{[Schema="dbo",Item="B"]}[Data]\n'
    )
    refs, _ = extract_sources(commented)
    assert [(r.schema_name, r.object_name) for r in refs] == [("dbo", "a")]


def test_tmdl_fixture_final_expression_sources():
    graph, warnings = parse_all()
    direct = graph.nodes["pbi_table:sales.daily_direct"]
    assert _sources(direct) == [("dbo", "agg_sales_daily", "sql_database")]
    combined = graph.nodes["pbi_table:sales.sales_combined"]
    # the inline append source is kept; the unused `Leftover` step is not a source
    assert _sources(combined) == [
        ("dbo", "agg_sales_daily", "sql_database"),
        ("dbo", "fact_sales", "sql_database"),
    ]
    flagged = {w.file for w in warnings if w.category == "unresolved_partition_source"}
    assert not any("daily_direct" in f or "sales_combined" in f for f in flagged)


# --- issue #94: a table-qualified measure reference names the measure -------


def _dax_graph(dax: str, *, host_columns=(), other_columns=(), extra_measures=()):
    """One model ``x``: table ``Measures`` hosting measures ``Revenue`` and
    ``Forecast`` (= ``dax``), plus table ``Facts``."""
    from coop_data_doc.graph.model import Column, Node, NodeType
    from coop_data_doc.parsers.dax import link_measures

    g = LineageGraph()
    g.add_node(Node(id="semantic_model:x", node_type=NodeType.SEMANTIC_MODEL, name="x", schema_name="x"))
    for name, cols in (("measures", host_columns), ("facts", other_columns)):
        g.add_node(
            Node(
                id=f"pbi_table:x.{name}",
                node_type=NodeType.PBI_TABLE,
                name=name,
                schema_name="x",
                columns=[Column(name=c) for c in cols],
            )
        )
    for name, expr in (("revenue", "1"), ("forecast", dax), *extra_measures):
        g.add_node(
            Node(
                id=f"measure:x.{name}",
                node_type=NodeType.MEASURE,
                name=name,
                schema_name="x",
                metadata={"dax": expr},
            )
        )
    link_measures(g, "x")
    return g


def _forecast_targets(g):
    return {e.target_id for e in g.edges if e.source_id == "measure:x.forecast"}


def test_dax_qualified_measure_matches_unqualified():
    from coop_data_doc.parsers.dax import extract_qualified_refs

    assert extract_qualified_refs("'Measures'[Revenue] * 1.1 + Facts[amount]") == {
        ("measures", "Revenue"),
        ("facts", "amount"),
    }
    bare = _forecast_targets(_dax_graph("[Revenue] * 1.1"))
    for expr in ("'Measures'[Revenue] * 1.1", "Measures[Revenue] * 1.1", "'Measures' [Revenue] * 1.1"):
        assert _forecast_targets(_dax_graph(expr)) == bare == {"measure:x.revenue"}, expr


def test_dax_qualified_measure_on_another_table():
    # DAX lets any table qualify a measure; the dependency is the measure, and
    # a real column of that table in the same expression keeps the table edge.
    g = _dax_graph("Facts[Revenue] + SUM(Facts[amount])", other_columns=("amount",))
    assert _forecast_targets(g) == {"measure:x.revenue", "pbi_table:x.facts"}
    assert "unmatched_dax_refs" not in g.nodes["measure:x.forecast"].metadata


def test_dax_qualified_column_wins_over_same_named_measure():
    # Facts has a column named Revenue: Facts[Revenue] is that column, never the measure
    g = _dax_graph("SUM(Facts[Revenue])", other_columns=("revenue",))
    assert _forecast_targets(g) == {"pbi_table:x.facts"}
    # ...while the host-qualified name with no such column is still the measure
    g = _dax_graph("SUM(Facts[Revenue]) + 'Measures'[Revenue]", other_columns=("revenue",))
    assert _forecast_targets(g) == {"pbi_table:x.facts", "measure:x.revenue"}


def test_dax_qualified_ref_on_unknown_table_is_not_guessed():
    # the table is not in the model, so its columns cannot be checked: no measure edge
    g = _dax_graph("'Elsewhere'[Revenue] * 2")
    assert _forecast_targets(g) == set()
    # a qualified member that is neither a column nor a measure stays a column ref
    g = _dax_graph("SUM(Facts[amount])")
    assert _forecast_targets(g) == {"pbi_table:x.facts"}


def test_dax_qualified_measure_ignores_comments_and_strings():
    g = _dax_graph("1 // 'Measures'[Revenue]\n + LEN(\"Measures[Revenue]\")")
    assert _forecast_targets(g) == set()


def test_tmdl_fixture_qualified_measure_refs_and_unused_list():
    from coop_data_doc.render.markdown import _unused_measures_section, _used_measure_ids

    graph, _ = parse_all()
    keys = edge_keys(graph)
    # quoted host table: 'Ad Hoc Measures'[KPI Total] is the measure, not the table
    assert ("measure:sales.forecast", "measure:sales.kpi total", "references") in keys
    assert ("measure:sales.forecast", "pbi_table:sales.ad hoc measures", "references") not in keys
    # dim_customer[Total Sales] names a measure hosted on fact_sales; fact_sales[order_total] is a column
    assert ("measure:sales.sales plan", "measure:sales.total sales", "references") in keys
    assert ("measure:sales.sales plan", "pbi_table:sales.fact_sales", "references") in keys
    assert ("measure:sales.sales plan", "pbi_table:sales.dim_customer", "references") not in keys
    assert "measure:sales.forecast" in graph.downstream("measure:sales.kpi total")
    assert "measure:sales.sales plan" in graph.downstream("measure:sales.total sales")
    used = _used_measure_ids(graph)
    section = _unused_measures_section(graph, graph.nodes["semantic_model:sales"], used)
    assert "KPI Total" not in section
    assert "Forecast" in section and "Sales Plan" in section


def test_extract_whole_row_tables_reads_distinct_and_values_table_arguments():
    # #108: DISTINCT(table) / VALUES(table) depend on every column's values.
    tables = {"orders", "returns"}
    assert extract_whole_row_tables("COUNTROWS(DISTINCT(Orders))", tables) == {"orders"}
    assert extract_whole_row_tables("COUNTROWS ( distinct ( 'Orders' ) )", tables) == {"orders"}
    assert extract_whole_row_tables("COUNTROWS(VALUES(Returns))", tables) == {"returns"}
    # the column overload and a plain table argument name no whole row
    assert extract_whole_row_tables("COUNTROWS(DISTINCT(Orders[Product]))", tables) == set()
    assert extract_whole_row_tables("COUNTROWS(DISTINCT('Orders'[Product]))", tables) == set()
    assert extract_whole_row_tables("COUNTROWS(Orders) + COUNTROWS(FILTER(Returns, TRUE()))", tables) == set()
    # a table expression that is not a plain name errs toward used
    assert extract_whole_row_tables("COUNTROWS(DISTINCT(FILTER(Orders, [Qty] > 1)))", tables) == {"orders"}
    # comments, literals and VARs never count
    assert extract_whole_row_tables("COUNTROWS(DISTINCT(Returns)) // DISTINCT(Orders)", tables) == {"returns"}
    assert extract_whole_row_tables('"DISTINCT(Orders)" & COUNTROWS(Returns)', tables) == set()
    assert (
        extract_whole_row_tables(
            "VAR Orders = FILTER(Returns, TRUE()) RETURN COUNTROWS(DISTINCT(Orders))", tables
        )
        == set()
    )
    assert extract_whole_row_tables("COUNTROWS(DISTINCT('O''Brien'))", {"obrien"}) == {"obrien"}


def _tmdl_table_t(tmp_path, text: str):
    g, warnings = _parse_one_tmdl_table(tmp_path, "Sales", text)
    assert not warnings
    return g.nodes["pbi_table:sales.t"], g


def test_tmdl_dax_name_with_an_inner_bracket_keeps_the_properties_out_of_the_dax(tmp_path):
    # `[Price [USD]]]` is one DAX name (`]]` is an escaped `]`); a `[` inside it is a
    # character of the name, so the expression is closed and `formatString:` is a property
    g, warnings = _parse_one_tmdl_table(
        tmp_path,
        "Sales",
        "table T\n\tmeasure 'X' = SUM(Fact[Price [USD]]])\n\t\tformatString: 0\n\n\tmeasure 'Y' = 1\n",
    )
    assert not warnings
    dax = {n.name: n.metadata["dax"] for n in g.nodes.values() if n.id.startswith("measure:")}
    assert dax == {"x": "SUM(Fact[Price [USD]]])", "y": "1"}


def test_tmdl_calculated_column_with_an_inner_bracket_keeps_its_data_type_and_hidden(tmp_path):
    table, _ = _tmdl_table_t(
        tmp_path,
        "table T\n\tcolumn C = Fact[Margin [%]]] * 2\n\t\tdataType: double\n\t\tisHidden\n",
    )
    assert {c.name: c.data_type for c in table.columns} == {"c": "double"}
    assert table.metadata.get("hidden_columns") == ["c"]


def test_tmdl_properties_indented_with_spaces_under_a_tab_header_still_end_the_expression(tmp_path):
    # a file whose header uses a tab and whose properties use spaces: the raw character
    # count of the property lines is larger, but `dataType:` and a bare `isHidden` are
    # still the column's properties, never DAX
    table, _ = _tmdl_table_t(
        tmp_path,
        "table T\n\tcolumn C = Fact[A] + 1\n\t    dataType: int64\n\t    isHidden\n",
    )
    assert {c.name: c.data_type for c in table.columns} == {"c": "int64"}
    assert table.metadata.get("hidden_columns") == ["c"]
    g, warnings = _parse_one_tmdl_table(
        tmp_path / "m",
        "Sales",
        "table Fact\n\tmeasure 'X' = SUM(Fact[A])\n\t        formatString: 0\n\t        annotation Note = hi\n",
    )
    assert not warnings
    (measure,) = [n for n in g.nodes.values() if n.id.startswith("measure:")]
    assert measure.metadata["dax"] == "SUM(Fact[A])"


def test_tmdl_property_like_line_inside_an_open_string_or_comment_is_dax(tmp_path):
    # a line that reads like a property but sits inside a multi-line string literal or a
    # block comment is part of that text, so the expression does not end there
    dax = _tmdl_measure_dax(
        tmp_path / "s",
        "\tmeasure 'X' = \"a\n",
        "\t\tisHidden\n",
        '\t\t\tb"\n',
        "\t\tformatString: 0\n",
    )
    assert dax == '"a\nisHidden\nb"'
    dax = _tmdl_measure_dax(
        tmp_path / "c",
        "\tmeasure 'X' = 1 /* a\n",
        "\t\tdataType: int64\n",
        "\t\t\tb */\n",
        "\t\tformatString: 0\n",
    )
    assert dax == "1 /* a\ndataType: int64\nb */"


def test_tmdl_declarations_inside_nested_bodies_are_not_table_members(tmp_path):
    # issue #159: only a direct child of the table is a measure, column or partition; the
    # same words deeper down are text of a child block, with tabs or with spaces
    text = (
        "table Fact\n"
        "\tlineageTag: x\n"
        "\n"
        "\tcolumn A\n"
        "\t\tannotation Note =\n"
        "\t\t\t\tcolumn Phantom = 1\n"
        "\t\t\t\tcolumn 'Phantom\n"
        "\t\tdataType: int64\n"
        "\t\tisHidden\n"
        "\n"
        "\tmeasure 'Blank'\n"
        "\t\tdetailRowsDefinition =\n"
        "\t\t\t\t/*\n"
        "\t\t\t\tmeasure Ghost = 1\n"
        "\t\t\t\tpartition Ghost = m\n"
        "\t\t\t\t*/\n"
        "\t\t\t\tFact\n"
        "\n"
        "\tmeasure Last = [Blank]\n"
    )
    for name, source in (("tabs", text), ("spaces", text.replace("\t", "    "))):
        g, warnings = _parse_one_tmdl_table(tmp_path / name, "Sales", source)
        assert not warnings, name
        dax = {n.name: n.metadata["dax"] for n in g.nodes.values() if n.id.startswith("measure:")}
        assert dax == {"blank": "", "last": "[Blank]"}, name
        table = g.nodes["pbi_table:sales.fact"]
        # the column's own properties below its annotation still reach it
        assert {c.name: c.data_type for c in table.columns} == {"a": "int64"}, name
        assert table.metadata["hidden_columns"] == ["a"], name
        assert "partitions" not in table.metadata, name


def test_tmdl_members_shallower_than_the_first_line_of_the_table_are_kept(tmp_path):
    # an over-indented first property does not set the depth of the table's members: a
    # shallower line cannot be inside anything, so its object is read (or reported)
    g, warnings = _parse_one_tmdl_table(
        tmp_path,
        "Sales",
        "table Fact\n"
        "\t\tlineageTag: x\n"
        "\tcolumn A\n"
        "\t\tdataType: int64\n"
        "\tmeasure Total = SUM(Fact[A])\n"
        "\tmeasure 'Bad name\n",
    )
    assert [w.category for w in warnings] == ["tmdl_parse"]
    assert "line 6" in warnings[0].message
    assert [n.id for n in g.nodes.values() if n.id.startswith("measure:")] == ["measure:sales.total"]
    assert {c.name: c.data_type for c in g.nodes["pbi_table:sales.fact"].columns} == {"a": "int64"}


def test_tmdl_member_indented_with_other_whitespace_is_reported_not_dropped(tmp_path):
    # tabs mixed with spaces: `    measure Odd` may be a member of the table or text inside
    # the block above, so it is neither documented nor lost without a word
    g, warnings = _parse_one_tmdl_table(
        tmp_path,
        "Sales",
        "table Fact\n"
        "\tmeasure Total = 1\n"
        "\t\tformatStringDefinition =\n"
        "            VAR column = 1\n"
        "            RETURN\n"
        "            column > 0\n"
        "    measure Odd = 2\n",
    )
    assert [w.category for w in warnings] == ["tmdl_parse"]
    assert "line 7" in warnings[0].message and "measure Odd = 2" in warnings[0].message
    assert [n.id for n in g.nodes.values() if n.id.startswith("measure:")] == ["measure:sales.total"]


def test_tmdl_unreadable_header_warns_in_any_keyword_case(tmp_path):
    # issue #160: the report of a header no pattern reads does not depend on its case
    g, warnings = _parse_one_tmdl_table(
        tmp_path,
        "Sales",
        "TABLE Fact\n"
        "\tMEASURE 'Unterminated = SUM(Fact[A])\n"
        "\tCoLuMn 'Unterminated\n"
        "\thierarchy H\n"
        "\t\tlevel Year\n"
        "\t\t\tCOLUMN : Year\n",
    )
    assert [w.category for w in warnings] == ["tmdl_parse", "tmdl_parse"]
    assert [w.message.split(":")[0] for w in warnings] == ["line 2", "line 3"]
    assert "pbi_table:sales.fact" in g.nodes


def test_tmdl_model_level_keywords_in_any_case(tmp_path):
    # issue #160: relationships, shared expressions and entity partitions too
    def parsed(name: str, k) -> tuple[dict, dict]:
        defn = tmp_path / name / "Sales.SemanticModel" / "definition"
        defn.mkdir(parents=True)
        (defn / "model.tmdl").write_text(
            f"{k('relationship')} r1\n"
            f"\t{k('isActive')}: false\n"
            f"\t{k('crossFilteringBehavior')}: {k('bothDirections')}\n"
            f"\t{k('fromCardinality')}: {k('one')}\n"
            f"\t{k('toCardinality')}: {k('many')}\n"
            f"\t{k('fromColumn')}: Fact.Key\n"
            f"\t{k('toColumn')}: 'Dim Date'.Key\n"
            "\n"
            f"{k('expression')} 'My Source' =\n"
            "\t\tlet\n"
            "\t\t    Annotation = 1,\n"
            "\t\t    Source = Annotation\n"
            "\t\tin\n"
            "\t\t    Source\n"
            f"\t{k('annotation')} Note = x\n"
            "\n"
            f"{k('table')} Fact\n"
            f"\t{k('partition')} p = {k('entity')}\n"
            f"\t\t{k('mode')}: {k('directQuery')}\n"
            f"\t\t{k('source')}\n"
            f"\t\t\t{k('entityName')}: Orders\n"
            f"\t\t\t{k('expressionSource')}: 'My Source'\n",
            encoding="utf-8",
        )
        config = Config(repos={"pbi": RepoConfig(path=str(tmp_path / name), include=["**/*.tmdl"])})
        g = LineageGraph()
        assert not parse_tmdl(crawl(config)[0].by_kind(FileKind.TMDL), g)
        metadata = [dict(g.nodes[i].metadata) for i in ("semantic_model:sales", "pbi_table:sales.fact")]
        for item in metadata:  # the hashes of the file's own text
            item.pop("definition_hash", None)
            item.pop("definition_hashes", None)
        return metadata[0], metadata[1]

    model, table = canonical = parsed("canonical", str)
    # an M step may itself be named `Annotation`: it does not end the expression
    assert model["expressions"] == {"my source": "let\nAnnotation = 1,\nSource = Annotation\nin\nSource"}
    (relationship,) = model["relationships"]
    assert relationship["active"] is False and relationship["bidirectional"] is True
    assert table["entity_source"] == {"entity": "Orders", "expression": "My Source"}
    assert parsed("upper", str.upper) == canonical


def test_tmdl_keyword_case_does_not_cut_dax_short(tmp_path):
    # a lone DAX word that only looks like a boolean property once its case is ignored
    # (`island`) stays in the expression; `isHidden` in any case still ends it
    dax = _tmdl_measure_dax(
        tmp_path / "dax",
        "\tmeasure 'X' =\n",
        "\t\tVAR island = 1\n",
        "\t\tRETURN\n",
        "\t\tisland\n",
        "\t\tISHIDDEN\n",
        "\t\tFORMATSTRING: 0\n",
    )
    assert dax == "VAR island = 1\nRETURN\nisland"


def test_tmdl_measure_home_marker_does_not_depend_on_fragment_order(tmp_path):
    # issue #161: a table split over two files is judged on all of its columns, so its page
    # and the unused-columns list are the same whichever file sorts first
    from coop_data_doc.graph.model import Edge, EdgeType, Node, NodeType
    from coop_data_doc.render.markdown import render_markdown
    from coop_data_doc.render.unused_fields import unused_fields

    def columns(hidden: str) -> str:
        return (
            f"\tcolumn Amount\n\t\tdataType: int64\n{hidden}\t\tsourceColumn: [Amount]\n\n"
            f"\tcolumn Count\n\t\tdataType: int64\n{hidden}\t\tsourceColumn: [Count]\n\n"
            '\tpartition Sales = calculated\n\t\tsource = ROW("Amount",1,"Count",2)\n'
        )

    table = "table Sales\n"
    measure = "\tmeasure Actual = SUM(Sales[Amount])\n"
    visible, hidden = columns(""), columns("\t\tisHidden\n")
    cases = {
        "measure first": ([table + measure, table + visible], False),
        "columns first": ([table + visible, table + measure], False),
        "combined": ([table + measure + visible], False),
        "hidden only": ([table + measure + hidden], True),
        "hidden only, measure first": ([table + measure, table + hidden], True),
        "hidden only, columns first": ([table + hidden, table + measure], True),
    }
    for name, (fragments, is_home) in cases.items():
        base = tmp_path / name.replace(" ", "-").replace(",", "")
        tables = base / "Model.SemanticModel" / "definition" / "tables"
        tables.mkdir(parents=True)
        for index, text in enumerate(fragments):
            (tables / f"{index}.tmdl").write_text(text, encoding="utf-8")
        config = Config(repos={"pbi": RepoConfig(path=str(base), include=["**/*.tmdl"])})
        g = LineageGraph()
        assert not parse_tmdl(crawl(config)[0].by_kind(FileKind.TMDL), g), name
        sales = g.nodes["pbi_table:model.sales"]
        assert [c.name for c in sales.columns] == ["amount", "count"], name
        assert sales.metadata.get("measure_table", False) is is_home, name
        assert g.nodes["measure:model.actual"].metadata["home_table"] == sales.id, name
        references = {k[:2] for k in edge_keys(g) if k[2] == "references"}
        assert references == {("measure:model.actual", sales.id)}, name

        report = g.add_node(Node(id="report:dash", node_type=NodeType.REPORT, name="dash"))
        model = g.nodes["semantic_model:model"]
        g.add_edge(Edge(source_id=model.id, target_id=report.id, edge_type=EdgeType.FEEDS))
        unused = unused_fields(g, model)
        assert unused.tables == [], name
        listed = [(t.id, column, hid) for t, column, hid in unused.columns]
        assert listed == ([] if is_home else [(sales.id, "count", False)]), name
        render_markdown(g, base / "docs", "Test")
        (page,) = (base / "docs" / "pbi_table").glob("*.md")
        assert ("Measure home table" in page.read_text(encoding="utf-8")) is is_home, name


def test_tmdl_measure_visibility_only_uses_direct_properties(tmp_path):
    from coop_data_doc.render.markdown import render_node_page

    text = (
        "table Fact\n"
        "\tmeasure Base = 1\n"
        "\t\tformatString: 0\n"
        "\t\tISHidden: TRUE\n"
        "\tmeasure Empty\n"
        "\t\tisHidden\n"
        "\tmeasure Visible = [Base]\n"
        "\t\tisHidden: false\n"
        "\tmeasure Nested = 2\n"
        "\t\tannotation Note =\n"
        "\t\t\tisHidden\n"
        "\tmeasure Fenced = ```\n"
        "\t\t/*\n"
        "\t\tisHidden\n"
        "\t\t*/ 3\n"
        "\t\t```\n"
        "\tcolumn Flag\n"
        "\t\tisHidden\n"
    )
    for folder, source in [("tabs", text), ("spaces", text.expandtabs(4))]:
        graph, warnings = _parse_one_tmdl_table(tmp_path / folder, "Sales", source)
        assert not warnings
        for name in ["base", "empty", "visible", "nested", "fenced"]:
            measure = graph.nodes[f"measure:sales.{name}"]
            hidden = name in {"base", "empty"}
            assert measure.metadata.get("hidden") is (True if hidden else None)
            page = render_node_page(graph, measure, tmp_path / "measure.md")
            assert ("**Hidden in the model**" in page) == hidden
        assert "measure:sales.base" in graph.upstream("measure:sales.visible")


def test_bim_measure_visibility_uses_boolean_and_keeps_lineage(tmp_path):
    from coop_data_doc.parsers.bim import parse_bim

    measures = [
        {"name": "Base", "expression": "1", "isHidden": True, "description": "helper"},
        {"name": "Visible", "expression": "[Base]", "isHidden": False},
        {"name": "Default", "expression": "2"},
    ]
    (tmp_path / "model.bim").write_text(
        json.dumps({"name": "Sales", "model": {"tables": [{"name": "Fact", "measures": measures}]}})
    )
    config = Config(repos={"pbi": RepoConfig(path=str(tmp_path), include=["**/*.bim"])})
    inventory, _ = crawl(config)
    graph = LineageGraph()
    assert not parse_bim(inventory.by_kind(FileKind.BIM), graph)
    nodes = json.loads(to_json_str(graph))["nodes"]
    assert nodes["measure:sales.base"]["metadata"]["hidden"] is True
    for name in ("visible", "default"):
        assert "hidden" not in nodes[f"measure:sales.{name}"]["metadata"]
    assert "measure:sales.base" in graph.upstream("measure:sales.visible")


def test_tmdl_mixed_indent_bare_hidden_before_format(tmp_path):
    graph, _ = _parse_one_tmdl_table(
        tmp_path, "Sales", "table T\n\tmeasure X = 1\n\t    isHidden\n\t    formatString: 0\n"
    )
    measure = graph.nodes["measure:sales.x"]
    assert measure.metadata["dax"] == "1"
    assert measure.metadata["hidden"] is True
