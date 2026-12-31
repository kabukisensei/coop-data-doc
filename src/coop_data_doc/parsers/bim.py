"""model.bim (Tabular Object Model JSON) parsing (Module 3).

Same outputs as the TMDL parser, sourced from the legacy JSON model format.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from coop_data_doc.config import ParseWarning
from coop_data_doc.crawler import FileEntry
from coop_data_doc.graph.model import (
    Column,
    Edge,
    EdgeType,
    LineageGraph,
    Node,
    NodeType,
    merge_relationships,
    normalize_identifier,
)
from coop_data_doc.parsers.dax import link_calculated_tables, link_measures
from coop_data_doc.parsers.tmdl import (
    _attach_native_sql,
    _attach_partition_source,
    _mark_partition_unresolved,
    model_root,
)


def _expression_text(expression) -> str:
    if isinstance(expression, list):
        return "\n".join(str(part) for part in expression)
    return str(expression or "")


def _dict_entries(value, label: str, file: str, warnings: list[ParseWarning]) -> list[dict]:
    """The dict entries of a parsed-JSON .bim collection. A malformed shape (a
    non-list collection, a non-dict entry) degrades to a ``bim_parse`` warning
    and is skipped — the parser never raises on malformed input (hard rule 3,
    issue #41)."""
    if not value:
        return []
    if not isinstance(value, list):
        warnings.append(
            ParseWarning(file=file, message=f"{label} is not a JSON array — skipped", category="bim_parse")
        )
        return []
    out: list[dict] = []
    for index, item in enumerate(value):
        if isinstance(item, dict):
            out.append(item)
        else:
            warnings.append(
                ParseWarning(
                    file=file,
                    message=f"{label}[{index}] is not a JSON object — skipped",
                    category="bim_parse",
                )
            )
    return out


def _member_id(
    graph: LineageGraph, model: Node, kind: NodeType, name: str, warnings: list[ParseWarning]
) -> str | None:
    # Dots in a folder or member can yield the same flattened id across models.
    key = Node.make_id(kind, model.name, name)
    prior = graph.nodes.get(key)
    if prior is not None:
        warnings.append(
            ParseWarning(
                file=model.source_file,
                category="identity_collision",
                message=f"{key} also belongs to {prior.schema_name} in {prior.source_file}; "
                "use unique member and model names",
            )
        )
        return None
    return key


def parse_bim(
    entries: list[FileEntry],
    graph: LineageGraph,
    *,
    on_file: Callable[..., None] | None = None,
) -> list[ParseWarning]:
    """Extract semantic-model nodes/edges from model.bim JSON files.

    ``on_file`` (optional) is called once per entry for progress reporting.
    """
    warnings: list[ParseWarning] = []
    # Resolve duplicate names symmetrically, before any table or measure ids are made.
    models: list[tuple[FileEntry, dict, str | None]] = []
    for entry in entries:
        if on_file:
            on_file(entry.path)
        try:
            data = json.loads(Path(entry.abs_path).read_text(encoding="utf-8-sig", errors="replace"))
        except (OSError, json.JSONDecodeError) as exc:
            warnings.append(ParseWarning(file=entry.path, message=str(exc), category="bim_parse"))
            continue
        # valid JSON but not a TOM object (e.g. a top-level array) — degrade to
        # a warning and skip, never raise (hard rule 3, issue #41)
        if not isinstance(data, dict):
            warnings.append(
                ParseWarning(
                    file=entry.path,
                    message=f"{PurePosixPath(entry.path).name} is not a JSON object",
                    category="bim_parse",
                )
            )
            continue
        model = data.get("model") or {}
        if not isinstance(model, dict):
            warnings.append(
                ParseWarning(
                    file=entry.path, message="'model' is not a JSON object — skipped", category="bim_parse"
                )
            )
            model = {}
        raw = data.get("name")
        models.append((entry, model, raw if isinstance(raw, str) and raw.strip() else None))

    counts = Counter(normalize_identifier(raw) for _, _, raw in models if raw)
    existing_ids = set(graph.nodes)
    by_scope = {
        tuple(node.metadata["source_identity"]): node
        for node in graph.nodes.values()
        if node.node_type is NodeType.SEMANTIC_MODEL and node.metadata.get("source_identity")
    }
    for entry, model, raw in models:
        path = PurePosixPath(entry.path)
        model_name = raw or path.stem
        key = normalize_identifier(model_name)
        root, root_name = model_root(entry.path)
        folder = root_name if root.lower().endswith(".semanticmodel") else path.parent.name
        fallback = bool(
            raw
            and folder
            and (
                key in {"semanticmodel", "model"}
                or counts[key] > 1
                or Node.make_id(NodeType.SEMANTIC_MODEL, "", model_name) in existing_ids
            )
        )
        if fallback:
            model_name = folder
        model_key = normalize_identifier(model_name)
        identity = [
            entry.repo_key,
            root
            if any(part.lower().endswith(".semanticmodel") for part in PurePosixPath(root).parts)
            else entry.path,
        ]
        model_id = Node.make_id(NodeType.SEMANTIC_MODEL, "", model_name)
        scoped = by_scope.get(tuple(identity))
        if scoped is not None and scoped.id != model_id:
            warnings.append(
                ParseWarning(
                    file=entry.path,
                    category="identity_collision",
                    message=f"semantic models '{model_name}' in {entry.path} and '{scoped.name}' in "
                    f"{scoped.source_file or identity[1]} share one model folder; use separate folders",
                )
            )
            continue
        existing = graph.nodes.get(model_id)
        if existing is not None and (
            existing.metadata.get("source_identity") != identity or existing.source_file != entry.path
        ):
            other_scope = existing.metadata.get("source_identity") or []
            other = existing.source_file or (
                str(other_scope[1]) if len(other_scope) > 1 else "another source"
            )
            if other_scope and other_scope[0] != entry.repo_key:
                other = f"{other_scope[0]}:{other}"
            name_origin = f"folder of {entry.path}, JSON name '{raw}'" if fallback else entry.path
            warnings.append(
                ParseWarning(
                    file=entry.path,
                    category="identity_collision",
                    message=(
                        f"semantic model '{model_name}' ({name_origin}) is also the name of the model "
                        f"in {other} ('{existing.display_name or existing.name}'); not merged. "
                        'Rename the folder or set a unique non-default top-level "name" in the .bim file.'
                    ),
                )
            )
            continue
        model_node = graph.add_node(
            Node(
                id=Node.make_id(NodeType.SEMANTIC_MODEL, "", model_name),
                node_type=NodeType.SEMANTIC_MODEL,
                name=model_key,
                display_name=model_name,
                source_file=entry.path,
                metadata={
                    "source_identity": identity,
                    **({"bim_name": raw} if fallback else {}),
                    "repo_key": entry.repo_key,
                    "definition_hash": hashlib.sha256(
                        json.dumps(model, sort_keys=True).encode("utf-8")
                    ).hexdigest(),
                },
            )
        )

        by_scope[tuple(identity)] = model_node
        for table in _dict_entries(model.get("tables"), "model.tables", entry.path, warnings):
            table_name = table.get("name")
            if not table_name or not isinstance(table_name, str):
                continue
            # non-dict column entries are the same malformed-shape class as the
            # collections above; they carry no name to warn about, so skip quietly
            table_columns = [c for c in table.get("columns") or [] if isinstance(c, dict)]
            columns = [
                Column(
                    name=normalize_identifier(column.get("name") or ""),
                    data_type=str(column.get("dataType") or ""),
                    description=str(column.get("description") or ""),
                )
                for column in table_columns
                if column.get("name")
            ]
            table_desc = str(table.get("description") or "")
            table_id = _member_id(graph, model_node, NodeType.PBI_TABLE, table_name, warnings)
            if not table_id:
                continue
            table_node = graph.add_node(
                Node(
                    id=table_id,
                    node_type=NodeType.PBI_TABLE,
                    name=normalize_identifier(table_name),
                    schema_name=model_key,
                    display_name=table_name,
                    source_file=entry.path,
                    columns=columns,
                    metadata={
                        "description": table_desc,
                        "repo_key": entry.repo_key,
                        "definition_hash": hashlib.sha256(
                            json.dumps(table, sort_keys=True).encode("utf-8")
                        ).hexdigest(),
                    },
                )
            )
            # kept for the unused-fields report: hidden columns and the DAX of
            # calculated columns (the columns that DAX references count as used)
            hidden_columns = sorted(
                {
                    normalize_identifier(c["name"])
                    for c in table_columns
                    if c.get("name") and c.get("isHidden")
                }
            )
            if hidden_columns:
                table_node.metadata["hidden_columns"] = hidden_columns
            calculated_columns = {
                normalize_identifier(c["name"]): _expression_text(c.get("expression"))
                for c in table_columns
                if c.get("name") and str(c.get("type") or "").lower() == "calculated" and c.get("expression")
            }
            if calculated_columns:
                table_node.metadata["calculated_columns"] = dict(sorted(calculated_columns.items()))
            graph.add_edge(
                Edge(
                    source_id=table_node.id,
                    target_id=model_node.id,
                    edge_type=EdgeType.FEEDS,
                    evidence=entry.path,
                )
            )
            for partition in _dict_entries(
                table.get("partitions"), f"table '{table_name}' partitions", entry.path, warnings
            ):
                if partition.get("mode"):
                    table_node.metadata["storage_mode"] = str(partition["mode"]).lower()
                # a non-dict source is unusable: coerce to {} so the partition
                # falls through to _mark_partition_unresolved (which warns)
                source = partition.get("source") or {}
                if not isinstance(source, dict):
                    source = {}
                source_type = str(source.get("type") or "m").lower()  # TOM default is "m"
                expression = _expression_text(source.get("expression"))
                if source_type == "m" and expression:
                    _attach_partition_source(table_node, expression, entry.path, warnings)
                elif source_type == "calculated" and expression:
                    # a DAX calculated table: its references are resolved against
                    # the whole model by link_calculated_tables (issue #30)
                    table_node.metadata["partition_calculated"] = True
                    table_node.metadata["calculated_dax"] = "\n".join(
                        filter(None, [table_node.metadata.get("calculated_dax", ""), expression])
                    )
                elif source_type == "query" and (sql := _expression_text(source.get("query")) or expression):
                    # legacy provider partition: the query is native SQL — same
                    # lineage extraction as Value.NativeQuery (issue #30)
                    _attach_native_sql(table_node, [sql], entry.path, warnings)
                elif source_type == "calculationgroup":
                    # a calculation group's partition has no data source by design
                    table_node.metadata["partition_static"] = True
                else:
                    # any other partition flavor (entity, inferred, an empty
                    # expression…) is untraceable — never silently healthy
                    # (hard rule 4, issue #30)
                    _mark_partition_unresolved(
                        table_node, f"source type '{source_type}'", entry.path, warnings
                    )
            table_measures = _dict_entries(
                table.get("measures"), f"table '{table_name}' measures", entry.path, warnings
            )
            # a table hosting measures but with no visible data columns is a
            # "measure home table" (issue #27) — parity with the TMDL parser.
            has_measure = any(m.get("name") for m in table_measures)
            has_data_column = any(c.get("name") and not c.get("isHidden") for c in table_columns)
            if has_measure and not has_data_column:
                table_node.metadata["measure_table"] = True
            for measure in table_measures:
                measure_name = measure.get("name") or ""
                if not measure_name or not isinstance(measure_name, str):
                    continue
                measure_id = _member_id(graph, model_node, NodeType.MEASURE, measure_name, warnings)
                if not measure_id:
                    continue
                measure_node = graph.add_node(
                    Node(
                        id=measure_id,
                        node_type=NodeType.MEASURE,
                        name=normalize_identifier(measure_name),
                        schema_name=model_key,
                        display_name=measure_name,
                        source_file=entry.path,
                        metadata=(
                            {
                                "dax": _expression_text(measure.get("expression")),
                                "description": str(measure.get("description") or ""),
                                "home_table": table_node.id,
                            }
                            if measure.get("description")
                            else {
                                "dax": _expression_text(measure.get("expression")),
                                "home_table": table_node.id,
                            }
                        ),
                    )
                )
                if measure.get("isHidden") is True:
                    measure_node.metadata["hidden"] = True
                graph.add_edge(
                    Edge(
                        source_id=measure_node.id,
                        target_id=model_node.id,
                        edge_type=EdgeType.FEEDS,
                        evidence=entry.path,
                    )
                )

        relationships = [
            {
                "from": normalize_identifier(f"{r.get('fromTable', '')}.{r.get('fromColumn', '')}"),
                "to": normalize_identifier(f"{r.get('toTable', '')}.{r.get('toColumn', '')}"),
                # BIM omits isActive when true; crossFilteringBehavior is a string
                # ("oneDirection" / "bothDirections" / "automatic").
                "active": r.get("isActive", True) is not False,
                "bidirectional": str(r.get("crossFilteringBehavior", "")).lower() == "bothdirections",
                # omitted when TOM's default (from many, to one)
                "from_cardinality": str(r.get("fromCardinality") or "many"),
                "to_cardinality": str(r.get("toCardinality") or "one"),
            }
            for r in _dict_entries(model.get("relationships"), "model.relationships", entry.path, warnings)
            if r.get("fromTable") and r.get("toTable")
        ]
        if relationships:
            merge_relationships(model_node, relationships)
        link_measures(graph, model_name)
        link_calculated_tables(graph, model_name)
    return warnings
