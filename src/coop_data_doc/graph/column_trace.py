"""Direct SQL column evidence shared by the CLI and the offline viewer."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from .model import EdgeType, LineageGraph, Node, NodeType, normalize_identifier

SQL_OBJECTS = {NodeType.VIEW, NodeType.GOLD_TABLE, NodeType.SILVER_TABLE, NodeType.BRONZE_TABLE}


@dataclass(frozen=True)
class Source:
    reference: str
    column: str
    node: str | None
    writer: str | None
    problem: str | None


class ColumnIndex:
    """One snapshot per render/CLI call, never cached across graph mutations."""

    def __init__(self, graph: LineageGraph):
        self.readers: dict[str, dict[str, set[str]]] = {}
        self.writers: dict[str, dict[str, Node]] = defaultdict(dict)
        for edge in graph.edges:
            reader = graph.nodes.get(edge.source_id)
            source = graph.nodes.get(edge.target_id)
            if reader is None or source is None or source.node_type not in SQL_OBJECTS:
                continue
            if edge.edge_type == EdgeType.WRITES:
                self.writers[source.id][reader.id] = reader
            elif edge.edge_type == EdgeType.READS:
                names = self.readers.setdefault(reader.id, {})
                for name in (source.qualified_display, source.name):
                    names.setdefault(normalize_identifier(name), set()).add(source.id)

    def steps(self, node: Node) -> dict[str, list[Source]]:
        """Resolve names only against the actual reader, never another writer."""
        steps: dict[str, list[Source]] = defaultdict(list)

        def collect(reader: Node, mappings: dict, writer: str | None = None) -> None:
            if not mappings or not isinstance(mappings, dict):
                return
            names = self.readers.get(reader.id, {})
            for target, sources in sorted(mappings.items()):
                if not isinstance(sources, list):
                    continue
                for ref in sorted({s for s in sources if isinstance(s, str)}):
                    table, _, column = normalize_identifier(ref).rpartition(".")
                    candidates = names.get(table, set()) if column else set()
                    uid = next(iter(candidates)) if len(candidates) == 1 else None
                    problem = None if uid else ("ambiguous" if candidates else "unresolved")
                    steps[normalize_identifier(target)].append(Source(ref, column, uid, writer, problem))

        collect(node, node.metadata.get("column_lineage", {}))
        for uid, writer in sorted(self.writers.get(node.id, {}).items()):
            # Old graphs may report SELECT aliases as implicit INSERT targets.
            if writer.metadata.get("dml_targets_verified") is not True:
                continue
            mappings = writer.metadata.get("dml_column_lineage")
            if isinstance(mappings, dict):
                collect(writer, mappings.get(node.id, {}), uid)
        return dict(steps)


def source_columns(graph: LineageGraph, nid: str, column: str) -> list[str]:
    """Legacy CLI endpoints, not assertions of complete upstream coverage."""
    seen = set()
    pending = [(nid, normalize_identifier(column))]
    result = set()
    index = ColumnIndex(graph)
    cache = {}
    while pending:
        uid, col = pending.pop()
        if (uid, col) in seen:
            continue
        seen.add((uid, col))
        node = graph.nodes[uid]
        if uid not in cache:
            cache[uid] = index.steps(node)
        sources = cache[uid].get(col)
        if not sources:
            suffix = " (unknown mapping)" if uid in index.writers else ""
            result.add(f"{node.qualified_display}.{col}{suffix}")
        else:
            for source in sources:
                if source.node:
                    pending.append((source.node, source.column))
                else:
                    result.add(f"{source.reference} ({source.problem} node)")
    return sorted(result)
