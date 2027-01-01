"""Offline comparison impact. Only sanitized graph identities cross into the viewer."""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from coop_data_doc.compare_adapter import CompareSide, comparison_seeds
from coop_data_doc.config import Config
from coop_data_doc.graph.model import LineageGraph
from coop_data_doc.render.lineage_view import impact_from_map, untraced_reasons, write_lineage_view


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _read(path: Path) -> dict:
    data = json.loads(path.read_bytes(), object_pairs_hook=_unique)
    if not isinstance(data, dict):
        raise TypeError("expected an object")
    return data


def _issues(path: Path) -> list[dict] | None:
    try:
        issues = _read(path)["issues"]
    except (KeyError, OSError, TypeError, ValueError):
        return None
    if not isinstance(issues, list) or not all(
        isinstance(i, dict) and i.get("severity") in ("warning", "error", "info") for i in issues
    ):
        return None
    return issues


@contextmanager
def _stage_viewers(out: Path | None):
    """Render both pages on the destination filesystem before exposing either."""
    if out is None:
        yield None
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent, prefix=".compare-impact-") as scratch:
        staged = Path(scratch) / "pages"
        yield staged
        # A destination may have appeared since the CLI's overlap checks.
        if out.exists() or out.is_symlink():
            raise FileExistsError(out)
        staged.rename(out)


def _observed_graph(graph: LineageGraph) -> LineageGraph:
    """Never traverse through an absent endpoint. Retain the original for diagnostics."""
    edges = [e for e in graph.edges if e.source_id in graph.nodes and e.target_id in graph.nodes]
    if len(edges) == len(graph.edges):
        return graph
    return LineageGraph(nodes=graph.nodes, edges=edges)


def compare_impact(
    report_path: Path, inputs: dict[str, tuple[Config, str]], *, attested: bool, out: Path | None
) -> dict:
    """Require explicit caller attestation; neither graph nor report has a shared snapshot ID."""
    if attested is not True:
        raise ValueError("attestation required")
    report = _read(report_path)
    sides = {}
    diagnostics = {}
    paths = set()
    roots = set()
    for label, (config, repo) in inputs.items():
        folder = config.output_dir()
        path = (folder / "graph.json").resolve()
        if path in paths or repo not in config.repos or not repo.strip():
            raise ValueError("distinct graphs and known repositories required")
        root = config.repo_root(repo)
        if root in roots:
            raise ValueError("distinct SQL roots required")
        roots.add(root)
        paths.add(path)
        graph = LineageGraph.model_validate(_read(path))
        description = report.get(label)
        if not isinstance(description, dict) or description.get("database") != root.name:
            raise ValueError("side folder mismatch")
        diagnostics[label] = _issues(folder / "diagnostics.json")
        sides[label] = CompareSide(graph, repo, root.name, fresh=attested, single_sql_repo=attested)
    result = comparison_seeds(report, **sides)
    if result["status"] == "invalid_comparison":
        raise ValueError("invalid comparison")
    result["scope"] = "Observed links only. Empty results do not establish zero impact."
    result["binding"] = "caller_attested"
    result["sides"] = {}
    with _stage_viewers(out) as staged:
        for label, side in sides.items():
            graph, issues = side.graph, diagnostics[label]
            observed = _observed_graph(graph)
            impacts = {m[label]: observed.downstream(m[label]) for m in result["matches"] if label in m}
            reasons, unattached = untraced_reasons(graph, issues)
            coverage = result["evidence"][label]
            if coverage == "complete" and (issues is None or reasons or unattached):
                coverage = "unknown" if issues is None else "partial"
                result["evidence"][label] = coverage
            summary = result["sides"][label] = {
                "impacts": impacts,
                "diagnostics": "read" if issues is not None else "not read",
                "untraced": sorted(reasons),
                "unattached": len(unattached),
            }
            if staged is not None and out is not None:
                directory = staged / label
                write_lineage_view(
                    directory,
                    graph,
                    inputs[label][0].project_name,
                    issues=issues,
                    impact=impact_from_map(graph, impacts),
                    comparison={
                        "side": label,
                        "coverage": coverage,
                        "unresolved": len({row["index"] for row in result["unresolved"]}),
                        "actions": {m[label]: m["action"] for m in result["matches"] if label in m},
                    },
                )
                summary["viewer"] = str(out / label / "index.html")
    return result
