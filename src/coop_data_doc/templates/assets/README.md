# Vendored third-party assets

Shipped inside the wheel so generated sites work fully offline (`file://`,
no CDN). Material for MkDocs falls back to unpkg.com for this when it isn't
provided locally.

| File | Version | Source | License |
| --- | --- | --- | --- |
| `iframe-worker-shim.js` | 1.0.4 | https://unpkg.com/iframe-worker@1.0.4/shim/index.js | MIT |
| `lineage/lineage_widget.js` | commit d698606 | https://github.com/djrien-ai/pbi-doc-generator (`lineage_widget.js`, unchanged) | MIT |
| `lineage/lineage_widget.css` | commit d698606 | https://github.com/djrien-ai/pbi-doc-generator (`portal.css`, cut down to the lineage screen's rules) | MIT |

To update: download the new pinned version, update this table, and bump
the package version.

The lineage screen's licence and copyright notice is
`lineage/LICENSE-pbi-doc-generator.txt`. It is copied next to the screen's
files in every generated site and `lineage-view` folder, so keep it with
them. `tests/test_lineage_assets.py` pins `lineage_widget.js` to the upstream
bytes: when updating it, update the hash there too. `.gitattributes` keeps
the folder's line endings LF on every OS.

## First-party assets

| File | Purpose |
| --- | --- |
| `custom.css` | Site styling tweaks (nav, relationship-grid gridlines, collapsible trees). |
| `doc-tree.js` | Dependency-free collapsible "Upstream lineage" trees (each branch starts collapsed; click ▸/▾ to drill down). Degrades to the full Markdown list with no JS. |
| `lineage/lineage-view.js` | What the Lineage page adds around the vendored screen without changing it: the "not fully traced" mark on its cards, the buttons in the lists under the graph, the light/dark theme. |
| `lineage/lineage-view.css` | The Lineage page around the vendored screen: the opening note, the lists, the marks. |
| `javascripts/lineage-frame.js` | Portal side of the Lineage page: tells the framed screen which colour scheme the reader picked. |
| `nav-collapse.js` | Dependency-free desktop toggle to collapse the left navigation sidebar and hand its width to the content column (wide relationship grids benefit). Choice persists per browser via localStorage; degrades gracefully with no JS. |
| `brand/logo.png` | Default Cooptimize logo, used when `branding.logo` is unset in the config. |
| `brand/favicon.png` | Default Cooptimize favicon, used when `branding.favicon` (and `branding.logo`) are unset in the config. |
