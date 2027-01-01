"""The clickable Lineage page (Module 5).

Turns the finished graph into the data shape of the vendored lineage screen
(``templates/assets/lineage``: pbi-doc-generator's ``lineage_widget.js``, MIT,
unchanged) and writes one self-contained folder, ``index.html`` plus
``assets/``, that loads nothing from outside itself and so works over
``file://``. The portal shows that folder in an iframe; ``lineage-view`` writes
the same folder on its own.

Links are drawn in data-flow direction (``Edge.flow()``), never as authored.
Nothing here adds a link: an object the docs could not fully trace is flagged
and listed with the reason, because a graph that hid those would read as "safe
to change" (hard rule 4).

Given an :class:`Impact` (objects being edited or removed and what is
downstream of them), the same page marks the edited and the affected ones and
opens by saying how many are affected and how many of those are not fully
traced.

Pure: returns data and writes files, never prints.
"""

from __future__ import annotations

import html
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from coop_data_doc.graph.column_trace import SQL_OBJECTS, ColumnIndex
from coop_data_doc.graph.model import LineageGraph, Node, NodeType, normalize_identifier
from coop_data_doc.render.paths import slug

ASSET_DIR = Path(__file__).resolve().parent.parent / "templates" / "assets" / "lineage"
# Every file of the screen, in the order written. The licence travels with each
# copy of the vendored files (the MIT notice must stay with them).
ASSET_NAMES = (
    "LICENSE-pbi-doc-generator.txt",
    "lineage-view.css",
    "lineage-view.js",
    "lineage_widget.css",
    "lineage_widget.js",
)
# the id of the page's embedded data, which lineage_widget.js reads
DATA_ID = "coopLineageData"
# marks a page this module wrote, so a folder is never taken for one by its name
GENERATOR = "coop-data-doc lineage-view"

# The screen's columns, in the order data mostly moves through an estate. Each
# node type is one column; a type the graph does not hold gets no column.
_LAYERS: tuple[tuple[NodeType, str], ...] = (
    (NodeType.BRONZE_TABLE, "Bronze tables"),
    (NodeType.STORED_PROC, "Procedures"),
    (NodeType.SILVER_TABLE, "Silver tables"),
    (NodeType.GOLD_TABLE, "Gold tables"),
    (NodeType.VIEW, "Views"),
    (NodeType.PBI_TABLE, "Model tables"),
    (NodeType.MEASURE, "Measures"),
    (NodeType.SEMANTIC_MODEL, "Semantic models"),
    (NodeType.REPORT, "Reports"),
    (NodeType.REPORT_PAGE, "Report pages"),
    (NodeType.VISUAL, "Visuals"),
)
_LAYER_ORDER = {node_type.value: index for index, (node_type, _label) in enumerate(_LAYERS)}
_LAYER_LABEL = {node_type.value: label for node_type, label in _LAYERS}

# Markers a node carries when the docs know its lineage is incomplete (AGENTS.md,
# "Trust Markers"), with the words the page shows. `columns_unresolved` and
# `dax_refs_heuristic` are left out on purpose: the first is about a view's
# column list, not its links, and the second is on every measure.
_MARKERS: tuple[tuple[str, str], ...] = (
    ("unresolved", "its source is not mapped to a database object yet"),
    ("skipped", "mapping its source was skipped for now"),
    ("partition_source_unresolved", "its partition source was not recognised"),
    ("dynamic_sql_untraced", "it builds SQL in strings, so some of what it reads and writes is not traced"),
    ("pbix_model_opaque", "its .pbix model could not be read"),
    ("declared_model_unresolved", "the model it is bound to is not in the docs"),
    ("unresolved_bindings", "some of its visuals could not be tied to one model"),
    ("unmatched_dax_refs", "its DAX names something no documented object matches"),
    ("cache_review_required", "a saved mapping answer for it is waiting for review"),
    ("cache_source_unverified", "a saved mapping answer for it could not be checked against its source"),
)
_REGEX_FALLBACK = "its lineage comes from pattern matching, not a full parse"
_FUZZY_MATCH = "its source was matched by a close name, not an exact one"
# Diagnostics of these severities mean lineage is missing or degraded. `info`
# is expected or cosmetic (an unlayered object, a SELECT * view's column list).
_FLAGGING_SEVERITIES = ("error", "warning")
_NOT_TRACED = "NOT FULLY TRACED"
# the marks an edit puts on a card: a sign before the name, a word after its kind
_EDITED = ("\u270e ", "EDITED")
_AFFECTED = ("\u26a0 ", "AFFECTED")
# how many removed objects the page names where it opens; the list under the
# graph names every one
_GONE_NAMED = 10


@dataclass(frozen=True)
class Impact:
    """What an edit touches, as far as the graph knows. All ids are sorted."""

    # the objects being edited that the graph holds
    changed: tuple[str, ...] = ()
    # everything downstream of them, and what a baseline graph has downstream
    # of an object in `gone`; an edited object is never counted here
    affected: tuple[str, ...] = ()
    # ids a baseline graph named (an edited object or one downstream of it) that
    # the graph no longer holds: named on the page, never drawn. With no edited
    # object left, `affected` is what these fed
    gone: tuple[str, ...] = ()


def impact_from_map(graph: LineageGraph, impacts: Mapping[str, Iterable[str]]) -> Impact:
    """The :class:`Impact` for ``{edited id: ids downstream of it}``, the shape
    ``graph.diff.impact_map`` returns and ``impact`` prints.

    The downstream ids come from the graph's own walk in data-flow direction
    (``LineageGraph.downstream``), over the current graph or a baseline; this
    only sorts them into what ``graph`` holds and what it no longer does.
    """
    seeds = set(impacts)
    downstream = {node_id for ids in impacts.values() for node_id in ids} - seeds
    return Impact(
        changed=tuple(sorted(seeds & graph.nodes.keys())),
        affected=tuple(sorted(downstream & graph.nodes.keys())),
        gone=tuple(sorted((seeds | downstream) - graph.nodes.keys())),
    )


def untraced_reasons(
    graph: LineageGraph, issues: list[dict] | None = None
) -> tuple[dict[str, list[str]], list[dict]]:
    """Why each object is not fully traced, by node id, and the diagnostics
    that name no single object.

    An object is flagged by a marker in its own metadata, by a link whose other
    end is not an object in the docs, or by an error or warning diagnostic on
    its source file (``issues`` in the shape of ``diagnostics.json``; a
    diagnostic's ``file`` is a source file or, for an unresolved reference, a
    node id, with ``#<source>`` after it for one source of a model table loaded
    from several). A diagnostic on a file that defines several objects flags
    each of them: which one it means is not recorded, and guessing would hide
    the rest.
    """
    reasons: dict[str, list[str]] = {}

    def add(node_id: str, text: str) -> None:
        known = reasons.setdefault(node_id, [])
        if text not in known:
            known.append(text)

    by_file: dict[str, list[str]] = {}
    for node_id in sorted(graph.nodes):
        node = graph.nodes[node_id]
        if node.source_file:
            by_file.setdefault(node.source_file, []).append(node_id)
        meta = node.metadata
        for key, text in _MARKERS:
            if meta.get(key):
                add(node_id, text)
        if meta.get("parse_quality") == "regex_fallback":
            add(node_id, _REGEX_FALLBACK)
        resolutions = meta.get("source_resolutions")
        if isinstance(resolutions, dict) and any(
            isinstance(r, dict) and r.get("method") == "fuzzy" for r in resolutions.values()
        ):
            add(node_id, _FUZZY_MATCH)

    for edge in sorted(graph.edges, key=lambda e: e.key()):
        for here, there in ((edge.source_id, edge.target_id), (edge.target_id, edge.source_id)):
            if here in graph.nodes and there not in graph.nodes:
                add(here, f"it has a link to {there}, which is not an object in the docs")

    unattached: list[dict] = []
    rows = {
        tuple(str(issue.get(key, "")) for key in ("severity", "category", "file", "message"))
        for issue in issues or []
        if isinstance(issue, dict) and issue.get("severity") in _FLAGGING_SEVERITIES
    }
    # errors first, then by category, file and message: the order diagnostics.json uses
    for severity, category, file, message in sorted(
        rows, key=lambda row: (_FLAGGING_SEVERITIES.index(row[0]), *row[1:])
    ):
        targets = [file] if file in graph.nodes else by_file.get(file, [])
        if not targets:
            # the linker's key for one source of several: "<node id>#<schema.object>"
            # (linker/resolver.py). The id is what stands before a "#"; a name may
            # hold one itself, so every cut is tried, not only the first
            cuts = (file[:at] for at, char in enumerate(file) if char == "#")
            targets = [node_id for node_id in cuts if node_id in graph.nodes]
        if not targets:
            unattached.append({"severity": severity, "category": category, "file": file, "message": message})
        for node_id in targets:
            add(node_id, f"{category}: {message}")
    return reasons, unattached


def _kind_words(value: str) -> str:
    return value.replace("_", " ")


def _kind(node: Node) -> str:
    """What the object is, in words: the parser's finer kind when it has one."""
    return _kind_words(str(node.metadata.get("object_kind") or node.node_type.value))


def _default_focus(graph: LineageGraph, order: list[str], degree: dict[str, int]) -> str | None:
    """The object the screen opens on: the best-connected gold table, else the
    best-connected object (ties go to the first in the screen's own order)."""
    gold = [nid for nid in order if graph.nodes[nid].node_type is NodeType.GOLD_TABLE]
    pool = gold or order
    return max(pool, key=lambda nid: degree.get(nid, 0)) if pool else None


def _impact_focus(
    order: list[str], links: list[tuple[str, str]], changed: set[str], affected: set[str]
) -> str | None:
    """The object an impact view opens on: the first edited one, with its
    downstream drawn. With none (what was edited is no longer in the docs), the
    first affected object that no other affected object feeds, which is what
    the removed object fed; ``None`` when nothing is marked."""
    fed = {down for up, down in links if up in affected and up != down}
    for pool in (changed, affected - fed, affected):
        focus = next((nid for nid in order if nid in pool), None)
        if focus is not None:
            return focus
    return None


def _column_data(graph: LineageGraph, index: ColumnIndex, node: Node, warned: bool) -> dict:
    """Store direct links only. Declared does not mean a verified estate origin."""
    steps = index.steps(node)
    columns = {normalize_identifier(c.name): c.name for c in node.columns}
    partial = warned or bool(node.metadata.get("columns_unresolved"))
    return {
        "name": node.qualified_display,
        "partial": partial,
        "columns": {key: columns.get(key, key) for key in sorted(columns.keys() | steps.keys())},
        "base": bool(
            node.source_file
            and node.node_type != NodeType.VIEW
            and not partial
            and not graph.upstream(node.id, depth=1)
            and not steps
        ),
        "steps": {key: [vars(source) for source in sources] for key, sources in steps.items()},
    }


def view_data(
    graph: LineageGraph,
    *,
    issues: list[dict] | None = None,
    doc_base: str | None = None,
    impact: Impact | None = None,
) -> dict:
    """The screen's data for ``graph``: its columns, objects and links, plus
    what is not fully traced.

    ``issues`` are the run's diagnostics (``diagnostics.json``'s ``issues``);
    ``None`` means they were not read, and the page says so. ``doc_base`` is
    the relative path from the page to the portal's root when the object pages
    sit beside it (each object then links to its own page); ``None`` leaves the
    links out. ``impact`` marks the edited and the affected objects and adds an
    ``impact`` entry that also says which of them are not fully traced.
    """
    reasons, unattached = untraced_reasons(graph, issues)
    changed = set(impact.changed) if impact else set()
    affected = set(impact.affected) if impact else set()
    # a node type this table does not know yet still gets a column, after the rest
    types = sorted(
        {node.node_type.value for node in graph.nodes.values()},
        key=lambda value: (_LAYER_ORDER.get(value, len(_LAYERS)), value),
    )
    column = {value: index for index, value in enumerate(types)}
    order = sorted(
        graph.nodes,
        key=lambda nid: (
            column[graph.nodes[nid].node_type.value],
            graph.nodes[nid].qualified_display.lower(),
            nid,
        ),
    )
    # only links between two objects the docs hold: the screen has no card for
    # any other end (that end is named in the object's "not fully traced" reasons)
    links = sorted(
        {
            (up, down)
            for up, down in (edge.flow() for edge in graph.edges)
            if up in graph.nodes and down in graph.nodes
        }
    )
    degree: dict[str, int] = {}
    for up, down in links:
        degree[up] = degree.get(up, 0) + 1
        degree[down] = degree.get(down, 0) + 1

    column_index = ColumnIndex(graph)
    nodes = []
    for node_id in order:
        node = graph.nodes[node_id]
        why = reasons.get(node_id, [])
        kind = _kind(node)
        sign, word = _EDITED if node_id in changed else _AFFECTED if node_id in affected else ("", "")
        sub = " | ".join(part for part in (kind, word, _NOT_TRACED if why else "") if part)
        detail = (
            f"Source file: {node.source_file}."
            if node.source_file
            else "Named by other objects; not defined in the documented files."
        )
        if why:
            detail += " Not fully traced: " + "; ".join(why) + "."
        nodes.append(
            {
                "id": node_id,
                "label": sign + node.qualified_display,
                "layer": node.node_type.value,
                "layerLabel": _LAYER_LABEL.get(node.node_type.value, _kind_words(node.node_type.value)),
                "kind": kind,
                "sub": sub,
                "detail": detail,
                "href": (
                    f"{doc_base}{node.node_type.value}/{slug(node_id)}.html" if doc_base is not None else ""
                ),
                "hrefLabel": "Open its page",
            }
        )
    data = {
        "layers": [{"id": value, "label": _LAYER_LABEL.get(value, _kind_words(value))} for value in types],
        "nodes": nodes,
        "sqlColumns": {
            nid: _column_data(graph, column_index, graph.nodes[nid], nid in reasons)
            for nid in order
            if graph.nodes[nid].node_type in SQL_OBJECTS
        },
        "edges": [{"from": up, "to": down} for up, down in links],
        "defaultFocus": _impact_focus(order, links, changed, affected)
        or _default_focus(graph, order, degree),
        # "model", not "portfolio": the screen then shows every object it is given
        "scope": "model",
        "untraced": [{"id": nid, "why": reasons[nid]} for nid in order if nid in reasons],
        "unattached": unattached,
        "diagnostics": "read" if issues is not None else "not read",
    }
    if impact is not None:
        data["impact"] = {
            "changed": list(impact.changed),
            "affected": list(impact.affected),
            "gone": list(impact.gone),
            "untraced_changed": [nid for nid in impact.changed if nid in reasons],
            "untraced_affected": [nid for nid in impact.affected if nid in reasons],
            # not downstream as far as the graph knows, which is the point: an
            # untraced object could depend on what is edited with no link to show it
            "untraced_other": sorted(set(reasons) - changed - affected),
        }
    return data


def _esc(text: object) -> str:
    return html.escape(str(text), quote=True)


def _plural(count: int, one: str, many: str) -> str:
    return f"<b>{count}</b> {one if count == 1 else many}"


def _impact_lines(impact: dict) -> list[str]:
    """What an edit affects, and how far that answer can be trusted."""
    changed, affected, gone = len(impact["changed"]), len(impact["affected"]), len(impact["gone"])
    edited_mark, affected_mark = _EDITED[0].strip(), _AFFECTED[0].strip()
    lines = []
    # Consumers of an object the docs no longer hold are affected with no card
    # left to mark as edited: the count must never wait for an edited object.
    opening = f"{_plural(affected, 'object is', 'objects are')} affected (marked {affected_mark})"
    if affected and changed and gone:
        lines.append(
            f"{opening}: {'it takes' if affected == 1 else 'they take'} data from "
            f"{_plural(changed, 'edited object', 'edited objects')} (marked {edited_mark}, not counted) "
            "or, in the baseline, from what is no longer in the docs."
        )
    elif affected and not changed:
        if gone:
            opening += (
                f": the baseline shows {'it' if affected == 1 else 'them'} taking data, directly or "
                "through other objects, from what is no longer in the docs"
            )
        lines.append(f"{opening}. No object that is still in the docs is marked as edited.")
    elif changed:
        lines.append(
            f"Editing {_plural(changed, 'object', 'objects')} affects "
            f"{_plural(affected, 'object', 'objects')} downstream. Edited objects are marked "
            f"{edited_mark} and are not counted; affected ones are marked {affected_mark}."
        )
    else:
        lines.append("No object in the docs is marked as edited, so none is marked as affected.")
    if gone:
        named = ", ".join(f"<code>{_esc(nid)}</code>" for nid in impact["gone"][:_GONE_NAMED])
        more = (
            f" and <b>{gone - _GONE_NAMED}</b> more (all are listed under the graph)."
            if gone > _GONE_NAMED
            else " (listed under the graph)."
        )
        lines.append(
            f"{_plural(gone, 'object', 'objects')} the baseline named "
            f"{'is' if gone == 1 else 'are'} no longer in the docs: {named}{more}"
        )
    # what an untraced object could depend on with no link to show it
    cause = (
        "what is edited or no longer in the docs"
        if changed and gone
        else "what is no longer in the docs"
        if gone
        else "what is edited"
    )
    if impact["untraced_affected"]:
        count = len(impact["untraced_affected"])
        lines.append(
            f"<b>{count}</b> of the affected objects {'is' if count == 1 else 'are'} not fully traced "
            '(marked <span class="lv-q">?</span>): what depends on '
            f"{'it' if count == 1 else 'them'} may be more than the graph shows."
        )
    elif affected:
        lines.append("None of the affected objects is marked not fully traced.")
    if impact["untraced_changed"]:
        count = len(impact["untraced_changed"])
        lines.append(
            f"{_plural(count, 'edited object is', 'edited objects are')} not fully traced: "
            "more may depend on what is edited than is marked."
        )
    if impact["untraced_other"]:
        count = len(impact["untraced_other"])
        lines.append(
            f"{_plural(count, 'other object is', 'other objects are')} not fully traced and could "
            f"depend on {cause} without a link in the graph (listed under the graph)."
        )
    return lines


def _banner(data: dict) -> str:
    """The sentences the page opens with: what it shows and what it cannot."""
    untraced, unattached = len(data["untraced"]), len(data["unattached"])
    if "impact" in data:
        lines = _impact_lines(data["impact"])
    else:
        lines = [
            (
                f"{_plural(len(data['nodes']), 'object', 'objects')}, "
                f"{_plural(len(data['edges']), 'link', 'links')}. "
                "Click an object to see what feeds it and what depends on it."
            )
        ]
        if untraced:
            lines.append(
                f"{_plural(untraced, 'object is', 'objects are')} not fully traced (marked "
                '<span class="lv-q">?</span>, listed under the graph): links to or from them may be missing.'
            )
    if comparison := data.get("comparison"):
        side = comparison["side"]
        other = "target" if side == "source" else "source"
        actions = comparison["actions"]
        counts = ", ".join(
            f"{list(actions.values()).count(action)} {action}" for action in ("add", "alter", "drop")
        )
        lines.insert(
            0,
            f"<b>Comparison: {_esc(side)}</b> · {_esc(counts)}. "
            f"Coverage: {_esc(comparison['coverage'])}. "
            f"Unresolved changes across both sides: {_esc(comparison['unresolved'])}. "
            f'Observed links only; inputs attested by caller. <a href="../{other}/index.html">View {other}</a>',
        )
    if unattached:
        lines.append(
            f"{_plural(unattached, 'diagnostic names', 'diagnostics name')} no single object "
            "(listed under the graph)."
        )
    if data["diagnostics"] != "read":
        lines.append(
            "The run's diagnostics were not read for this page: only the markers stored in the graph are shown."
        )
    lines.append(
        "The graph holds the links found in the documented files. "
        + (
            "It does not prove that nothing else is affected."
            if "impact" in data
            else "An empty list does not prove that nothing depends on an object."
        )
    )
    return "".join(f"<p>{line}</p>" for line in lines)


def _chip(node: dict, untraced: bool) -> str:
    """A button that puts the screen's focus on one object (lineage-view.js)."""
    classes = "dep-chip lv-untraced" if untraced else "dep-chip"
    return (
        f'<button type="button" class="{classes}" data-lv-focus="{_esc(node["id"])}">'
        f"{_esc(node['label'])}</button>"
    )


def _object_list(element_id: str, title: str, note: str, ids: list[str], by_id: dict, untraced: set) -> str:
    """One whole list of objects under the graph, each a chip with its kind."""
    items = "".join(
        f'<li>{_chip(by_id[nid], nid in untraced)} <span class="lv-kind">{_esc(by_id[nid]["kind"])}</span>'
        + (' <span class="lv-tag">not fully traced</span>' if nid in untraced else "")
        + "</li>"
        for nid in ids
    )
    return (
        f'<details class="lv-list" id="{element_id}" open><summary>{title} ({len(ids)})</summary>'
        f"<p>{note}</p><ul>{items}</ul></details>"
    )


def _lists(data: dict) -> str:
    """The lists under the graph. They are whole: the screen itself shows at
    most 120 cards in a column and 300 names in its side list."""
    by_id = {node["id"]: node for node in data["nodes"]}
    untraced = {entry["id"] for entry in data["untraced"]}
    impact = data.get("impact") or {"changed": [], "affected": [], "gone": []}
    tag = dict.fromkeys(impact["changed"], "edited") | dict.fromkeys(impact["affected"], "affected")
    parts: list[str] = []
    if impact["changed"]:
        parts.append(
            _object_list(
                "lv-edited",
                "Edited",
                "The objects this view was asked about.",
                impact["changed"],
                by_id,
                untraced,
            )
        )
    if impact["affected"]:
        # the same two causes the page opens with: an edit, a removed object
        causes = []
        if impact["changed"] or not impact["gone"]:
            causes.append(
                "Everything the graph says takes its data, directly or through other objects, from an "
                "edited object."
            )
        if impact["gone"]:
            causes.append(
                f"{'And everything' if causes else 'Everything'} the baseline graph says took its data, "
                "directly or through other objects, from an object that is no longer in the docs."
            )
        parts.append(
            _object_list(
                "lv-affected",
                "Affected downstream",
                " ".join(causes) + " Type AFFECTED in the search box to list them beside the graph.",
                impact["affected"],
                by_id,
                untraced,
            )
        )
    if impact["gone"]:
        gone = "".join(f"<li><code>{_esc(nid)}</code></li>" for nid in impact["gone"])
        parts.append(
            f'<details class="lv-list" id="lv-gone" open><summary>No longer in the docs ({len(impact["gone"])})'
            "</summary><p>The baseline graph holds these and the current one does not: removed or renamed "
            "since. They have no card in the graph above, and no link is drawn for them.</p>"
            f"<ul>{gone}</ul></details>"
        )
    if data["untraced"]:
        items = []
        for entry in data["untraced"]:
            node = by_id[entry["id"]]
            why = "".join(f"<li>{_esc(reason)}</li>" for reason in entry["why"])
            mark = f' <span class="lv-tag">{tag[entry["id"]]}</span>' if entry["id"] in tag else ""
            items.append(
                f'<li>{_chip(node, True)} <span class="lv-kind">{_esc(node["kind"])}</span>{mark}'
                f'<ul class="lv-why">{why}</ul></li>'
            )
        parts.append(
            '<details class="lv-list" id="lv-untraced" open>'
            f"<summary>Not fully traced ({len(items)})</summary>"
            "<p>The docs know these objects' lineage is incomplete. Something may read or feed them "
            "without a link in the graph.</p>"
            f"<ul>{''.join(items)}</ul></details>"
        )
    if data["unattached"]:
        items = [
            f'<li><span class="lv-kind">{_esc(row["severity"])}</span> <code>{_esc(row["category"])}</code> '
            f"{_esc(row['file'])}: {_esc(row['message'])}</li>"
            for row in data["unattached"]
        ]
        parts.append(
            '<details class="lv-list" id="lv-unattached" open>'
            f"<summary>Diagnostics that name no single object ({len(items)})</summary>"
            "<p>These came from files the graph ties to no one object, so no card is flagged for them.</p>"
            f"<ul>{''.join(items)}</ul></details>"
        )
    return "\n".join(parts)


def _embed(data: dict) -> str:
    """``data`` as JSON that is safe inside a ``<script>`` element: no ``<``,
    ``>`` or ``&`` survives, so a name cannot close the element or open markup."""
    text = json.dumps(data, ensure_ascii=False, sort_keys=True)
    return text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")


_PAGE = """\
<!doctype html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="generator" content="{generator}">
<base target="_top">
<title>Lineage: {title}</title>
<link rel="stylesheet" href="assets/lineage_widget.css">
<link rel="stylesheet" href="assets/lineage-view.css">
</head>
<body>
<header class="lv-head">
<h1>Lineage: {title}</h1>
<button type="button" class="lin-btn" id="lvTheme">Light / dark</button>
</header>
<div class="{banner_class}">{banner}</div>
<details class="lv-banner lv-columns" id="lvColumns" hidden>
<summary>Trace a SQL column upstream</summary>
<label>Object <select id="lvObject"></select></label>
<label>Column <select id="lvColumn"></select></label>
<p>Only documented SQL mappings are shown. Missing links do not prove there are no sources.</p>
<ol id="lvTrace" aria-live="polite"></ol>
</details>
<div class="lin-not-found-note" id="lineageNotFoundNote"></div>
<div class="lineage-app" data-lineage-id="{data_id}"></div>
{lists}
<script type="application/json" id="{data_id}">{data}</script>
<script src="assets/lineage_widget.js"></script>
<script src="assets/lineage-view.js"></script>
</body>
</html>
"""


def render_page(data: dict, project_name: str) -> str:
    """The page for one :func:`view_data` result."""
    return _PAGE.format(
        generator=GENERATOR,
        title=_esc(project_name),
        banner_class="lv-banner lv-impact" if "impact" in data else "lv-banner",
        banner=_banner(data),
        data_id=DATA_ID,
        lists=_lists(data),
        data=_embed(data),
    )


def is_lineage_view_page(path: Path) -> bool:
    """Whether ``path`` is a page this module wrote (so it may be replaced)."""
    try:
        head = Path(path).read_text(encoding="utf-8", errors="replace")[:1024]
    except OSError:
        return False
    return f'<meta name="generator" content="{GENERATOR}">' in head


def write_lineage_view(
    out_dir: Path,
    graph: LineageGraph,
    project_name: str,
    *,
    issues: list[dict] | None = None,
    doc_base: str | None = None,
    comparison: dict | None = None,
    impact: Impact | None = None,
) -> dict:
    """Write the page and the screen's files into ``out_dir``; returns the
    page's data. Safe to run again over its own output; removes nothing.

    The files are copied with LF line endings whatever the checkout has, so a
    folder written on Windows is the same bytes as one written on Linux.
    """
    out_dir = Path(out_dir)
    assets = out_dir / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    for name in ASSET_NAMES:
        (assets / name).write_bytes((ASSET_DIR / name).read_bytes().replace(b"\r\n", b"\n"))
    data = view_data(graph, issues=issues, doc_base=doc_base, impact=impact)
    if comparison is not None:
        data["comparison"] = comparison
    (out_dir / "index.html").write_text(render_page(data, project_name), encoding="utf-8", newline="\n")
    return data


def render_lineage_md() -> str:
    """The portal's Lineage page: the screen in an iframe (its own document, so
    its stylesheet and the portal theme's never meet), with a link that opens it
    on its own. The same words whatever the graph: the data is in the screen."""
    return (
        "# Lineage\n"
        "\n"
        "Click an object to see what feeds it and what depends on it. Objects the docs could not\n"
        "fully trace are marked with a question mark and listed under the graph.\n"
        "\n"
        "This is the interactive graph of the HTML portal. The same lineage as data is in\n"
        "`manifest.json`.\n"
        "\n"
        '<p><a href="lineage-view/index.html">Open the lineage view on its own page</a></p>\n'
        "\n"
        '<iframe id="coop-lineage-frame" class="coop-lineage-frame" src="lineage-view/index.html" '
        'title="Lineage graph"></iframe>\n'
        "\n"
        '<script src="assets/javascripts/lineage-frame.js"></script>\n'
    )
