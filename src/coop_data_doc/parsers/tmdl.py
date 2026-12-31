"""TMDL semantic-model parsing (Module 3).

TMDL is an indentation-scoped, line-oriented format. This is deliberately a
tolerant line parser, not a grammar: it tracks table / column / measure /
partition headers and their property lines, and skips anything it doesn't
recognize. Malformed input warns; it never raises.
"""

from __future__ import annotations

import hashlib
import json
import re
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
from coop_data_doc.parsers.mcode import extract_source, extract_sources
from coop_data_doc.parsers.sql_common import collect_source_tables, decode_text, parse_batch

# TMDL is read case-insensitively (Microsoft writes the canonical camelCase, a hand-written
# file may not): every keyword pattern below takes this flag. Only the matching ignores
# case; names and expression bodies are captured as written.
_ANY_CASE = re.IGNORECASE
_TABLE_RE = re.compile(r"^table\s+(.+?)\s*$", _ANY_CASE)
# A quoted TMDL name escapes its own quote by doubling it (`'Bob''s total'`), so a
# quoted name is any run of non-quote chars or doubled quotes between the outer quotes.
_QUOTED_NAME = r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\""
# An unquoted name has no quote, whitespace or `=`: an unterminated quoted name
# (`'Unterminated`) is not a name, and `Calc=1` is the name `Calc` then its `=`.
_BARE_NAME = r"[^'\"\s=]+"
# A measure header. Group 2 (the `= <DAX>` tail) is None for a measure with no
# expression (`measure 'Blank'`), which is valid TMDL: its DAX is empty.
_MEASURE_RE = re.compile(rf"^measure\s+({_QUOTED_NAME}|{_BARE_NAME})\s*(?:=\s*(.*))?$", _ANY_CASE)
# A line that is only backticks: TMDL's multi-line expression delimiter
# (``measure 'X' = ```` … ```` ``). The fence chars are NOT part of the DAX.
_FENCE_RE = re.compile(r"^`{3,}$")
# A column header. Group 2 (the `= <DAX>` tail) is present only for a CALCULATED column
# (`column Name = <expression>`, analogous to a measure); plain columns leave it None.
_COLUMN_RE = re.compile(rf"^column\s+({_QUOTED_NAME}|{_BARE_NAME})\s*(?:=\s*(.*))?$", _ANY_CASE)
# A line that opens a measure/column object (`measure …` / `column …`, not the
# hierarchy level's `column: X` property): one the header patterns above cannot
# read must warn, never drop the object silently.
_OBJECT_HEADER_RE = re.compile(r"^(measure|column)\s", _ANY_CASE)
_DATATYPE_RE = re.compile(r"^dataType\s*:\s*(\S+)", _ANY_CASE)
# `isHidden: true` or the bare boolean shorthand `isHidden` (= true).
_IS_HIDDEN_RE = re.compile(r"^isHidden(?:\s*:\s*(\S+)|\s*$)", _ANY_CASE)
_PARTITION_RE = re.compile(r"^partition\s+(.+?)\s*=\s*(\w+)\s*$", _ANY_CASE)
_SOURCE_RE = re.compile(r"^source\s*=\s*(.*)$", _ANY_CASE)
_MODE_RE = re.compile(r"^mode\s*:\s*(\w+)", _ANY_CASE)
_ENTITY_NAME_RE = re.compile(r"^entityName\s*:\s*(.+?)\s*$", _ANY_CASE)
_EXPRESSION_SOURCE_RE = re.compile(r"^expressionSource\s*:\s*(.+?)\s*$", _ANY_CASE)
# a shared-expression block in expressions.tmdl: `expression 'Name' = …`
_EXPRESSION_RE = re.compile(rf"^expression\s+({_QUOTED_NAME}|{_BARE_NAME})\s*=\s*(.*)$", _ANY_CASE)
_RELATIONSHIP_RE = re.compile(r"^relationship\s+(\S+)", _ANY_CASE)
_FROM_COLUMN_RE = re.compile(r"^fromColumn\s*:\s*(.+?)\s*$", _ANY_CASE)
_TO_COLUMN_RE = re.compile(r"^toColumn\s*:\s*(.+?)\s*$", _ANY_CASE)
_IS_ACTIVE_RE = re.compile(r"^isActive\s*:\s*(\S+)", _ANY_CASE)
_CROSS_FILTER_RE = re.compile(r"^crossFilteringBehavior\s*:\s*(\S+)", _ANY_CASE)
_FROM_CARDINALITY_RE = re.compile(r"^fromCardinality\s*:\s*(\w+)", _ANY_CASE)
_TO_CARDINALITY_RE = re.compile(r"^toCardinality\s*:\s*(\w+)", _ANY_CASE)
_PROPERTY_RE = re.compile(r"^[A-Za-z][\w]*\s*:")
# Child-object lines of a measure/column that are not `name: value` properties, in
# their full TMDL form: `annotation X = …`, `extendedProperty X = …`,
# `changedProperty = …`, and the expression-valued `formatStringDefinition = …` /
# `detailRowsDefinition = …`. No DAX line has that shape (a bare word, a name, then
# `=`), so each one always ends an expression body. The full form is required so a
# DAX line that merely starts with the word (`annotation[V]`, a table reference)
# stays DAX.
_CHILD_OBJECT_RE = re.compile(
    rf"^(?:(?:annotation|extendedProperty)\s+(?:{_QUOTED_NAME}|[\w-]+)\s*="
    r"|(?:changedProperty|formatStringDefinition|detailRowsDefinition)\s*=)",
    _ANY_CASE,
)
# An `annotation X = …` line under a shared expression. An M step may itself be named
# `Annotation` (`Annotation = …`), so the word must be followed by a name.
_ANNOTATION_RE = re.compile(r"^annotation\s+[^\s=]", _ANY_CASE)
# A line that is a lone word at property depth: a boolean property in its bare
# shorthand form (`isHidden`, `isKey`, `isNullable`, `isAvailableInMdx`, … and
# `keepUniqueRows`), meaning `<name>: true`, or a nameless/named child object header
# (`kpi`, `variation X`). A DAX variable could be named the same, so these end the
# body only at property depth with every bracket closed (see _consume_expression).
# In another case than `isXxx` only TMDL's own names count: `is` and any letters would
# also be a DAX variable such as `island`.
_BARE_BOOLEAN_RE = re.compile(
    r"^(?:is[A-Z]\w*|(?i:is(?:Hidden|Key|Nullable|Unique|AvailableInMdx|NameInferred|DataTypeInferred"
    r"|DefaultLabel|DefaultImage|SimpleMeasure|Default|Active|Private)|keepUniqueRows|kpi"
    rf"|variation\s+(?:{_QUOTED_NAME}|[\w-]+)))$"
)


def _unquote(name: str) -> str:
    """Strip a TMDL name's outer quotes and collapse its escaped (doubled) quotes:
    ``'Bob''s total'`` -> ``Bob's total``."""
    name = name.strip()
    if len(name) >= 2 and name[0] == name[-1] and name[0] in "'\"":
        quote = name[0]
        return name[1:-1].replace(quote * 2, quote)
    return name


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _dedent(raw_lines: list[str]) -> str:
    """A TMDL multi-line expression body, with the boilerplate indentation
    removed: drop blank edge lines, then strip the common leading whitespace
    so the inner DAX structure (VAR/RETURN nesting) is preserved for display.
    """
    body = list(raw_lines)
    while body and not body[0].strip():
        body.pop(0)
    while body and not body[-1].strip():
        body.pop()
    if not body:
        return ""
    common = min((len(ln) - len(ln.lstrip())) for ln in body if ln.strip())
    return "\n".join(ln[common:] for ln in body)


def _scan_brackets(line: str, depth: int, mode: str) -> tuple[int, str]:
    """Bracket depth of a DAX expression after one more ``line`` of it: ``(`` ``[`` ``{``
    opened and not yet closed, counted outside string literals, comments and names.
    ``mode`` carries what is still open across lines: ``'"'`` inside a string literal,
    ``"/*"`` inside a block comment, ``""`` otherwise. A whole ``'quoted table'`` or
    ``[bracketed name]`` on the line is skipped as one name (a bracket inside it is a
    character of the name); one with no close on its line is ordinary characters, as in
    ``dax._clean``. Returns ``(depth, mode)``."""
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if mode == '"':
            if ch == '"':
                if line.startswith('""', i):
                    i += 2  # a doubled quote is an escaped one, still inside the string
                    continue
                mode = ""
            i += 1
        elif mode == "/*":
            end = line.find("*/", i)
            if end == -1:
                break
            mode = ""
            i = end + 2
        elif ch == '"':
            mode = '"'
            i += 1
        elif ch in "'[":
            close = "'" if ch == "'" else "]"
            j = i + 1
            while j < n:
                if line[j] == close:
                    if line.startswith(close * 2, j):
                        j += 2
                        continue
                    break
                j += 1
            if j < n:
                i = j + 1
                continue
            if ch == "[":
                depth += 1
            i += 1
        elif line.startswith("//", i) or line.startswith("--", i):
            break
        elif line.startswith("/*", i):
            mode = "/*"
            i += 2
        else:
            if ch in "({":
                depth += 1
            elif ch in ")]}":
                depth = max(depth - 1, 0)
            i += 1
    return depth, mode


def _consume_expression(lines: list[str], i: int, indent: int, first: str) -> tuple[str, int]:
    """Consume a TMDL multi-line ``= <expression>`` body (measure OR calculated column),
    starting at ``i`` (the header line already passed). ``first`` is the text after ``=``.
    A triple-backtick fence delimits the body. Otherwise the body is the lines under the
    header, by depth: a line deeper than the object's property lines is always part of
    the expression; a line at property depth is part of it while a bracket the
    expression opened is still unclosed, and once every bracket is closed a property
    line there (e.g. a column's ``dataType:``, a bare ``isHidden``, ``annotation X = …``,
    a ``kpi`` child object) ends the body, so it still attaches to the object. A line no
    deeper than the header always ends it. Returns ``(dax, next_index)``."""
    if _FENCE_RE.match(first.strip()):
        body: list[str] = []
        while i < len(lines):
            if _FENCE_RE.match(lines[i].strip()):
                i += 1
                break
            if lines[i].strip() and _indent(lines[i]) <= indent:
                break  # safety net for a missing close fence
            body.append(lines[i])
            i += 1
        return _dedent(body), i
    dax_parts = [first] if first else []
    # Property depth is one level under the header: one more tab, or, in a file indented
    # with spaces, as many spaces again as the header (a table child) has.
    header_indent = lines[i - 1][:indent] if i else ""
    property_depth = indent * 2 if header_indent and "\t" not in header_indent else indent + 1
    # A tab-indented header can have its next level written with spaces.
    # For an inline expression followed immediately by bare isHidden, use
    # that first property indentation; do not promote deeper DAX variables.
    if first and "\t" in header_indent and i < len(lines) and lines[i].strip().lower() == "ishidden":
        prefix = lines[i][: _indent(lines[i])]
        if prefix.startswith(header_indent) and not prefix[indent:].strip(" "):
            property_depth = len(prefix)
    depth, mode = _scan_brackets(first, 0, "")
    while i < len(lines):
        nxt = lines[i]
        inner = nxt.strip()
        if inner:
            line_indent = _indent(nxt)
            if line_indent <= indent:
                break  # a sibling object or shallower: also bounds an unclosed bracket
            # A bare word deeper than a property can be is DAX (a VAR named `isActive`
            # returned on its own line); so is anything inside a still-open bracket,
            # string or comment. A `name: value` property or a child object cannot be
            # DAX, so it ends the body at any indent (a file may indent its properties
            # with spaces under a tab header).
            if (
                depth == 0
                and not mode
                and (
                    _PROPERTY_RE.match(inner)
                    or _CHILD_OBJECT_RE.match(inner)
                    or (line_indent <= property_depth and _BARE_BOOLEAN_RE.match(inner))
                )
            ):
                break
            depth, mode = _scan_brackets(inner, depth, mode)
            dax_parts.append(inner)
        i += 1
    return "\n".join(dax_parts).strip(), i


def model_root(path: str) -> tuple[str, str]:
    """(root_prefix, model_name) for a TMDL file path.

    'Sales.SemanticModel/definition/tables/x.tmdl' -> root is the
    .SemanticModel folder, model name 'Sales'.
    """
    parts = PurePosixPath(path).parts
    for index, part in enumerate(parts):
        if part.lower().endswith(".semanticmodel"):
            return "/".join(parts[: index + 1]), part[: -len(".SemanticModel")]
    if "definition" in parts:
        index = parts.index("definition")
        if index > 0:
            return "/".join(parts[:index]), parts[index - 1]
    return parts[0] if len(parts) > 1 else "", parts[0].rsplit(".", 1)[0]


def _record_partition_source(table_node: Node, source: dict) -> None:
    sources = table_node.metadata.setdefault("partition_sources", [])
    if source not in sources:
        sources.append(source)
        sources.sort(key=lambda item: json.dumps(item, sort_keys=True))
    if len(sources) == 1:
        table_node.metadata["partition_source"] = {
            k: v for k, v in sources[0].items() if k != "expression_hash"
        }
    else:
        # The legacy singular field must never masquerade as all partitions.
        table_node.metadata.pop("partition_source", None)


def _attach_native_sql(
    table_node: Node, sql_texts: list[str], source_file: str, warnings: list[ParseWarning]
) -> None:
    """Extract source tables from native SQL (Value.NativeQuery M, or a legacy
    ``query`` partition) into ``native_query_tables``/``partition_source``."""
    tables: set[tuple[str, str]] = set()
    for sql in sql_texts:
        for statement in parse_batch(sql):
            tables |= collect_source_tables(statement)
    existing = set(table_node.metadata.get("native_query_tables", []))
    table_node.metadata["native_query_tables"] = sorted(
        existing | {f"{schema}.{name}" for schema, name in tables}
    )
    expression_hash = hashlib.sha256("\n".join(sql_texts).encode("utf-8")).hexdigest()
    for schema, name in sorted(tables):
        _record_partition_source(
            table_node,
            {
                "schema": schema,
                "object": name,
                "raw_kind": "native_query",
                "expression_hash": expression_hash,
            },
        )
    if not tables:
        # zero extractable tables (ODBC {CALL}, non-T-SQL passthrough,
        # broken SQL): the source exists but can't be statically traced —
        # mark it unresolved and warn, never leave the table looking
        # healthy with no upstream (hard rule 4)
        table_node.metadata["partition_source_unresolved"] = True
        warnings.append(
            ParseWarning(
                file=source_file,
                message=(f"native query of {table_node.name} could not be analyzed — no source tables found"),
                category="unresolved_partition_source",
            )
        )
    # multiple tables: recorded above; each is resolved separately by the linker


def _mark_partition_unresolved(
    table_node: Node, detail: str, source_file: str, warnings: list[ParseWarning]
) -> None:
    """The hard-rule-4 safety net: an untraceable partition must never leave
    the table looking healthy with no upstream — mark it and warn."""
    table_node.metadata["partition_source_unresolved"] = True
    warnings.append(
        ParseWarning(
            file=source_file,
            message=f"partition source of {table_node.name} not recognized ({detail})",
            category="unresolved_partition_source",
        )
    )


def _attach_partition_source(
    table_node: Node, m_text: str, source_file: str, warnings: list[ParseWarning]
) -> None:
    refs, native_sql = extract_sources(m_text)
    if native_sql:
        _attach_native_sql(table_node, native_sql, source_file, warnings)
        # A query that also navigates to a table (a native query joined to a
        # navigation) keeps every source: the navigation refs are recorded below.
    kinds = {ref.raw_kind for ref in refs}
    if kinds == {"static"}:
        # inline/calculation/parameter table — no database lineage by design
        table_node.metadata["partition_static"] = True
        return
    if kinds == {"as_model"}:
        # DirectQuery chain to another semantic model — resolved later, against
        # the model graph (not SQL), by link_composite_models.
        source = {"model": refs[0].object_name}
        sources = table_node.metadata.setdefault("model_sources", [])
        if source not in sources:
            sources.append(source)
        table_node.metadata["model_source"] = source
        return
    expression_hash = hashlib.sha256(m_text.encode("utf-8")).hexdigest()
    for ref in refs:
        # Every navigation source the result depends on (a join or append of two
        # tables gives two, #88); each is resolved separately by the linker.
        _record_partition_source(
            table_node,
            {
                "schema": ref.schema_name,
                "object": ref.object_name,
                "raw_kind": ref.raw_kind,
                "expression_hash": expression_hash,
            },
        )
    if refs or native_sql:
        return
    _mark_partition_unresolved(table_node, "M source not traceable", source_file, warnings)


def _mark_measure_tables(graph: LineageGraph, model_name: str) -> None:
    """Tag each table that hosts measures but has no visible data columns as a
    "measure home table" (issue #27) — the ``Ad Hoc Measures`` convention: a
    table that exists only to hold measures. A column-less table with measures,
    or one whose only columns are hidden, qualifies.

    Runs once per model, after its last file: a table may be declared in parts
    over several files, and only all of them together say whether a visible
    column exists (issue #161)."""
    model_key = normalize_identifier(model_name)
    nodes = [node for node in graph.nodes.values() if node.schema_name == model_key]
    homes = {node.metadata.get("home_table") for node in nodes if node.node_type is NodeType.MEASURE}
    for table in nodes:
        if table.node_type is not NodeType.PBI_TABLE:
            continue
        hidden = set(table.metadata.get("hidden_columns", []))
        if table.id in homes and all(column.name in hidden for column in table.columns):
            table.metadata["measure_table"] = True
        else:
            table.metadata.pop("measure_table", None)


def _hidden_measure(lines: list[str], start: int, indent: int) -> bool:
    """Inspect direct properties after the DAX body, not nested KPI or annotation text."""
    property_indent = None
    for i in range(start, len(lines)):
        line = lines[i].strip()
        if not line:
            continue
        depth = _indent(lines[i])
        if depth <= indent:
            break
        if property_indent is None or depth < property_indent:
            property_indent = depth
        if depth == property_indent and (match := _IS_HIDDEN_RE.fullmatch(line)):
            return (match.group(1) or "true").lower() == "true"
    return False


def parse_table_file(
    text: str, model_name: str, model_id: str, entry: FileEntry, graph: LineageGraph
) -> list[ParseWarning]:
    """Parse one .tmdl file's table/column/measure/partition blocks into
    graph nodes and feeds edges.
    """
    warnings: list[ParseWarning] = []
    model_key = normalize_identifier(model_name)
    lines = text.splitlines()
    table_node: Node | None = None
    current_column: Column | None = None
    column_indent = 0  # indent of current_column's header line
    # indent of current_column's own property lines (its shallowest deeper line so far)
    column_prop_indent: int | None = None
    # indent of the current table's direct children (its shallowest indented line so far)
    table_child_indent: int | None = None
    table_child_space = ""  # that line's leading whitespace itself (tabs or spaces)
    pending_doc: list[str] = []  # accumulates `///` doc-comment lines

    def take_doc() -> str:
        """Cleaned description from the doc-comment lines above an object,
        skipping the 'TODO: Add description' placeholder. Resets the buffer."""
        text_ = " ".join(pending_doc).strip()
        pending_doc.clear()
        return "" if text_.upper().startswith("TODO") else text_

    i = 0
    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()
        if not stripped:
            pending_doc.clear()  # a blank line breaks doc-comment adjacency
            i += 1
            continue
        if stripped.startswith("///"):
            pending_doc.append(stripped[3:].strip())
            i += 1
            continue
        indent = _indent(raw)

        if indent == 0:
            table_match = _TABLE_RE.match(stripped)
            if table_match:
                table_child_indent = None
                name = _unquote(table_match.group(1))
                table_desc = take_doc()
                table_node = graph.add_node(
                    Node(
                        id=Node.make_id(NodeType.PBI_TABLE, model_name, name),
                        node_type=NodeType.PBI_TABLE,
                        name=normalize_identifier(name),
                        schema_name=model_key,
                        display_name=name,
                        source_file=entry.path,
                        metadata={
                            "repo_key": entry.repo_key,
                            "definition_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                            **({"description": table_desc} if table_desc else {}),
                        },
                    )
                )
                graph.add_edge(
                    Edge(
                        source_id=table_node.id,
                        target_id=model_id,
                        edge_type=EdgeType.FEEDS,
                        evidence=entry.path,
                    )
                )
                current_column = None
                i += 1
                continue

            expr_match = _EXPRESSION_RE.match(stripped)
            if expr_match:
                # a shared expression (expressions.tmdl) — collect its M body so
                # entity partitions can resolve their expressionSource later
                expr_name = _unquote(expr_match.group(1))
                expr_parts = [expr_match.group(2)] if expr_match.group(2) else []
                i += 1
                while i < len(lines):
                    nxt = lines[i]
                    body = nxt.strip()
                    if body and (_indent(nxt) == 0 or _PROPERTY_RE.match(body) or _ANNOTATION_RE.match(body)):
                        break
                    if body:
                        expr_parts.append(body)
                    i += 1
                model_meta = graph.nodes[model_id].metadata
                model_meta.setdefault("expressions", {})[normalize_identifier(expr_name)] = "\n".join(
                    expr_parts
                ).strip()
                pending_doc.clear()
                continue

        if table_node is None:
            i += 1
            continue
        if indent > 0 and (table_child_indent is None or indent < table_child_indent):
            table_child_indent = indent
            table_child_space = raw[:indent]
        # Only a table's direct child can be a measure/column/partition object. A deeper
        # line is inside a body no branch below consumes (a `kpi` or
        # `formatStringDefinition` expression, a `calculationItem`, an annotation value),
        # where a line of DAX, a comment or text may start with any of those words.
        is_table_child = table_child_indent is None or indent <= table_child_indent

        if current_column is not None:
            if indent <= column_indent:
                # a sibling block (hierarchy, partition, measure, another column) or a
                # shallower line: the column's block is over, so nothing below is its
                # property
                current_column = None
            elif column_prop_indent is None or indent < column_prop_indent:
                column_prop_indent = indent
        # A line deeper than the column's own properties sits inside one of its child
        # blocks (`variation X`, a multi-line annotation value): not the column's.
        in_column_child = (
            current_column is not None and column_prop_indent is not None and indent > column_prop_indent
        )

        measure_match = _MEASURE_RE.match(stripped) if is_table_child else None
        if measure_match:
            current_column = None
            measure_name = _unquote(measure_match.group(1))
            measure_desc = take_doc()
            i += 1
            # Consume the (possibly multi-line, possibly fenced) DAX body. The ``` fence
            # is a delimiter, never part of the DAX (capturing it splits the rendered code
            # box into empty fragments); see _consume_expression.
            # A header with no `=` has no expression: nothing to consume, empty DAX.
            dax = ""
            if measure_match.group(2) is not None:
                dax, i = _consume_expression(lines, i, indent, measure_match.group(2))
            measure = graph.add_node(
                Node(
                    id=Node.make_id(NodeType.MEASURE, model_name, measure_name),
                    node_type=NodeType.MEASURE,
                    name=normalize_identifier(measure_name),
                    schema_name=model_key,
                    display_name=measure_name,
                    source_file=entry.path,
                    metadata=(
                        {"dax": dax, "description": measure_desc, "home_table": table_node.id}
                        if measure_desc
                        else {"dax": dax, "home_table": table_node.id}
                    ),
                )
            )
            if _hidden_measure(lines, i, indent):
                measure.metadata["hidden"] = True
            graph.add_edge(
                Edge(
                    source_id=measure.id,
                    target_id=model_id,
                    edge_type=EdgeType.FEEDS,
                    evidence=entry.path,
                )
            )
            continue

        column_match = _COLUMN_RE.match(stripped) if is_table_child else None
        if column_match:
            name = normalize_identifier(_unquote(column_match.group(1)))
            expr = column_match.group(2)  # None => plain column; else a CALCULATED column
            current_column = Column(name=name, description=take_doc())
            column_indent, column_prop_indent = indent, None
            if expr is not None:
                current_column.constraints.append("CALCULATED")
            known = {c.name for c in table_node.columns}
            if name not in known:
                table_node.columns.append(current_column)
            i += 1
            if expr is not None:
                # `column Name = <DAX>`: consume the expression body just like a measure,
                # so its continuation lines aren't misread as properties — but KEEP
                # current_column pointing at the column so its own `dataType:` (a property
                # line, which ends the body) still attaches HERE, not to the previous column.
                _dax, i = _consume_expression(lines, i, indent, expr)
                # kept so the unused-fields report sees the columns it references
                table_node.metadata.setdefault("calculated_columns", {})[name] = _dax
            continue

        datatype_match = _DATATYPE_RE.match(stripped)
        if datatype_match and current_column is not None and not in_column_child:
            current_column.data_type = datatype_match.group(1)
            i += 1
            continue

        hidden_match = _IS_HIDDEN_RE.match(stripped)
        if hidden_match and current_column is not None and not in_column_child:
            # no value is the bare shorthand `isHidden`, which means true
            if (hidden_match.group(1) or "true").strip().lower() == "true":
                hidden = table_node.metadata.setdefault("hidden_columns", [])
                if current_column.name not in hidden:
                    hidden.append(current_column.name)
                    hidden.sort()
            i += 1
            continue

        partition_match = _PARTITION_RE.match(stripped) if is_table_child else None
        if partition_match:
            current_column = None
            partition_type = partition_match.group(2).lower()
            m_parts: list[str] = []
            mode: str | None = None
            entity_name: str | None = None
            expression_source: str | None = None
            i += 1
            while i < len(lines):
                nxt = lines[i]
                inner = nxt.strip()
                if inner and _indent(nxt) <= indent:
                    break
                if inner:
                    if (m := _MODE_RE.match(inner)) is not None:
                        mode = m.group(1).lower()
                    elif (m := _ENTITY_NAME_RE.match(inner)) is not None:
                        entity_name = _unquote(m.group(1))
                    elif (m := _EXPRESSION_SOURCE_RE.match(inner)) is not None:
                        expression_source = _unquote(m.group(1))
                source_match = _SOURCE_RE.match(inner) if inner else None
                if source_match:
                    source_indent = _indent(nxt)
                    if source_match.group(1):
                        m_parts.append(source_match.group(1))
                    i += 1
                    while i < len(lines):
                        deeper = lines[i]
                        deeper_inner = deeper.strip()
                        if deeper_inner and _indent(deeper) <= source_indent:
                            break
                        if deeper_inner:
                            m_parts.append(deeper_inner)
                        i += 1
                    continue
                i += 1
            # storage mode (import / directQuery / dual) — the defining trait of
            # a composite model; kept even when the source itself is unresolved
            if mode:
                table_node.metadata["storage_mode"] = mode
            body = "\n".join(m_parts)
            table_node.metadata.setdefault("partitions", []).append(
                {
                    "name": _unquote(partition_match.group(1)),
                    "type": partition_type,
                    "mode": mode or "",
                    "expression_hash": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                }
            )
            if partition_type == "m":
                _attach_partition_source(table_node, body, entry.path, warnings)
            elif partition_type == "calculated" and body.strip():
                # a DAX calculated table: its references are resolved against
                # the whole model by link_calculated_tables (issue #30)
                table_node.metadata["partition_calculated"] = True
                table_node.metadata["calculated_dax"] = "\n".join(
                    filter(None, [table_node.metadata.get("calculated_dax", ""), body])
                )
            elif partition_type == "query" and body.strip():
                # legacy provider partition: the source body is native SQL —
                # same lineage extraction as Value.NativeQuery (issue #30)
                _attach_native_sql(table_node, [body], entry.path, warnings)
            elif partition_type == "calculationgroup":
                # a calculation group's partition has no data source by design
                table_node.metadata["partition_static"] = True
            elif partition_type == "entity" and expression_source:
                # DirectQuery-to-AS table: its source lives in a shared
                # expression, resolved later by link_composite_models.
                source = {"entity": entity_name or "", "expression": expression_source}
                table_node.metadata.setdefault("entity_sources", []).append(source)
                table_node.metadata["entity_source"] = source
            else:
                # any other partition flavor (policyRange, inferred, an entity
                # with no expressionSource, an empty body…) is untraceable —
                # never silently healthy (hard rule 4, issue #30)
                _mark_partition_unresolved(
                    table_node, f"partition type '{partition_type}'", entry.path, warnings
                )
            pending_doc.clear()
            continue

        # An unrecognized `column …` header needs no reset of current_column (issue #8):
        # as a table child it already ended the previous column's block above.
        header_match = _OBJECT_HEADER_RE.match(stripped)
        # `column : Year` is a hierarchy level's property
        if header_match and is_table_child and not _PROPERTY_RE.match(stripped):
            # a measure/column header no pattern above could read: the object is
            # missing from the docs, so say so (never silently healthy)
            warnings.append(
                ParseWarning(
                    file=entry.path,
                    message=(
                        f"line {i + 1}: {header_match.group(1)} header not recognized, "
                        f"object skipped: {stripped[:120]}"
                    ),
                    category="tmdl_parse",
                )
            )
        elif (
            not is_table_child
            and not raw.startswith(table_child_space)
            and any(regex.match(stripped) for regex in (_MEASURE_RE, _COLUMN_RE, _PARTITION_RE))
        ):
            # tabs mixed with spaces: a declaration that is neither level with the
            # table's members nor provably inside one is reported, never guessed
            warnings.append(
                ParseWarning(
                    file=entry.path,
                    message=(
                        f"line {i + 1}: indented with different whitespace than the other members "
                        f"of {table_node.name}, object skipped: {stripped[:120]}"
                    ),
                    category="tmdl_parse",
                )
            )
        # any other line (property, hierarchy, level, relationship…) breaks
        # the adjacency between a `///` block and the object it documents
        pending_doc.clear()
        i += 1
    return warnings


def parse_model_file(text: str, model_node: Node) -> None:
    """Collect relationship blocks onto the model node.

    Relationships live in ``model.tmdl`` (older serialization) or, in the
    current Power BI Desktop default, a dedicated ``relationships.tmdl`` — this
    parses a ``relationship`` block wherever it appears at indent 0, so the grid
    populates either way.

    Each relationship records its column endpoints plus whether it is active
    (default ``true``), whether it cross-filters in both directions, and its
    end cardinalities (``fromCardinality`` / ``toCardinality``, default many /
    one), so the docs can show the model's real shape — inactive
    (role-playing), bidirectional, one-to-one and many-to-many edges, not just
    that an edge exists.
    """
    relationships: list[dict] = []
    current: dict | None = None
    for raw in text.splitlines():
        stripped = raw.strip()
        if _RELATIONSHIP_RE.match(stripped) and _indent(raw) == 0:
            current = {"active": True, "bidirectional": False}
            relationships.append(current)
            continue
        if current is None:
            continue
        if _indent(raw) == 0 and stripped:
            current = None
            continue
        from_match = _FROM_COLUMN_RE.match(stripped)
        if from_match:
            current["from"] = normalize_identifier(from_match.group(1))
        to_match = _TO_COLUMN_RE.match(stripped)
        if to_match:
            current["to"] = normalize_identifier(to_match.group(1))
        active_match = _IS_ACTIVE_RE.match(stripped)
        if active_match:
            current["active"] = active_match.group(1).strip().lower() != "false"
        cross_match = _CROSS_FILTER_RE.match(stripped)
        if cross_match:
            current["bidirectional"] = cross_match.group(1).strip().lower() == "bothdirections"
        # many / one; TOM's defaults (from many, to one) apply when omitted
        from_card_match = _FROM_CARDINALITY_RE.match(stripped)
        if from_card_match:
            current["from_cardinality"] = from_card_match.group(1).lower()
        to_card_match = _TO_CARDINALITY_RE.match(stripped)
        if to_card_match:
            current["to_cardinality"] = to_card_match.group(1).lower()
    complete = [r for r in relationships if "from" in r and "to" in r]
    if complete:
        merge_relationships(model_node, complete)


def link_composite_models(graph: LineageGraph) -> list[ParseWarning]:
    """Create lineage from a composite model's DirectQuery-to-AS tables to the
    upstream semantic model they chain to.

    Two shapes are handled: a partition whose M directly calls
    ``AnalysisServices.Database`` (stored as ``model_source``), and a TMDL
    ``entity`` partition pointing at a shared expression (``entity_source``)
    that does. Resolved against loaded semantic-model nodes; an unresolved
    target is flagged for diagnostics, never guessed.
    """
    warnings: list[ParseWarning] = []
    models = {key: model.id for key, model in graph.catalog_models().items()}
    for node_id in sorted(graph.nodes):
        node = graph.nodes[node_id]
        if node.node_type is not NodeType.PBI_TABLE:
            continue
        sources = [(s, None) for s in node.metadata.get("model_sources", [])]
        sources += [(None, s) for s in node.metadata.get("entity_sources", [])]
        if not sources:
            model_source = node.metadata.get("model_source")
            entity_source = node.metadata.get("entity_source")
            if model_source or entity_source:
                sources = [(model_source, entity_source)]
        for model_source, entity_source in sources:
            target_name: str | None = None
            if model_source:
                target_name = normalize_identifier(model_source.get("model", ""))
            else:
                owner = graph.nodes.get(f"semantic_model:{node.schema_name}")
                expr = (owner.metadata.get("expressions", {}) if owner is not None else {}).get(
                    normalize_identifier(entity_source.get("expression", ""))
                )
                if expr:
                    ref, _ = extract_source(expr)
                    if ref is not None and ref.raw_kind == "as_model":
                        target_name = normalize_identifier(ref.object_name)
                        node.metadata.setdefault("storage_mode", "directquery")
            upstream = models.get(target_name) if target_name else None
            if upstream is not None and upstream != f"semantic_model:{node.schema_name}":
                graph.add_edge(
                    Edge(
                        source_id=upstream,
                        target_id=node.id,
                        edge_type=EdgeType.FEEDS,
                        evidence=f"composite: DirectQuery to {target_name}",
                    )
                )
            else:
                node.metadata["partition_source_unresolved"] = True
                warnings.append(
                    ParseWarning(
                        file=node.source_file,
                        message=f"composite source of {node.name} ({target_name or '?'}) missing or ambiguous among loaded models",
                        category="unresolved_partition_source",
                    )
                )
    return warnings


def parse_tmdl(
    entries: list[FileEntry],
    graph: LineageGraph,
    *,
    on_file: Callable[..., None] | None = None,
) -> list[ParseWarning]:
    """Group TMDL files by semantic model, parse each, and resolve DAX
    measure dependencies per model.

    ``on_file`` (optional) is called once per entry for progress reporting.
    """
    warnings: list[ParseWarning] = []
    groups: dict[tuple[str, str, str], list[FileEntry]] = {}
    for entry in entries:
        root, model_name = model_root(entry.path)
        groups.setdefault((entry.repo_key, root, model_name), []).append(entry)

    by_name: dict[str, list[tuple[str, str]]] = {}
    for repo_key, root, name in groups:
        by_name.setdefault(normalize_identifier(name), []).append((repo_key, root))
    collisions = {name for name, roots in by_name.items() if len(set(roots)) > 1}
    for name in sorted(collisions):
        warnings.append(
            ParseWarning(
                file="; ".join(f"{repo}:{root}" for repo, root in sorted(by_name[name])),
                message=f"semantic model '{name}' has multiple source scopes; not merged. "
                "Review scope-qualified ID and saved intent/mapping migration before rebuilding.",
                category="identity_collision",
            )
        )
    for (repo_key, root, model_name), files in sorted(groups.items()):
        if normalize_identifier(model_name) in collisions:
            continue
        model_node = graph.add_node(
            Node(
                id=Node.make_id(NodeType.SEMANTIC_MODEL, "", model_name),
                node_type=NodeType.SEMANTIC_MODEL,
                name=normalize_identifier(model_name),
                display_name=model_name,
                metadata={"source_identity": [repo_key, root], "repo_key": repo_key},
            )
        )
        for entry in sorted(files, key=lambda e: e.path):
            if on_file:
                on_file(entry.path)
            try:
                text = _read(entry)
            except OSError as exc:
                warnings.append(ParseWarning(file=entry.path, message=str(exc), category="tmdl_parse"))
                continue
            if "\x00" in text:
                # BOM-less UTF-16 or binary: the line parser would silently
                # find nothing in NUL-interleaved text — warn and skip instead
                warnings.append(
                    ParseWarning(
                        file=entry.path,
                        message=(
                            "file does not decode as UTF-8/UTF-16 text (NULs remain — "
                            "likely UTF-16 without BOM or binary); re-save as UTF-8"
                        ),
                        category="encoding_unreadable",
                    )
                )
                continue
            basename = PurePosixPath(entry.path).name.lower()
            # Relationships are serialized in model.tmdl (older style) or a
            # dedicated relationships.tmdl (current default) — parse both.
            if basename in ("model.tmdl", "relationships.tmdl"):
                parse_model_file(text, model_node)
                # the model's home file is model.tmdl; fall back to a sibling
                # relationships.tmdl only when an export has no model.tmdl.
                if basename == "model.tmdl" or not model_node.source_file:
                    model_node.source_file = entry.path
            model_node.metadata.setdefault("definition_hashes", {})[entry.path] = hashlib.sha256(
                text.encode("utf-8")
            ).hexdigest()
            warnings += parse_table_file(text, model_name, model_node.id, entry, graph)
        _mark_measure_tables(graph, model_name)
        link_measures(graph, model_name)
        link_calculated_tables(graph, model_name)
    return warnings


def _read(entry: FileEntry) -> str:
    """Read a TMDL file tolerantly (BOM-aware — UTF-8/16/32 — replacement on
    bad bytes), same policy as the SQL reader."""
    return decode_text(Path(entry.abs_path).read_bytes())
