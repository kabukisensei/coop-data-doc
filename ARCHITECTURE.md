# Architecture

How `coop-data-doc` turns two git repos into lineage documentation. Read this
before changing code; `CONTRIBUTING.md` has the rules, this file has the *why*
and the *how*.

## The pipeline

```
coop-data-doc.yml ──► [crawler] ──► FileInventory (classified files)
                           │
             ┌─────────────┴───────────────┐
             ▼                             ▼
   [SQL parsers (M2)]            [Power BI parsers (M3)]
   sql_objects: CREATE           tmdl: tables/columns/measures/partitions
     TABLE/VIEW + columns        bim:  same, from model.bim JSON
   sql_procs: proc/trigger/      mcode: partition M ──► SourceRef
     function DML (INSERT/       dax:  measure ──► measure/table refs
     MERGE/UPDATE/TRUNCATE/EXEC) pbir: report/page/visual + field bindings
                                       (PBIR folders AND legacy report.json)
                                 pbix: best-effort zip extraction
             │                             │
             ▼                             ▼
   resolve_stub_references()      link_visual_bindings()
             └──────────────┬───────────────┘
                 prune_schemas() — drop system/ignored schemas (+ any schema
                                   not in a non-empty include_schemas)
                 assign_layers() — bronze/silver/gold (rules + heuristic)
                            │
                     [linker (M4)]
                cache → exact → config rule → fuzzy → interactive prompt
                answers persist to .lineage-cache.json (commit it)
                            │
                            ▼
                  LineageGraph  ── graph.json + diagnostics.json (artifacts)
                            │
             ┌──────────────┴──────────────┐
             ▼                             ▼
  [render/markdown (M5)]         [render/site (M5)]
  per-node .md + index.md        MkDocs Material, dark default,
  + manifest.json (for agents)   offline search + vendored assets
```

`cli.run_pipeline()` (`src/coop_data_doc/cli.py`) is the executable version of
this diagram — read it first when tracing behavior.

## The data model (everything flows through one graph)

`src/coop_data_doc/graph/model.py`:

- **Node** — `id`, `node_type`, `name`, `schema_name`, `source_file`,
  `columns`, free-form `metadata`. Ids are stable slugs:
  `"{type}:{schema}.{name}"`, lowercased, brackets stripped
  (`[dbo].[Fact Sales]` → `gold_table:dbo.fact sales`). For Power BI nodes,
  `schema_name` holds the normalized semantic-model name.
- **NodeType** — `bronze_table, silver_table, gold_table, view, stored_proc,
  semantic_model, pbi_table, measure, report, report_page, visual`.
- **Edge** — `source_id`, `target_id`, `edge_type`, `evidence`
  (a `"file: snippet"` string proving the edge — every edge is auditable).
- **Edge direction.** Edges are *authored* in the parser-natural direction,
  which is not always the data-flow direction. `Edge.flow()` normalizes:

  | edge_type | authored as | data flows |
  | --- | --- | --- |
  | `reads` | proc/view → table it reads | target → source |
  | `writes` | proc → table it writes | source → target |
  | `feeds` | view → pbi_table; pbi_table → model; model → report | source → target |
  | `defines` | proc → table it CREATEs | source → target |
  | `references` | measure → measure/table; proc → proc (EXEC) | target → source |
  | `visualizes` | report → pbi_table/measure | target → source |

  All traversal (`upstream()` / `downstream()`) uses `flow()`, so callers
  never think about authoring direction.

  **Reports are collapsed to one node.** Power BI report internals (pages,
  visuals) get messy fast and add little lineage value, so `pbir.parse_*`
  builds the full report→page→visual tree, the linker resolves each visual's
  field bindings, then `link_reports_to_models` adds a `model → report` edge
  per model a report draws from and `collapse_visuals` folds every page/visual
  into the report — re-pointing each `visualizes` edge up to the report and
  deleting the `report_page`/`visual` nodes. So the *final* graph has exactly
  one node per report, downstream of its model(s), with `report → measure/table`
  `visualizes` edges. (The table above shows that post-collapse shape.)

## Key design decisions

**Deterministic by construction.** Every iteration is sorted, ids are
normalized, serialization sorts keys and edges, and nothing embeds a
timestamp. Same inputs + same cache ⇒ byte-identical output
(`tests/test_determinism.py` enforces this). This is what makes
`coop-data-doc check` a valid CI freshness gate.

**Never guess lineage.** Anything not statically provable becomes a warning
or an `unresolved` marker, never an invented edge: dynamic SQL
(`sp_executesql`), opaque .pbix models, unrecognized M partitions.

**AST first, regex fallback second (SQL).** T-SQL proc bodies routinely
defeat sqlglot (cursors, WHILE, TRY/CATCH). `sql_procs` therefore processes
*statement by statement*: split the body on `;` (string/comment-aware
scanner), try sqlglot per chunk, and only for unparseable chunks apply
documented regex patterns — marking the proc
`metadata.parse_quality = "regex_fallback"` plus a warning so humans know to
eyeball it. Two sqlglot subtleties are handled centrally: temp tables lose
their `#` in the AST (flagged `temporary=True` instead — see
`is_temp_table`), and `UPDATE alias ... FROM table AS alias` needs alias
resolution for the write target.

**Layer assignment is a post-pass** (`layering.assign_layers`). Object *type*
comes from the SQL; the medallion *layer* (bronze/silver/gold) is assigned
from `config.layers` rules — by schema and/or source-path glob, precedence
gold → silver → bronze — with a read/write heuristic fallback (a table only
ever read → silver source; one created here → gold). `display_name` carries
the original-case name for rendering while ids stay normalized.
`prune_schemas` first drops system schemas (`sys`/`information_schema`/
`tempdb`/`guest`/`db_*`) and any `ignore_schemas`, which would otherwise appear
as phantom nodes from catalog references. A non-empty `include_schemas` makes
pruning opt-in: only the listed schemas survive (`ignore_schemas` still wins on
conflict).

**Name gaps are a first-class problem.** View schemas and semantic-model
names are similar but not identical (e.g. schema `sales` feeds the
"Sales Analytics" model). The linker ladder
(`linker/resolver.py`) goes: cache → exact id match → `schema_mappings`
config rule → fuzzy (`difflib`, auto-accept ≥ 0.92, prompt 0.60–0.92) →
interactive `questionary` prompt. Every interactive answer is written to
`.lineage-cache.json` immediately (crash-safe), so the second run asks
nothing.

**Two renderers, one graph.** `render/markdown.py` emits strict fixed-order
YAML front-matter (`id`, `type`, `name`, `schema`, `layer`, `source_file`, `path`,
`upstream_inputs`, `downstream_dependents`, `tags`) so agents can parse pages
without heuristics; `manifest.json` is the whole serialized graph for
programmatic consumers. Page filenames come from `slug()` (filesystem-safe,
length-bounded, hash-suffixed for uniqueness — not derivable from the id), so
the `path` field is the source of truth for where a node's page lives. Beyond
the contract + lineage tables, pages carry purpose-built sections, all
deterministic:

- **Relationship Grid** (semantic models) — a fact × dimension matrix
  from the model's parsed relationships (TMDL `relationships.tmdl` or the older
  inline `model.tmdl`, and `.bim`), marking active/inactive/bidirectional edges and
  any that are one-to-one or many-to-many.
- **Upstream lineage** (measures + the gold tables/views that feed a model) — a
  "trace back to source" view as a clickable indented text tree, so a
  functional user can walk a report number back to the SQL behind it.
- **Unused measures** (semantic models) — a cleanup roll-up of measures nothing
  references or shows, with a matching advisory badge on each measure's page.
- **Unused tables and columns** (semantic models a parsed report reads) — model
  tables and columns no report shows or filters and no DAX in the model references
  (measures, calculated tables, calculated columns). A table that is only joined is
  listed; relationship key columns are not, and neither is any column of a table
  some DAX takes whole as `DISTINCT(Orders)` or `VALUES(Orders)` (its distinct rows
  depend on every column). Hidden columns are marked. Advisory:
  RLS, calculation groups, field parameters, sort-by columns and outside reports are
  not seen (`render/unused_fields.py`). Measures carry `home_table` and tables carry
  `hidden_columns` / `calculated_columns` metadata for it.
- **Report pages are deliberately minimal** — just the model(s) a report draws
  from and the measures/tables it references (no per-visual detail); the nav
  nests each report under every model it draws from.

`render/site.py` synthesizes a Material config and post-processes the built
HTML so the portal works over `file://` with zero network: vendored
iframe-worker shim (URL rewritten in the HTML), `font: false`,
`use_directory_urls: false`.

`render/lineage_view.py` writes the portal's Lineage page: the graph converted
to the data shape of a vendored lineage screen (`templates/assets/lineage`,
from pbi-doc-generator, MIT, its script unchanged) as one self-contained
folder. The portal page frames that folder, so the screen's stylesheet and the
Material theme never meet. Links are drawn from `Edge.flow()`; objects with a
not-traced marker or a warning on their file are flagged and listed, never
given an edge. `lineage-view` writes the same folder on its own with an edit
marked: the seeds come from `--changed` names or from `graph.diff.impact_map`
(the baseline modes of `impact`), the affected set from
`LineageGraph.downstream`. A seed the graph no longer holds (an object removed
since the baseline) is named, never drawn, and what it fed in the baseline is
still counted as affected.

**Human content survives regeneration.** Each page has a Business Intent
block between `<!-- intent:begin/end -->` markers; the renderer carries the
existing block forward verbatim. `check` copies the committed tree before
re-rendering for the same reason.

## For agents: answering questions from the output

- *"What breaks if I drop column X from view Y?"* — open the view's page
  (find it via the `path` field, not by computing a filename), read
  `downstream_dependents`, follow each page's front-matter transitively
  (or walk `manifest.json` edges with the
  flow table above).
- *"Where does this report number come from?"* — report page lists the
  measures it references → measure page's **Upstream lineage** tree walks it the
  whole way back: measure → `references` → pbi_table → `feeds` → view → `reads`
  → gold table → `writes` ← proc → `reads` → silver sources.
- Trust levels: edges carry `evidence`; nodes parsed via fallback carry
  `metadata.parse_quality = "regex_fallback"`; DAX/measure edges are
  heuristic (`dax_refs_heuristic`).

## Repo layout

```
src/coop_data_doc/
├── cli.py            entrypoints + run_pipeline (the orchestration) + interactive menu
├── config.py         coop-data-doc.yml model (repos/layers/ignore+include_schemas) + ParseWarning
├── crawler.py        repo walk + FileKind classification
├── folders.py        top-level folder allowlist backing the `folders`/`set-folders` commands
├── graph/            model.py (Node/Edge/LineageGraph, display_name), serialize.py
├── parsers/          sql_common/sql_objects/sql_procs, tmdl/bim/mcode/dax/pbir/pbix
├── layering.py       medallion layer assignment + system/ignored/include-schema pruning
├── linker/           resolver.py (ladder), cache.py, interactive.py
├── diagnostics.py    severity-classified warnings → console / JSON / HTML page
├── progress.py       stderr progress bars + spinner (TTY-only)
├── wizard.py         interactive `setup` (repos, layers, ignore, mappings)
├── cross_database.py  joins a three-part reference to the object a live source's snapshot documents (offline; files only)
├── live.py           `snapshot` — the only database-connected command: a live dev database's catalog written as source files (never imported by the pipeline)
├── upgrade.py        `upgrade` — the only networked command (PyPI/git); reports whether a newer release exists and prints the command to run (never self-updates)
├── render/           markdown.py, paths.py, site.py (layer-grouped nav), lineage_view.py (clickable Lineage page)
└── templates/assets/ vendored iframe-worker + first-party doc-tree.js/nav-collapse.js + custom.css + brand/ defaults + lineage/ (vendored lineage screen, MIT, with its licence)
tasks/                original builder briefs — double as interface docs
tests/                fixtures/repo_sql + fixtures/repo_pbi drive everything
```
