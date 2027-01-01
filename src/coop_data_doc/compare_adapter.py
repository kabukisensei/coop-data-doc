"""Map decoded schema-compare JSON to observed lineage seeds. No I/O or SQL.

Never use a successful match or an empty list as proof of complete impact.
Pass the IDs to the existing traversal for *that side*, retaining its evidence.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass

from coop_data_doc.coverage import evidence_summary
from coop_data_doc.graph.model import LineageGraph, Node, NodeType


@dataclass(frozen=True)
class CompareSide:
    """Caller binding: fresh means checked against this exact comparison input.

    SQL IDs can collapse definitions across repos. Only attest single_sql_repo
    for a graph built from one SQL repo with no identity collisions. A folder
    basename from the report alone is not provenance. Other (BI) inputs are OK.
    """

    graph: LineageGraph
    repo: str
    database: str
    fresh: bool = False
    single_sql_repo: bool = False


_KINDS = {
    (NodeType.BRONZE_TABLE, None): "table",
    (NodeType.SILVER_TABLE, None): "table",
    (NodeType.GOLD_TABLE, None): "table",
    (NodeType.VIEW, None): "view",
    (NodeType.VIEW, "inline_tvf"): "function",
    (NodeType.STORED_PROC, None): "procedure",
    (NodeType.STORED_PROC, "trigger"): "trigger",
    (NodeType.STORED_PROC, "scalar_function"): "function",
    (NodeType.STORED_PROC, "table_function"): "function",
}
_SQL_TYPES = {kind for kind, _ in _KINDS}
_SIDES = {"add": ("source",), "drop": ("target",), "alter": ("source", "target")}


def _valid(report: object) -> bool:
    if (
        not isinstance(report, dict)
        or report.get("ok") is not True
        or report.get("state") != "ok"
        or report.get("complete") is not True
    ):
        return False
    for label in ("source", "target"):
        side = report.get(label)
        if (
            not isinstance(side, dict)
            or side.get("kind") != "sql source"
            or not isinstance(side.get("database"), str)
            or not side["database"].strip()
        ):
            return False
    changes, counts = report.get("changes"), report.get("counts")
    if not isinstance(changes, list) or not isinstance(counts, dict):
        return False
    expected = Counter(total=len(changes), add=0, drop=0, alter=0, unknown=0, destructive=0, cosmetic=0)
    seen = set()
    for change in changes:
        if not isinstance(change, dict) or any(
            not isinstance(change.get(k), str) or not change[k].strip()
            for k in ("action", "schema", "name", "kind")
        ):
            return False
        action = change["action"]
        if (
            action not in _SIDES
            or change.get("case_only", False) is not False
            or change["kind"] not in _KINDS.values()
        ):
            return False
        if type(change.get("destructive", False)) is not bool or not isinstance(
            change.get("cosmetic", ""), str
        ):
            return False
        identity = (change["schema"].lower(), change["name"].lower(), change["kind"])
        if identity in seen:
            return False
        seen.add(identity)
        expected[action] += 1
        expected["destructive"] += bool(change.get("destructive"))
        expected["cosmetic"] += bool(change.get("cosmetic"))
    return all(type(counts.get(k)) is int and counts[k] == v for k, v in expected.items())


def _index(side: CompareSide, description: dict) -> dict[tuple[str, str], list[Node]] | None:
    if (
        side.fresh is not True
        or side.single_sql_repo is not True
        or not side.repo
        or not side.database
        or description.get("database") != side.database
    ):
        return None
    source = side.graph.coverage.get("sources", {}).get(side.repo, {})
    if source.get("availability") != "local" or type(source.get("files")) is not int or source["files"] <= 0:
        return None
    index = defaultdict(list)
    for key, node in side.graph.nodes.items():
        if node.node_type not in _SQL_TYPES:
            continue
        if key != node.id or node.metadata.get("repo_key", side.repo) != side.repo:
            return None
        index[node.schema_name.lower(), node.name.lower()].append(node)
    return index


def comparison_seeds(
    report: object, *, source: CompareSide | None = None, target: CompareSide | None = None
) -> dict:
    """Return only side-qualified graph IDs, change offsets and safe status codes.

    Invalid/partial reports yield no matches. A missing, stale, ambiguous or
    mismatched required side withholds the whole change, including both halves
    of an alter. Evidence describes observed scope, not deployment safety.
    """
    result = {"status": "invalid_comparison", "matches": [], "unresolved": [], "evidence": {}}
    if not _valid(report):
        return result
    indexes = {}
    for label, side in [("source", source), ("target", target)]:
        index = _index(side, report.get(label)) if side else None
        indexes[label] = index
        result["evidence"][label] = evidence_summary(side.graph)["state"] if index is not None else "unknown"
    for number, change in enumerate(report["changes"]):
        ids = {}
        for label in _SIDES[change["action"]]:
            index = indexes[label]
            key = (change["schema"].lower(), change["name"].lower())
            candidates = index.get(key, []) if index is not None else []
            if len(candidates) != 1:
                reason = "unverified_side" if index is None else ("ambiguous" if candidates else "missing")
            else:
                node = candidates[0]
                kind = node.metadata.get("object_kind")
                if (
                    not node.source_file.strip()
                    or node.metadata.get("external_source")
                    or node.metadata.get("unresolved")
                    or node.metadata.get("skipped")
                    or node.metadata.get("parse_quality") == "regex_fallback"
                ):
                    reason = "unverified_definition"
                elif (kind is not None and not isinstance(kind, str)) or _KINDS.get(
                    (node.node_type, kind)
                ) != change["kind"]:
                    reason = "kind_mismatch"
                elif node.id != Node.make_id(node.node_type, *key):
                    reason = "identity_mismatch"
                else:
                    ids[label] = node.id
                    continue
            result["unresolved"].append({"index": number, "side": label, "reason": reason})
        if len(ids) == len(_SIDES[change["action"]]):
            result["matches"].append({"index": number, "action": change["action"], **ids})
    result["status"] = "unresolved" if result["unresolved"] else "observed"
    return result
