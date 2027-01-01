"""End-to-end CLI fixtures: two independent offline scans and a saved report."""

import json

from test_cli import run
from test_compare_adapter import report as report  # noqa: PLC0414


def prepare(tmp_path, data):
    for label, columns, extra in (
        ("a", ", qty int NULL", "CREATE VIEW dbo.WidgetView AS SELECT id FROM dbo.Widget;"),
        ("b", "", "CREATE PROCEDURE dbo.Legacy AS SELECT 1;"),
    ):
        folder = tmp_path / label
        folder.mkdir()
        (folder / "t.sql").write_text(f"CREATE TABLE dbo.Widget (id int NOT NULL{columns});")
        (folder / "extra.sql").write_text(extra)
        config = tmp_path / f"{label}.yml"
        config.write_text(
            f'project_name: Estate {label}\nrepos:\n  sql: {{path: ./{label}, include: ["**/*.sql"]}}\noutput: {{dir: ./docs{label}, site_dir: ./site{label}}}\n'
        )
        assert run(["scan", "--non-interactive", "--config", str(config)], tmp_path).exit_code == 0
    data["notes"] = ["SELECT DO_NOT_COPY"]
    data["changes"][1]["detail"] = "SELECT DO_NOT_COPY"
    (tmp_path / "compare.json").write_text(json.dumps(data))
    return [
        "compare-impact",
        "compare.json",
        "--source",
        "a.yml",
        "sql",
        "--target",
        "b.yml",
        "sql",
        "--attest-inputs",
    ]


def test_side_scoped_impacts(tmp_path, report):
    args = prepare(tmp_path, report)
    result = run(args + ["--out", "review"], tmp_path)
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["binding"] == "caller_attested"
    assert data["sides"]["source"]["impacts"] == {
        "gold_table:dbo.widget": ["view:dbo.widgetview"],
        "view:dbo.widgetview": [],
    }
    assert data["sides"]["target"]["impacts"] == {"gold_table:dbo.widget": [], "stored_proc:dbo.legacy": []}
    assert data["evidence"] == {"source": "missing", "target": "missing"}
    assert "DO_NOT_COPY" not in result.output
    for label in ("source", "target"):
        page = (tmp_path / "review" / label / "index.html").read_text(encoding="utf-8")
        assert f"Comparison: {label}" in page and "Coverage: missing" in page
        assert "DO_NOT_COPY" not in page and "add column" not in page
    assert run(args + ["--out", "review"], tmp_path).exit_code == 1


def test_refusals(tmp_path, report):
    args = prepare(tmp_path, report)
    assert run(args[:-1], tmp_path).exit_code == 2
    for bad in ["b/new", "docsa/page", "siteb/test"]:
        assert run(args + ["--out", bad], tmp_path).exit_code == 1
        assert not (tmp_path / bad).exists()
    for i, value in [(3, "b.yml"), (6, "a.yml"), (4, "missing")]:
        changed = args.copy()
        changed[i] = value
        assert run(changed, tmp_path).exit_code == 1
    for text in [
        "{bad",
        '{"ok":true,"ok":false}',
        json.dumps(report | {"complete": False}),
        json.dumps(report | {"target": report["source"]}),
    ]:
        (tmp_path / "compare.json").write_text(text)
        result = run(args + ["--out", "review"], tmp_path)
        assert result.exit_code == 1 and "DO_NOT_COPY" not in result.output
        assert not (tmp_path / "review").exists()


def test_missing_definition_withholds_alter(tmp_path, report):
    report["changes"][1]["name"] = "unmatched"
    args = prepare(tmp_path, report)
    (tmp_path / "docsa" / "diagnostics.json").unlink()
    result = run(args + ["--out", "review"], tmp_path)
    assert result.exit_code == 2
    data = json.loads(result.output)
    assert data["sides"]["source"]["diagnostics"] == "not read"
    assert data["status"] == "unresolved" and len(data["unresolved"]) == 2
    assert all("gold_table:dbo.widget" not in side["impacts"] for side in data["sides"].values())
    assert "Unresolved changes across both sides: 1" in (tmp_path / "review/source/index.html").read_text(
        encoding="utf-8"
    )


def test_distinct_viewer_titles(tmp_path, report):
    args = prepare(tmp_path, report)
    assert run(args + ["--out", "review"], tmp_path).exit_code == 0
    for side, name in [("source", "Estate a"), ("target", "Estate b")]:
        page = (tmp_path / "review" / side / "index.html").read_text(encoding="utf-8")
        assert f"<h1>Lineage: {name}</h1>" in page


def test_dangling_link_is_uncertainty_not_downstream_or_removed(tmp_path, report):
    args = prepare(tmp_path, report)
    path = tmp_path / "docsb/graph.json"
    graph = json.loads(path.read_text(encoding="utf-8"))
    table, missing, proc = "gold_table:dbo.widget", "view:dbo.missing", "stored_proc:dbo.legacy"
    graph["edges"].extend(
        [
            {"source_id": table, "target_id": missing, "edge_type": "feeds"},
            {"source_id": missing, "target_id": proc, "edge_type": "feeds"},
        ]
    )
    path.write_text(json.dumps(graph), encoding="utf-8")
    response = run(args + ["--out", "review"], tmp_path)
    assert response.exit_code == 0
    side = json.loads(response.output)["sides"]["target"]
    assert side["impacts"][table] == []
    assert {table, proc} <= set(side["untraced"])
    page = (tmp_path / "review/target/index.html").read_text(encoding="utf-8")
    data = json.loads(
        page.split('<script type="application/json" id="coopLineageData">')[1].split("</script>")[0]
    )
    assert data["impact"]["gone"] == []
    assert table in data["impact"]["untraced_changed"]


def test_second_viewer_failure_cleans_staging_and_allows_retry(tmp_path, report, monkeypatch):
    from coop_data_doc import compare_impact

    args = prepare(tmp_path, report) + ["--out", "review"]
    original = compare_impact.write_lineage_view
    before = set(tmp_path.iterdir())
    writes = []

    def fail_target(directory, *args, **kwargs):
        writes.append(directory.name)
        assert not (tmp_path / "review").exists()
        if directory.name == "target":
            raise OSError("synthetic target failure")
        return original(directory, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(compare_impact, "write_lineage_view", fail_target)
        assert run(args, tmp_path).exit_code == 1
    assert writes == ["source", "target"]
    assert set(tmp_path.iterdir()) == before
    retry = run(args, tmp_path)
    assert retry.exit_code == 0
    for side in ("source", "target"):
        page = tmp_path / "review" / side / "index.html"
        assert page.is_file() and json.loads(retry.output)["sides"][side]["viewer"] == str(page)


def test_destination_created_during_render_not_replaced(tmp_path, report, monkeypatch):
    from coop_data_doc import compare_impact

    args = prepare(tmp_path, report) + ["--out", "review"]
    original = compare_impact.write_lineage_view
    destination = tmp_path / "review"

    def create_destination(directory, *args, **kwargs):
        if directory.name == "target":
            destination.mkdir()
        return original(directory, *args, **kwargs)

    monkeypatch.setattr(compare_impact, "write_lineage_view", create_destination)
    assert run(args, tmp_path).exit_code == 1
    assert list(destination.iterdir()) == []
