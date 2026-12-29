"""Run diagnostics — one place that classifies every warning/unresolved
reference by severity and renders it three ways: a console summary, a
machine-readable ``diagnostics.json``, and a human ``diagnostics.md`` page
in the HTML portal.

Severity is advisory — nothing here is fatal to a build:
- error : a parse genuinely failed / data is missing
- warning: lineage is degraded or heuristic (worth a look)
- info  : expected/cosmetic (no action usually needed)
"""

from __future__ import annotations

import html
from collections import Counter
from dataclasses import dataclass, field

from coop_data_doc.config import ParseWarning

_SEVERITY: dict[str, str] = {
    # parse failures / missing data
    "identity_collision": "error",
    "crawl_incomplete": "error",
    "tmdl_parse": "error",
    "bim_parse": "error",
    "pbir_parse": "error",
    "report_json_parse": "error",
    "pbix_unreadable": "error",
    "pbix_layout_parse": "error",
    "cache_invalid": "error",
    # data genuinely missing from the docs — a corrupt/undecodable file or a truncated proc
    # means whole objects are silently absent, which must fail the CI gate (issue #16).
    "encoding_unreadable": "error",
    "proc_body_not_found": "error",
    # a parallel SQL-parse worker that raised: that whole file's objects/procs are absent
    # from the docs (data missing), so — like encoding_unreadable — it is an ERROR that
    # fails even `check --lenient`. It is also self-degrading: the file simply contributes
    # nothing and the build completes; a re-run without --jobs re-parses it in-process.
    "parse_worker_error": "error",
    # repo debris (a definition.pbir outside any *.Report folder): skipped and
    # noted; nothing the estate documents is missing, so never an error
    "pbir_stray_file": "warning",
    # degraded / heuristic lineage
    "dynamic_sql": "warning",
    "regex_fallback": "warning",
    "unresolved_partition_source": "warning",
    "unresolved_reference": "warning",
    "ambiguous_visual_binding": "warning",
    # a visual binding entity matching NO documented table in any model: unlike
    # ambiguous_visual_binding (a real object exists, we just can't attribute it
    # to one model), there is nothing to link at all — the model may have dropped
    # the table or the model isn't documented. Deliberately NOT in STRICT_CATEGORIES:
    # "never guess lineage" (rule #4) means an entity that matches nothing is a
    # heads-up, never a missing edge to a known object, so it's tolerated by
    # --strict/check like the equally-unguessable pbir_external_model.
    "unmatched_visual_entity": "warning",
    # a report's definition.pbir declares a model not among the loaded repos
    # (e.g. a published model reached byConnection): the report's table/measure
    # lineage is knowingly incomplete, never wired to a guessed local model.
    "pbir_external_model": "warning",
    "fuzzy_auto": "warning",
    "cache_pruned": "warning",
    "cache_source_changed": "warning",
    "cache_source_unverified": "warning",
    "cache_key_unmatched": "warning",
    # a locked/read-only .lineage-cache.json couldn't be written (Windows
    # OneDrive/Defender lock small JSON files transiently). The answers stay in
    # memory and each subsequent write re-attempts the whole file, so a transient
    # lock self-heals; a warning, never a gate failure (unlike the READ failure
    # "cache_invalid", missing committed answers can't be silently missing here —
    # they're still resolved for this run, just not yet on disk).
    "cache_write_failed": "warning",
    # the SQL parse cache is DERIVABLE (never committed) — a corrupt/stale one self-heals on
    # the next build, so it degrades to a cold parse and is a warning, never a CI failure
    # (unlike the committed .lineage-cache.json's "cache_invalid", which is an error).
    "parse_cache_invalid": "warning",
    "pbix_opaque_model": "warning",
    # a config still listing the retired `reviews:` files (the review-findings
    # composition was removed with coop-sql-review / coop-dax-review)
    "reviews_retired": "warning",
    # the database's own dependency list (sqlsc's Dependencies.json) names a
    # reference the parse did not link: a lineage gap made visible, never a gate
    "catalog_dependency_unparsed": "warning",
    "catalog_dependencies_unreadable": "warning",
    # an sqlsc file (its name is the database's name) whose CREATE declares another
    # object, e.g. one renamed after it was scripted: documented as declared, never a gate
    "sqlsc_declaration_mismatch": "warning",
    # two live sources define the same schema.name (one node holds both), and a
    # cross-database reference that therefore could not be joined: never a gate
    "live_source_name_collision": "warning",
    "cross_database_ambiguous": "warning",
    # a classified .sql file that contributed zero nodes and zero warnings
    # (unsupported DDL, empty file) — a coverage gap, never silent (issue #31)
    "sql_no_objects": "warning",
    "symlink_escape": "error",
    "file_too_large": "error",
    "file_unreadable": "error",
    # a live snapshot's manifest names an object the database lists but the read
    # could not see (no definition or columns visible, or a file-name collision):
    # it is missing from the docs, not deleted, so it fails the gates like a file
    # that could not be read
    "snapshot_object_unread": "error",
    "interactive_unavailable": "warning",
    # expected / cosmetic
    "layer_unclassified": "info",
    "select_star_view": "info",
    "unclassified_file": "info",
}
_DEFAULT_SEVERITY = "warning"
_SEVERITY_ORDER = ("error", "warning", "info")


def severity_of(category: str) -> str:
    return _SEVERITY.get(category, _DEFAULT_SEVERITY)


def _md_cell(value: str) -> str:
    """Make free text safe inside a Markdown table cell: escape pipes and
    collapse newlines (an unescaped '|' or newline breaks the table row).

    File/message cells can carry user-derived content — e.g. a Power BI page or
    object name with a literal '|' — so this mirrors render/markdown._cell.
    """
    return html.escape(value or "", quote=False).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


@dataclass
class Diagnostics:
    """Aggregated, severity-classified issues from one pipeline run."""

    warnings: list[ParseWarning] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)

    def items(self) -> list[tuple[str, str, str, str, str]]:
        """Unified, sorted (severity, category, file, message) rows."""
        rows: list[tuple[str, str, str, str, str]] = []
        for w in self.warnings:
            rows.append((severity_of(w.category), w.category, w.file, w.message, ""))
        for node_id in self.unresolved:
            rows.append(
                (
                    severity_of("unresolved_reference"),
                    "unresolved_reference",
                    node_id,
                    f"{node_id} could not be matched to a SQL object",
                    node_id,
                )
            )
        rows.sort(key=lambda r: (_SEVERITY_ORDER.index(r[0]), r[1], r[2], r[3]))
        return rows

    def category_counts(self) -> Counter:
        counts: Counter = Counter()
        for severity, category, _file, _msg, _obj in self.items():
            counts[(severity, category)] += 1
        return counts

    def severity_counts(self) -> dict[str, int]:
        counts = {s: 0 for s in _SEVERITY_ORDER}
        for severity, _c, _f, _m, _obj in self.items():
            counts[severity] += 1
        return counts

    @property
    def total(self) -> int:
        return len(self.items())

    # -- renderers ----------------------------------------------------------

    def console_lines(self) -> list[str]:
        """Lines for the terminal summary (grouped by severity)."""
        rows = self.items()
        if not rows:
            return ["No issues found."]
        sev = self.severity_counts()
        head = ", ".join(f"{sev[s]} {s}{'s' if sev[s] != 1 else ''}" for s in _SEVERITY_ORDER if sev[s])
        lines = [f"Diagnostics: {head}"]
        by_cat = self.category_counts()
        for severity in _SEVERITY_ORDER:
            cats = sorted(c for (s, c) in by_cat if s == severity)
            for category in cats:
                lines.append(f"  [{severity}] {category:30} {by_cat[(severity, category)]}")
        # top offending files (deterministic: by count desc, then filename)
        file_counts = Counter(f for _s, _c, f, _m, _obj in rows)
        top = sorted(file_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        if top:
            lines.append("  most affected:")
            lines.extend(f"    {f} ({n})" for f, n in top)
        return lines

    def to_envelope(self) -> dict:
        return {
            "tool": "coop-data-doc",
            "schema_version": 1,
            "findings": [
                {
                    "rule": c,
                    "severity": s,
                    "message": m,
                    "file": f,
                    "line": 0,
                    "object": obj,
                }
                for s, c, f, m, obj in self.items()
            ],
        }

    def to_json(self) -> dict:
        return {
            "severity_counts": self.severity_counts(),
            "issues": [
                {"severity": s, "category": c, "file": f, "message": m} for s, c, f, m, _obj in self.items()
            ],
        }

    def to_markdown(self, project_name: str) -> str:
        rows = self.items()
        out = [f"# Diagnostics — {html.escape(project_name, quote=False)}", ""]
        if not rows:
            out.append("✅ No issues found.")
            out.append("")
            return "\n".join(out)
        sev = self.severity_counts()
        out.append("| Severity | Count |")
        out.append("| --- | --- |")
        for s in _SEVERITY_ORDER:
            if sev[s]:
                out.append(f"| {s} | {sev[s]} |")
        out.append("")
        out.append(
            "_error = a parse failed or data is missing · warning = lineage degraded or "
            "heuristic · info = expected/cosmetic._"
        )
        by_cat = self.category_counts()
        for severity in _SEVERITY_ORDER:
            cats = sorted(c for (s, c) in by_cat if s == severity)
            if not cats:
                continue
            out.append("")
            out.append(f"## {severity.capitalize()}")
            for category in cats:
                out.append("")
                out.append(f"### `{html.escape(category, quote=False)}` ({by_cat[(severity, category)]})")
                out.append("")
                out.append("| File / Object | Detail |")
                out.append("| --- | --- |")
                for s, c, f, m, _obj in rows:
                    if s == severity and c == category:
                        out.append(f"| {_md_cell(f)} | {_md_cell(m)} |")
        out.append("")
        return "\n".join(out)
