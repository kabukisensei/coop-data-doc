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
