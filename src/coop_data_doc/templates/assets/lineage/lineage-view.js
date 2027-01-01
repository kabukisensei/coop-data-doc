/* coop-data-doc: what the Lineage page adds around the vendored screen
   (lineage_widget.js, which stays unchanged): the "edited", "affected" and
   "not fully traced" marks on cards, the buttons in the lists under the graph,
   and the light/dark theme.
   No dependencies; the page reads fine without it. */
(function () {
    "use strict";
    var root = document.documentElement;
    // shown inside the portal's Lineage page: that page already has the title
    if (window.self !== window.top) root.classList.add("lv-embedded");

    function setTheme(name) {
        if (name === "light" || name === "dark") root.setAttribute("data-theme", name);
    }
    // the portal page tells its frame which colour scheme the reader picked
    window.addEventListener("message", function (e) {
        if (e.source === window.parent && e.data && typeof e.data === "object") {
            setTheme(e.data.coopLineageTheme);
        }
    });
    var themeBtn = document.getElementById("lvTheme");
    if (themeBtn) {
        themeBtn.addEventListener("click", function () {
            setTheme(root.getAttribute("data-theme") === "dark" ? "light" : "dark");
        });
    }

    // a button under the graph puts the screen's focus on its object
    document.addEventListener("click", function (e) {
        var btn = e.target.closest("[data-lv-focus]");
        if (!btn || typeof window.PbiFocusLineage !== "function") return;
        window.PbiFocusLineage(btn.getAttribute("data-lv-focus"));
    });

    var dataEl = document.getElementById("coopLineageData");
    var app = document.querySelector(".lineage-app");
    if (!dataEl || !app) return;
    var data;
    try { data = JSON.parse(dataEl.textContent || "{}"); } catch (err) { return; }

    // Keep the column trace outside the widget: no synthetic object edges,
    // and choosing a column never changes the edited/affected sets.
    function setupColumns() {
        const panel = document.getElementById("lvColumns");
        const sql = new Map(Object.entries(data.sqlColumns || {}));
        if (!panel || !sql.size) return;
        const objects = document.getElementById("lvObject");
        const columns = document.getElementById("lvColumn");
        const trace = document.getElementById("lvTrace");
        const labels = new Map(data.nodes.map(n => [n.id, n.label]));
        const warnings = new Set(data.untraced.map(n => n.id));
        const own = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key);
        panel.hidden = false;
        for (const [id, node] of sql) objects.add(new Option(node.name + " · " + id.split(":")[0], id));

        function row(text, id) {
            const item = document.createElement("li");
            item.textContent = text;
            if (id) {
                const focus = document.createElement("button");
                focus.type = "button";
                focus.className = "lin-btn";
                focus.dataset.lvFocus = id;
                focus.textContent = "Show in graph";
                item.append(" ", focus);
            }
            trace.append(item);
        }

        function draw() {
            trace.replaceChildren();
            if (columns.disabled) {
                row("Unknown — no column list was recorded for this object.", objects.value);
                return;
            }
            const queue = [[objects.value, columns.value]];
            const seen = new Set();
            // A converging path is not necessarily a cycle. Show every incoming
            // mapping, but expand each (object, column) only once.
            for (let i = 0; i < queue.length; i++) {
                const [id, col] = queue[i];
                const node = sql.get(id);
                const name = node.name + "." + (own(node.columns, col) ? node.columns[col] : col);
                const key = JSON.stringify([id, col]);
                if (seen.has(key)) {
                    row(name + " — already visited (shared source or cycle).");
                    continue;
                }
                seen.add(key);
                if (node.partial) row(name + " — not fully traced. Check diagnostics.");
                if (!own(node.steps, col)) {
                    const declared = node.base && own(node.columns, col);
                    row(name + (declared ? " — declared table column; no recorded inputs." :
                        " — unknown upstream mapping."), id);
                    continue;
                }
                for (const link of node.steps[col]) {
                    if (queue.length + trace.childElementCount >= 1000) {
                        row("Trace truncated. Select a source object to continue.");
                        return;
                    }
                    let via = link.writer ? " via " + labels.get(link.writer) : "";
                    if (warnings.has(link.writer)) via += " (writer not fully traced)";
                    const source = sql.get(link.node);
                    const label = source ? source.name + "." + link.column : link.reference;
                    row(name + " ← " + label + via + (link.problem ? " — " + link.problem : ""), link.node);
                    if (source) queue.push([link.node, link.column]);
                }
            }
        }

        function choose() {
            columns.replaceChildren();
            const node = sql.get(objects.value);
            for (const [key, name] of Object.entries(node.columns)) columns.add(new Option(name, key));
            columns.disabled = !columns.length;
            if (columns.disabled) columns.add(new Option("Unknown", ""));
            draw();
        }
        objects.addEventListener("change", choose);
        columns.addEventListener("change", draw);
        if (sql.has(data.defaultFocus)) objects.value = data.defaultFocus;
        choose();
        app.addEventListener("click", function (event) {
            const target = event.target.closest("[data-id]");
            if (!target || !sql.has(target.dataset.id) || target.dataset.id === objects.value) return;
            objects.value = target.dataset.id;
            choose();
        }, true);
    }
    setupColumns();

    var marks = new Map();
    function mark(ids, cls) {
        (ids || []).forEach(function (id) {
            if (!marks.has(id)) marks.set(id, []);
            marks.get(id).push(cls);
        });
    }
    mark((data.untraced || []).map(function (u) { return u.id; }), "lv-untraced");
    var impact = data.impact || {};
    mark(impact.changed, "lv-edited");
    mark(impact.affected, "lv-affected");

    // The screen redraws its cards and lists from scratch on every click, so the
    // marks are put back after each redraw. Adding a class is not a child-list
    // change, so this does not call itself.
    function decorate() {
        app.querySelectorAll("[data-id]").forEach(function (el) {
            var classes = marks.get(el.getAttribute("data-id"));
            if (classes) classes.forEach(function (cls) { el.classList.add(cls); });
        });
    }
    new MutationObserver(decorate).observe(app, { childList: true, subtree: true });
    decorate();
})();
