# coop-data-doc — Agent Contract

> **For AI agents and automation scripts.** This document is the canonical
> contract for programmatic interaction with `coop-data-doc`. It is kept
> up-to-date with the code; if it diverges, the code wins and this doc
> should be patched.

## Quick Start (Agent Mode)

```bash
# 1. Check if a project is already configured
coop-data-doc status

# 2. If not, scaffold a config (non-interactive)
coop-data-doc init --force
# ...edit coop-data-doc.yml...

# 3. Build docs headlessly
coop-data-doc build --non-interactive --strict

# 4. Check freshness in CI
coop-data-doc check --lenient
```

> **PATH-independent invocation.** Every command also runs as
> `python -m coop_data_doc <command>` (e.g. `python -m coop_data_doc build
> --non-interactive`) with a Python the package is installed into (a dev venv or a
> plain `pip install`) — same entry point. A pipx install lives in its own
> environment, so there run the launcher by its full path instead
> (`python -m pipx environment --value PIPX_BIN_DIR` prints its folder).

> **Python for dev installs: 3.10–3.13 only — never 3.14.** 3.14 breaks the
> editable-install `.pth` / console-script imports, so both `coop-data-doc`
> and `python -m coop_data_doc` fail on a `pip install -e` install. Setup:
> `python3.13 -m venv .venv && .venv/bin/pip install -e ".[dev]"`
> (or `make setup`). End users installing from PyPI via pipx are unaffected.

## Environment (Working on This Repo)

Linux and macOS are equally supported; every command below is copy-paste on both.

- **Venv** (Python 3.13; 3.10–3.13 only, never 3.14). Rebuild from scratch:
  `rm -rf .venv && python3.13 -m venv .venv && .venv/bin/pip install -e ".[dev]"`
- **Tests:** `.venv/bin/python -m pytest -q` — expect the full suite to pass in a few seconds, with zero failures.
- **Lint:** `.venv/bin/ruff check src tests && .venv/bin/ruff format --check src tests` — pass looks like `All checks passed!` then `N files already formatted`.
- **Before starting any work:** `git pull --ff-only`. If the tree is dirty or the pull fails: stop and report — do not stash, reset, or commit around it.
- **Secrets:** none exist and none are needed (the pipeline is offline; `snapshot` signs in with the machine's own Entra ID or Windows sign-in and accepts no password). Never add tokens, connection strings, or credentials to code, config, or fixtures.
- **Releases:** pushing a `v*` tag publishes to PyPI (`.github/workflows/publish.yml`). Never create or push a `v*` tag unless Aaron explicitly requested a release and named the version — a clean tree or a finished task is **not** a release signal.
- **Headless machines (VPS/CI):** run only this repo's unit tests and fixtures. The full-corpus reference estates (`fabric` / `fabric-dw`, see `CONTRIBUTING.md` → Testing strategy) live on Azure DevOps with interactive-only auth and **cannot be cloned or pulled headlessly**; any task needing them (full estate builds, the ~948-object benchmark) is Aaron's-Mac-only — report it back instead of attempting it.

## CLI Contract for Agents

All commands exit with these codes:

| Exit code | Meaning |
|-----------|---------|
| `0` | Success |
| `1` | Stale docs / friendly error / config not found |
| `2` | Unresolved references, risky/unresolved warnings (`regex_fallback`, `dynamic_sql`, `unresolved_partition_source`, `ambiguous_visual_binding`), error-severity diagnostics (corrupt/undecodable files, truncated procs — data is missing), invalid CLI args, or JSONL setup protocol errors (malformed/oversized/mismatched answers — see `docs/jsonl-setup-protocol.md`) |
| `130` | Cancelled with Ctrl+C |

> **Tolerated (non-gating) advisory warning:** `unmatched_visual_entity` — a
> visual binding entity matching NO documented table in any model. Unlike
> `ambiguous_visual_binding` (a real object exists but can't be attributed to one
> model), there is nothing to link, so per "never guess lineage" it is a heads-up
> the portal lists, never a failure: it does **not** affect exit code 2, even
> under `build --strict` / `check`.

### Global flags (before subcommand)

| Flag | Effect |
|------|--------|
| `--version` | Print version and exit 0 |
| `-v, --verbose` | Debug logging + full tracebacks |
| `-q, --quiet` | Suppress warning summaries and progress |
| `--log-file PATH` | Write a verbose debug log to `PATH` (console stays at warning level) |

`--config PATH` is **not** global — it is a per-subcommand option (see each command below).

### Commands

- **`coop-data-doc compare-impact REPORT --source CONFIG REPO --target CONFIG REPO --attest-inputs [--out DIR]`** reads a complete saved Schema Compare SQL-folder report and two separately built graphs. `REPO` is a config key. Attestation confirms each graph is fresh for that exact side and has one collision-free SQL repo; matching folder names alone cannot prove this. Adds use source, drops target, and alters require both. Optional `--out` writes linked `source/index.html` and `target/index.html` viewers in a new directory outside both sides’ sources and outputs.
  - stdout JSON: `matches` and `unresolved` use zero-based change indexes. Check `evidence` and each side’s `impacts`, `untraced`, `unattached` and `diagnostics` under `sides`. Exit `0` means mapped, not safe. Exit `2` with JSON withholds unresolved changes. Invalid or incomplete reports exit `1`. Empty results never prove zero impact.

- **`lineage OBJECT --column COL`** and both Lineage screens trace SQL columns upstream only. `source_columns` entries marked `(unknown mapping)`, `(ambiguous node)` or `(unresolved node)` are not verified origins. Implicit INSERT targets cannot be inferred from SELECT aliases. Rebuild older graphs to trace procedure and trigger mappings.

- **`coop-data-doc impact`**: Computes the downstream impact of changed nodes against a baseline graph (either via `--baseline PATH` or `--git REF`). Can also seed impact from specific files using `--files`. Outputs JSON or markdown. With `--git REF` the committed graph is read at the built graph's path relative to the git worktree that holds the config (so a config below the worktree root, or an output folder beside it, reads its own baseline); an output folder outside that worktree is a clear error.
  - JSON shape: `{"<node_id>": ["<downstream_node_id_1>", "<downstream_node_id_2>", ...]}`. It maps seeded/changed node IDs to their downstream node IDs.


- **`coop-data-doc lineage-view`**: Writes the clickable lineage page (the portal's Lineage screen) as a self-contained folder, from the built `graph.json`, and marks what an edit affects. `--changed OBJECT` (repeat it, or list more objects after it) names the objects being edited: a node id or a name, resolved as `lineage` resolves it. Each is marked as edited and everything downstream of it, in data-flow direction, as affected; an edited object is never counted as affected. `--files PATH` marks the objects a source file defines; `--baseline PATH` / `--git REF` mark what differs from a baseline graph (the same seeds `impact` reports, read the same way). With none of these it writes the plain screen. `--out DIR` picks the folder (default: `lineage-view` beside `output.dir`); it must not overlap a source folder, `output.dir` or `output.site_dir` (a folder that is a link, the default one included, is checked where it points), and a folder holding an `index.html` this command did not write is left alone.
  - Exit `1` and nothing written when a name matches several objects (the message lists the candidate ids), matches none, a `--files` path defines no object, or the folder is refused.
  - Reads `diagnostics.json` beside the graph for what is not fully traced; without it only the markers stored in the graph are used (`"diagnostics": "not read"`).
  - stdout JSON: `{"path": "<index.html>", "objects": N, "links": N, "changed": [ids], "affected": [ids], "gone": [ids], "untraced": {"changed": [ids], "affected": [ids], "other": [ids]}, "diagnostics": "read" | "not read"}`. `gone` are ids a baseline named that the built graph no longer holds (listed on the page, never drawn). What a `gone` object fed in the baseline is in `affected`, so `affected` can hold ids while `changed` is empty (an upstream object was removed and its consumers are still there); the page then opens with that count and names the `gone` objects. `untraced.affected` are affected objects whose own lineage is incomplete; `untraced.other` are untraced objects the graph does not link to the edit, which could still depend on it. **An empty `affected` does not prove nothing is affected: read `untraced` first.** The page's embedded data carries the same under `impact` (`changed`, `affected`, `gone`, `untraced_changed`, `untraced_affected`, `untraced_other`).


- **`coop-data-doc findings`**: Emits data-doc diagnostics (dynamic SQL, unresolved refs, etc.) as a standard JSON review-findings envelope. This makes coop-data-doc a first-class producer of findings that can be consumed by other suite tools.


- **`coop-data-doc export`**: Exports the built graph (`graph.json`) as 4 deterministic CSV files: `objects.csv`, `columns.csv`, `measures.csv`, `edges.csv`. Ideal for providing spreadsheet deliverables.


| Command | Agent use | Key flags |
|---------|---------|-----------|
| `coop-data-doc` | Interactive menu (bare, TTY only) | — |
| `coop-data-doc status` | **Check project state** — config exists? docs built? stale? | `--config` |
| `coop-data-doc init [PATH]` | Scaffold a starter config | `--force` |
| `coop-data-doc setup [PATH]` | Interactive wizard (human); `--transport jsonl` for bridges (see `docs/jsonl-setup-protocol.md`) | `--transport` |
| `coop-data-doc build` | Full pipeline + render | `--non-interactive`, `--strict`, `--skip-html`, `--no-parse-cache`, `--jobs N`, `--config` |
| `coop-data-doc update` | Alias for `build` — prefer `build` in scripts/CI (prints a notice: in the sibling review tools `update` means self-update; the self-update command here is `upgrade`) | Same as `build` |
| `coop-data-doc scan` | Crawl + parse + link only; writes `graph.json` | `--non-interactive`, `--strict`, `--no-parse-cache`, `--jobs N`, `--config` |
| `coop-data-doc check` | CI gate — exits 1 if stale, 2 if problems | `--lenient`, `--no-parse-cache`, `--config` |
| `coop-data-doc folders` | List each repo's top-level folders + documented state (JSON) | `--config` |
| `coop-data-doc set-folders` | Set which top-level folders a repo documents (non-interactive) | `--repo` (required), `--include` (comma-separated), `--config` |

**Folder selection is an allowlist.** `set-folders --repo sql --include A,B` writes
file-type-scoped include globs for exactly those folders (`A/**/*.sql`, … — base patterns
taken from the repo's current include list, falling back to the built-in defaults),
drops any `**/Name/**` folder excludes the selection supersedes, and preserves
hand-written (non-folder) excludes. `--include ""` documents nothing for that repo.
`folders` reports per repo:

```json
{
  "repo": "sql",
  "path": "../sql-repo",
  "exists": true,
  "mode": "allowlist",
  "include": ["procs/**/*.sql", "tables/**/*.sql"],
  "folders": [{"name": "procs", "documented": true}, {"name": "archive", "documented": false}],
  "custom_excludes": [],
  "custom_includes": []
}
```

`mode` is `"allowlist"` when the include list contains folder-scoped globs (a folder is
documented iff it has scoped globs), else `"legacy"` (a folder is documented iff no
`**/Name/**` exclude matches it). `custom_includes` are include globs that aren't folder
toggles (global `**/` patterns and globs scoped to folders not on disk).

**Schema allowlist:** the config key `include_schemas` (list of strings, top level) —
when non-empty, ONLY those schemas are documented; empty = no restriction.
Matching is case-insensitive on the full multi-part schema or its final segment,
with one tightening: a cross-database **stub** (no `source_file`, e.g. a
three-part `[qe_lh].[bronze].t` read target that was never crawled) survives
only when its FULL multi-part schema (`qe_lh.bronze`) is listed — selecting the
local `bronze` never documents another database's schema. `ignore_schemas` and
the always-dropped system schemas (`sys`, `information_schema`, `tempdb`,
`guest`, `db_*`) still win. The setup wizard writes it as the union of the
schemas checked in its layer questions, so wizard-produced configs are strictly
opt-in. `config-set` accepts it like any other key.
| `coop-data-doc lineage-view` | Write the clickable lineage page as its own folder, marking edited objects and everything downstream (JSON summary on stdout) | `--changed` (repeatable), `--files`, `--baseline`, `--git`, `--out`, `--config` |
| `coop-data-doc lineage OBJECT` | Print one object's lineage from the built `graph.json` (JSON); `--column COL` traces one column back to its source columns through views, procs and triggers | `--depth`, `--column`, `--config` |
| `coop-data-doc show-config` | Print the current config as JSON (the `config-set` shape) | `--config` |
| `coop-data-doc config-set` | Apply a JSON patch to the config, non-interactively | `--from-json` (file or `-`), `--config` |
| `coop-data-doc resolve` | List ambiguous cross-repo links + candidates (JSON) | `--config` |
| `coop-data-doc resolve-apply` | Write link decisions to the cache (run `build` separately to apply them) | `--from-json` (file or `-`), `--config` |
| `coop-data-doc snapshot [SOURCE...]` | Read each `live_sources` dev database's catalog into its repo folder (the only database-connected command; see "Live dev database snapshot") | `--build`, `--if-older-than DAYS`, `--json`, `--config` |
| `coop-data-doc upgrade` | Check for a newer release and print the upgrade command (does **not** self-update) | — |
| `coop-data-doc help [CMD]` | Show help | — |

## Config File Discovery

`coop-data-doc` selects a config in this order:

1. `--config` argument (explicit)
2. A non-empty `COOP_DATA_DOC_CONFIG` environment value (authoritative)
3. `./coop-data-doc.yml` (current directory)
4. Walk up parent directories until found (like `git` finding `.git`)
5. If not found, exit 1 with a message suggesting `coop-data-doc init`

An environment-selected path is never replaced by upward discovery, even when it
is missing, a directory, unreadable, or invalid. Relative environment paths resolve
against the process current working directory. Unset and empty environment values
permit normal discovery. Read commands fail concisely; `config-set`, `setup`, and
`init` may create an authoritative missing target, while `show-config` reports one
with `exists: false`.

## Output Artifacts (Machine-Readable)

After a successful `build`/`update`, these files exist. `scan` is rendering-free:
it writes only `data-docs/graph.json` and `data-docs/diagnostics.json` (no
`manifest.json` and no Markdown pages).

**Output safety:** both output directories must be outside every configured
source root, with no ancestor/descendant overlap (resolved symlinks included).
Use sibling source and output folders. A strict scan failure preserves previously
published graph/diagnostics/pages. An incomplete directory crawl is fatal even
without `--strict` and stops before parsing or cache updates. Scan/build cache
writes are deferred until validation passes. File-level omissions (unreadable or
oversized files, symlink escapes, an object a live snapshot listed but could not
read: `snapshot_object_unread`) and semantic-model identity collisions also
reject publication in non-strict mode; a parse error inside a readable file stays
a diagnostic, marks `coverage.observed` as `degraded`, and fails only `--strict`
and `check`. Successful
selected-scope builds retain committed mapping answers whose target is absent;
absence from a selected scope does not prove estate deletion.

**Authored intent:** a unique SQL table identity with unchanged schema, name, source repository and
source file carries its Business Intent when a layer change moves its ID/page.
Unmatched authored intent pages are retained with a warning for reconciliation;
they are not current graph members. Scope changes and uncertain identities never
justify deleting their human text. General scope-qualified ID migration remains
pending.

### Scoped coverage and evidence

Optional `coverage` declarations use source/repo keys (`sql`, `powerbi`, arbitrary
repo labels) or `layer:bronze` / `layer:silver` / `layer:gold`:

```yaml
coverage:
  powerbi: {state: complete, scope: "client PBIP sources"}
  sql: {state: partial, scope: "available mart scripts"}
  layer:bronze: {state: unknown, scope: "not supplied"}
```

States are `complete`, `partial`, `missing`, `external`, or `unknown`; omitted
means unknown. Complete always describes the declared, selected scope, never a
verified whole client estate. Source availability, selected globs and schema
filters are separate observed evidence in graph/manifest `coverage`. SQL-less
and discovery configs remain valid. The existing wizard asks source completeness
and retains layer declarations on reruns; `config-set` accepts this shape.

`lineage` includes an `evidence` object and metadata/source provenance on its
object/neighbors. Agents must inspect this evidence before interpreting empty
upstream/downstream arrays. It also carries `loaded_by`: the Power BI tables
whose partition source names the queried object (exact `schema.object`, or any
schema for a bare name), each with the `source` string the model names and
`linked` (`true` when the graph holds the resolved feeds edge; `false` when the
SQL object is undocumented or unresolved and only the name connects them). When
the object matches no node at all but a model loads it, `lineage` answers with
`object: null`, `undocumented_source: true`, `loaded_by` and the same tables as
`downstream` (exit 0) instead of "no object matching": a SQL-less or partial
estate still tells the agent which model tables a database view feeds. The
ambiguous answer lists `loaded_by` too. `impact --evidence` returns schema-version 2 with
`impacts`, current `evidence`, and `baseline_evidence`. The default legacy impact
map is retained for existing consumers: it contains observed edges only and does
not assert zero estate impact. Prefer `--evidence` for decisions.

### `data-docs/manifest.json`

The entire lineage graph in one JSON file. **Preferred entry point for agents.**
Written by `build`/`update` only (the render step); `scan` does not produce it —
read `graph.json` after a `scan`.

Shape:
```json
{
  "nodes": {
    "view:sales.dim_customer": {
      "node_type": "view",
      "schema_name": "sales",
      "name": "dim_customer",
      "source_file": "views/sales/dim_customer.sql",
      "columns": [...],
      "metadata": {...}
    }
  },
  "edges": [
    {"source_id": "...", "target_id": "...", "edge_type": "feeds", "evidence": "..."}
  ]
}
```

### `data-docs/graph.json`

Byte-identical copy of `manifest.json` (written by every pipeline run). Read `manifest.json`.

### `data-docs/index.md`

Object counts and unresolved items. Human-readable but machine-parseable.

### `data-docs/<type>/<slug>.md`

One page per object. **Read the `path` field in front-matter** to locate; do not compute filenames.

### `data-docs-site/index.html`

Human-facing HTML portal. Works over `file://` with no network.

### `data-docs/lineage.md`, `data-docs-site/lineage-view/index.html`

The portal's **Lineage** page: the whole graph as a clickable screen (click an object for
its upstream and downstream). `lineage.md` is a fixed wrapper page written by every
`build`/`update`; the screen itself is the self-contained folder `lineage-view/`
(`index.html` plus `assets/`), written with the HTML site only (not under `--skip-html`),
first into the docs folder and copied from there into the site. It is for people: agents
read `manifest.json`. Links are drawn in data-flow direction. The page embeds its data as
JSON in `<script type="application/json" id="coopLineageData">`: the screen's `layers`,
`nodes` (`id` is the node id) and `edges` (`from` upstream, `to` downstream), plus

- `untraced`: `[{"id": "<node id>", "why": ["<reason>", ...]}]` for every object whose
  lineage the docs know is incomplete: it carries `unresolved`, `skipped`,
  `partition_source_unresolved`, `dynamic_sql_untraced`, `pbix_model_opaque`,
  `declared_model_unresolved`, `unresolved_bindings`, `unmatched_dax_refs`,
  `cache_review_required`, `cache_source_unverified`, `parse_quality: "regex_fallback"`
  or a fuzzy source match; or an edge names an id that is not a node; or an error- or
  warning-severity diagnostic names its source file (every object a file defines is
  flagged; info-severity diagnostics flag nothing) or its id (an unresolved reference;
  for one source of a model table loaded from several the id is followed by
  `#<schema.object>`, and the table is still the one flagged).
- `unattached`: the error and warning diagnostics whose file is no object's source file.

Both are shown on the page (a question mark on the object, and lists under the graph). No
edge is ever added for them.

### `.lineage-cache.json`

Mapping answers from interactive runs. **Commit this file.** It makes subsequent runs fully automatic.

### `.coop-data-doc-parse-cache.json`

Incremental per-file SQL parse cache (content-hashed): unchanged SQL files are replayed
instead of re-parsed on the next build. **Do NOT commit this file** — it is *derivable*
(a cold rebuild reproduces it). The tool does not ignore it for you: add
`.coop-data-doc-parse-cache.json` to the docs repo's `.gitignore` (this source repo's own
`.gitignore` already lists it). It is transparent (a warm build is
byte-identical to a cold one) and self-healing (a corrupt/stale cache degrades to a cold
parse with a `parse_cache_invalid` warning, which is a warning, never a CI failure). A
full scan rewrites it with only the keys that scan hit or stored, so an edit or a tool
upgrade does not leave the previous key behind; a run that did not crawl every configured
repo (the setup wizard's dry run, when a saved repo is not on disk) leaves the other
repos' entries in place. Pass
`--no-parse-cache` to `scan`/`build`/`update`/`check` to bypass it.

## Retired: review findings composition

`--reviews` and composing coop-sql-review / coop-dax-review reports into the
portal were removed with those tools. A config that still has a `reviews:`
list loads and builds; it only gets one `reviews_retired` warning (never a
gate), and `setup` / `config-set` drop the key when they rewrite the file. The
next build deletes a `findings.md` left by an older build.

## Catalog Dependency Check (`catalog_dependencies`)

The config key `catalog_dependencies` (list of paths, relative to the config file)
names the database's own dependency lists: `Dependencies.json` from
coop-sql-source-control's `sqlsc dependencies` (version 1; what each view, proc,
function and trigger references per `sys.sql_expression_dependencies`). After
linking, every listed reference whose two objects the graph does not connect
(either direction, any edge type) becomes a `catalog_dependency_unparsed` warning on
the referencing object's file; an unusable file becomes
`catalog_dependencies_unreadable`. Both are advisory warnings: no exit code or gate
changes. The check **never adds an edge** (the list has no read/write direction).
Skipped: referencing objects not in the graph, referenced objects in ignored or
not-included schemas, sequences, `#temp` tables and table variables. Neither the
list nor the parser sees inside dynamic SQL.

## Live dev database snapshot (`live_sources`, `snapshot`)

For an estate whose SQL is not in a repo. The config names a development database
and the repo folder that receives its definitions:

```yaml
repos:
  warehouse: {path: ./live/warehouse, include: ["**/*.sql"]}
live_sources:
  dev_warehouse:
    server: <host>
    database: <name>
    repo: warehouse      # a key under repos; one repo per live source
    environment: dev     # required: any other value is refused before connecting
    # auth: entra (default, the machine's `az login`) | windows;  tenant_id: optional
```

`coop-data-doc snapshot` is the **only** command that opens a database connection;
`scan` / `build` / `check` / `lineage` read the written files and never connect. It
needs the optional `live` extra (`pyodbc`, `azure-identity`) and the ODBC Driver 18.
With `pyodbc` alone (no `azure-identity`) the Entra token comes from the signed-in
Azure CLI (`az account get-access-token`); it is never printed or logged.

- **Reads** (SELECT on catalog views, `ApplicationIntent=ReadOnly`, no data rows):
  `sys.objects`, `sys.sql_modules`, `sys.columns`, `sys.sql_expression_dependencies`.
  Left out: the `sys`, `INFORMATION_SCHEMA`, `queryinsights`, `_rsc` and `sqlsc` schemas.
- **Writes**, in the repo folder: `Tables/`, `Views/`, `Stored Procedures/`,
  `Functions/`, `Triggers/` with one `<schema>.<name>.sql` each (modules as stored;
  a table as a plain `CREATE TABLE` of its columns), `Dependencies.json` (the
  `sqlsc dependencies` shape, picked up without a `catalog_dependencies` entry) and
  `.coop-data-doc-snapshot.json` (the manifest: `taken_at`, `generation`, counts,
  `unread`, `renamed`, `files`). `generation` is a number every write of the manifest
  gets for itself and that only grows within a folder; `taken_at` is to the second.
- **The docs show the day of the read.** A live source's repo carries
  `live_snapshot: "YYYY-MM-DD"` (UTC day of the manifest's `taken_at`) under
  `coverage.sources.<repo>` in `graph.json` / `manifest.json`, and the index page's
  coverage table says "read from the dev database on YYYY-MM-DD". The day only, so a
  second read on one day leaves the docs byte-identical. No readable manifest: no date.
  The date and the `unread` list a run reports come from one read of the manifest, so
  they are always the same snapshot's.
- **All or nothing:** the whole catalog is read before any file is written; a failed
  read leaves the previous snapshot untouched. Only files named in the previous
  manifest are deleted. A folder holding anything a snapshot did not write is refused.
- `--if-older-than DAYS` skips a source whose `taken_at` is younger, without
  connecting (`skipped: true`). `--build` runs a non-interactive `build` when at
  least one snapshot was taken.
- **Exit codes:** `0` done (also when skipped); `1` not configured, not a dev
  source, the extra or driver missing, sign-in or connection failed, or the folder
  refused. Warnings never change the snapshot's exit code; with `--build` the build's
  own exit code follows (2 when it is rejected, as for an `unread` object above).

**Two live sources (a Warehouse and a Lakehouse).** A three-part reference
`<database>.<schema>.<name>` joins the object the live source for that database
documents, when exactly one live source names the database and the object's file is
in that source's repo and in no other live source's repo. Otherwise it stays a
definition-less placeholder (never guess lineage). Objects are identified by
`schema.name` without the database, so the same `schema.name` in two live sources
is one object in the docs: that is reported as `live_source_name_collision`, and a
reference to it as `cross_database_ambiguous`. Both are advisory warnings.

`--json` prints, on stdout:

```json
{"command": "snapshot", "sources": [{
  "source": "dev_warehouse", "path": "/abs/live/warehouse", "skipped": false,
  "taken_at": "2026-11-24T06:00:00Z",
  "counts": {"procedure": 12, "table": 40, "view": 31},
  "written": 3, "removed": 1,
  "unread": [{"schema": "dbo", "name": "v_secret", "type": "view", "why": "no definition visible"}],
  "renamed": [{"schema": "dbo", "name": "v_new", "type": "view", "declared": "v_old"}],
  "dependencies": 118, "dependencies_error": null
}]}
```

`unread` objects are absent from the docs (this sign-in lacks `VIEW DEFINITION`, the
module is encrypted, or two names differ only by case). The database still lists
them, so they are an omission and not a deletion: while the manifest names one the
config documents, every later `scan` / `build` / `check` (a separate run included)
reports it as `snapshot_object_unread` (error severity) on the file it would be in,
coverage is `observed: degraded` with the entries under
`coverage.sources.<repo>.live_snapshot_unread`, and publication is rejected with exit 2,
so the previously published docs stay. It clears when a later snapshot reads the
object, or when the object is left out of what is documented (the `exclude` or
folder selection of every repo that reads its file, which can be a second repo over
the same folder; `ignore_schemas`; `include_schemas`). An object dropped from the
database is not listed at all: its file is removed and the docs drop it as a
deletion. A manifest that is there but cannot be opened (permission denied, a
locked file), is not UTF-8 text, or is not a JSON object (empty, truncated) leaves
that list unknown, so it is reported as `file_unreadable` on
`.coop-data-doc-snapshot.json` and rejects publication the same way. A UTF-8
byte-order mark on the manifest is read past. A run reads the
files and that list from one snapshot: when a snapshot rewrites the manifest while a
`scan` / `build` / `check` is crawling (it started or finished in between), that run is
rejected with `crawl_incomplete` on `.coop-data-doc-snapshot.json` (exit 2, the published
docs stay); run it again. The manifest's `generation` is what is compared across the
crawl, so a second snapshot within the same second, whose manifest is otherwise the
same text, is still a different one (a manifest from a version that wrote no
`generation` is compared by its text). A snapshot that stopped part way (its last write failed, it
was killed) leaves the manifest it starts with, which has `"taken_at": null` and no
`unread` list, and may already have removed files: every later `scan` / `build` /
`check` is rejected the same way (`crawl_incomplete`) until a `snapshot` finishes.
With several live sources, one source's manifest being rejected this way does not hide
what another source's finished snapshot could not read: that run lists both the
`crawl_incomplete` and each `snapshot_object_unread`.
`renamed` modules are
documented under the old name their stored `CREATE` still declares; nothing is
rewritten (never guess lineage). `dependencies: null` means the platform did not list
its dependencies and the lineage is not cross-checked. A snapshot sees what a repo
would: not notebooks, pipelines, dataflows or shortcuts, and not inside dynamic SQL.

## sqlsc File Names (`sqlsc_declaration_mismatch`)

In a repo kept by coop-sql-source-control (a `sqlsc.yml` at, above, or up to three
levels below a configured repo path names the scripts folder), each object file under
`Tables/`, `Views/`, `Stored Procedures/`, `Functions/` or `Triggers/` is named
`<schema>.<name>.sql` (`%XX` escapes) after the database's name for it. When the
objects a file defines do not include that name (a module renamed with `sp_rename`
keeps its old `CREATE`), the file gets an advisory `sqlsc_declaration_mismatch`
warning. Nodes are never renamed or redirected from the file name (never guess
lineage); no exit code or gate changes. Outside an sqlsc repo file names are not read.

## Page Front-Matter Contract

Every generated `.md` page starts with strict YAML:

```yaml
---
id: "view:sales.dim_customer"
type: "view"
name: "dim_customer"
schema: "sales"
layer: "gold"
source_file: "views/sales/dim_customer.sql"
path: "view/sales-dim_customer-<hash>.md"
upstream_inputs:
  - "gold_table:dbo.fact_sales"
downstream_dependents:
  - "pbi_table:sales.dim_customer"
tags:
  - "sales"
---
```

**Rules:**
- `id` format: `"<type>:<schema>.<name>"` (schema omitted for schema-less objects)
- `path` is the source of truth for file location. Do not compute it.
- `upstream_inputs` and `downstream_dependents` are already flow-normalized (data-flow direction).
- Empty `upstream_inputs` does **not** mean "verified no sources" — check `metadata` in `manifest.json`.

## Trust Markers (in `manifest.json` nodes)

| Marker | Meaning |
|--------|---------|
| `parse_quality: "regex_fallback"` | Lineage from pattern-matching, not full parse. Verify before high-stakes use. |
| `dynamic_sql_untraced: true` | Proc builds SQL in strings; some reads/writes knowingly missing. |
| `unresolved: true` | Human hasn't mapped this source yet. |
| `skipped: true` | Human chose "skip for now". |
| `cache_review_required` | `{cache_key: signature}`: a pre-1.3.0 decision whose source changed; stays until a human re-answers it (`resolve` → `resolve-apply`). |
| `external_source: true` | Deliberately outside these repos. |
| `columns_unresolved: true` | Column list couldn't be derived (e.g. `SELECT *`). |
| `pbix_model_opaque: true` | `.pbix` model couldn't be extracted. |
| `dax_refs_heuristic: true` | Present on **every** measure and calculated table. Check `unmatched_dax_refs` for discriminating signal. |
| `object_kind` (stored_proc, view) | What a SQL module really is when it shares a node type: `trigger`, `scalar_function`, `table_function` (multi-statement TVF) on `stored_proc` nodes; `inline_tvf` on `view` nodes. A DML trigger `reads` the table it is `ON`. |
| `partition_calculated: true` (pbi_table) | A DAX calculated table: upstream comes from heuristic `references` edges extracted from its expression (`calculated_dax`). |
| `measure_table: true` (pbi_table) | A measure/calculation "home" table: hosts measures, has no visible data columns. |
| `declared_model` (report) | The model a report's `definition.pbir` authoritatively binds it to; `declared_model_unresolved: true` when that model isn't in the repos. |

## Traversal Rules

From `manifest.json` edges (authoring direction → data-flow direction):

| `edge_type` | Data flows |
|-------------|------------|
| `reads`, `references`, `visualizes` | **target → source** |
| `writes`, `feeds`, `defines` | **source → target** |

Front-matter `upstream_inputs`/`downstream_dependents` are already flow-normalized — prefer them when reading pages.

> **Reports are collapsed.** The final graph has one node per report (no
> `report_page`/`visual` nodes): a report is downstream of its model(s) via
> `feeds`, and references measures/tables via `report → … visualizes` edges.

## Common Agent Tasks

### "What breaks if I change X?"

```python
# Read manifest.json
# Find node for X by id
# Follow downstream_dependents transitively
```

### "Where does this number come from?"

```python
# Read measure page → upstream_inputs → follow to SQL sources
# DAX is on the measure page under "## DAX"
```

### "Build docs in CI"

```bash
coop-data-doc build --non-interactive --strict
# Exit 0 = success, 2 = problems (unresolved refs or risky parses)
```

### "Check docs freshness"

```bash
coop-data-doc check
# Exit 0 = up to date, 1 = stale, 2 = problems
```

## Determinism Guarantee

Same inputs + same cache → **byte-identical output**. This is CI-enforced via `tests/test_determinism.py`. Agents can rely on:

- Sorted iteration everywhere
- No timestamps or randomness in output
- `newline="\n"` on all generated files
- The incremental parse cache is **transparent**: a warm-cache build is byte-identical to a cold (`--no-parse-cache`) build — the same test suite proves warm == cold.
- Parallel SQL parsing (`--jobs N`) is **transparent** too: each file is parsed in an isolated worker but the per-file contributions are merged back in sorted file order, so `--jobs N` (any N) is byte-identical to `--jobs 1` and to a cold serial build, warm or cold. Only the SQL parsers fan out (all cross-file passes stay serial). The worker is a module-level, spawn-safe function (works on Windows spawn), a failing worker degrades that one file to a `parse_worker_error` diagnostic without aborting the build, and a pool that can't start falls back to serial. Pin the default without the flag via `COOP_DATA_DOC_JOBS`.

## Non-Interactive Mode

`--non-interactive` is the agent's friend. It:
- Never prompts for input
- Treats unresolved items as warnings (not blocking)
- Still writes `.lineage-cache.json` for any fuzzy-auto matches
- Returns exit code 0 if the pipeline completes, even with unresolved items

Use `--strict` to make unresolved items fatal (exit 2).

## Environment Variables

| Variable | Effect |
|----------|--------|
| `COOP_DATA_DOC_CONFIG` | Default config file path (overrides `./coop-data-doc.yml`) |
| `COOP_DATA_DOC_JOBS` | Default SQL-parse worker count when `--jobs` is omitted (capped at 8, floored at 1; a non-integer is ignored). An explicit `--jobs N` always wins. Set `1` for pool-free, fully in-process runs. |
| `COOP_DATA_DOC_ACCESS_TOKEN` | An Entra ID access token for `https://database.windows.net/` that `snapshot` uses instead of signing in (for a caller that already holds one, such as coop). Never printed, logged or written. Nothing else reads it. |
| `COOP_DATA_DOC_CONNECT_TIMEOUT` | Seconds `snapshot` waits for a database sign-in in all, over two tries (default 90, minimum 5). Nothing else reads it. |
| `COOP_DATA_DOC_DISCOVERY_ROOTS` | Fence for upward config discovery: `os.pathsep`-separated directories; only folders at or below one of them are searched for `coop-data-doc.yml`. Set it in a test suite, CI job or review sandbox so a run inside a disposable folder can never pick up a config above it and scan a real estate. `--config` and `COOP_DATA_DOC_CONFIG` are unaffected. The test suite's `conftest.py` sets it for every test. |

## Python API (Advanced)

```python
from coop_data_doc.config import Config
from coop_data_doc.cli import run_pipeline

config = Config.load("coop-data-doc.yml")
graph, result, warnings = run_pipeline(config, interactive=False)
# graph.nodes, graph.edges, result.resolved, result.unresolved
```

## Working the backlog (agents)

This repo's work queue is its GitHub issues labeled **`agent:ready`**:
`gh issue list --label agent:ready --state open`. Each issue is self-contained
(Context / Problem / Proposed fix / Acceptance criteria). Rules of engagement:

- Read this file fully first; take ONE issue at a time (oldest first unless one
  blocks another).
- Implement to the acceptance criteria; run the full test suite + lint before
  every commit; commit with `Fixes #N` so the issue closes on push.
- Never push tags, release, or bump versions — Aaron releases (see the release
  rules above).
- An open issue WITHOUT the `agent:ready` label is waiting on a human decision —
  leave it alone.
