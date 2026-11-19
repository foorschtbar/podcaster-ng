// Settings tabs: all sections stay in one form (one Save); the tabs only show one at a time.
// Without JavaScript every section is simply shown below the other.
(function () {
  var form = document.getElementById("settings-form");
  if (!form) return;
  var tabs = Array.prototype.slice.call(form.querySelectorAll("[data-tab]"));
  var panels = Array.prototype.slice.call(form.querySelectorAll("[data-panel]"));
  var save = document.getElementById("settings-save");
  function show(id) {
    if (!panels.some(function (p) { return p.getAttribute("data-panel") === id; })) id = panels[0].getAttribute("data-panel");
    panels.forEach(function (p) { p.hidden = p.getAttribute("data-panel") !== id; });
    tabs.forEach(function (t) { t.setAttribute("aria-current", t.getAttribute("data-tab") === id ? "true" : "false"); t.setAttribute("aria-selected", t.getAttribute("data-tab") === id ? "true" : "false"); });
    if (save) save.hidden = id === "import";
  }
  function initial() {
    var hash = location.hash.replace("#tab-", "").replace("#", "");
    if (hash) return hash;
    if (form.getAttribute("data-start")) return form.getAttribute("data-start");
    var bad = form.querySelector("[aria-invalid=true]");
    return bad ? bad.closest("[data-panel]").getAttribute("data-panel") : "";
  }
  tabs.forEach(function (t) {
    t.addEventListener("click", function (ev) { ev.preventDefault(); show(t.getAttribute("data-tab")); history.replaceState(null, "", "#tab-" + t.getAttribute("data-tab")); });
  });
  // a field with an error must be visible when the browser validates on submit
  form.addEventListener("invalid", function (ev) { var p = ev.target.closest("[data-panel]"); if (p) show(p.getAttribute("data-panel")); }, true);
  show(initial());
})();
