(() => {
  "use strict";
  const root = document.documentElement;
  root.classList.add("js");
  try {
    if (localStorage.getItem("13flow-theme") === "dark") root.dataset.theme = "dark";
  } catch { /* Storage is optional. */ }

  function setupFinder(dialog) {
    const fr = root.lang === "fr";
    const field = dialog.querySelector("input");
    const list = dialog.querySelector(".find-matches");
    const status = dialog.querySelector(".find-status");
    let funds, loading;

    function result(path, label, detail) {
      const link = document.createElement("a");
      const small = document.createElement("small");
      link.href = path;
      link.textContent = label;
      small.textContent = detail;
      link.append(small);
      list.append(link);
    }

    function render() {
      const query = field.value.trim().toLowerCase();
      const ticker = query.toUpperCase();
      list.replaceChildren();
      if (funds) {
        const matches = funds.filter(f => [f.label, f.manager, f.cik].some(
          value => String(value || "").toLowerCase().includes(query)));
        status.textContent = query ? (fr ? "Résultats" : "Results") : (fr ? "Fonds suivis" : "Tracked funds");
        for (const fund of matches.slice(0, 7)) {
          result("/funds/" + fund.cik, fund.label, fund.manager || fund.cik);
        }
      } else {
        status.textContent = loading ? (fr ? "Chargement…" : "Loading…") :
          (fr ? "Liste des fonds indisponible." : "Fund list unavailable.");
      }
      if (/^[A-Z0-9.\-]{1,12}$/.test(ticker) && /[A-Z0-9]/.test(ticker)) {
        result("/stocks/" + ticker, ticker, fr ? "Chercher parmi les titres →" : "Look up stock →");
      }
      if (funds && !list.childElementCount) {
        status.textContent = fr ? "Aucun résultat" : "No results";
      }
    }

    async function open() {
      if (dialog.open) return;
      dialog.showModal();
      field.select();
      if (funds || loading) return;
      loading = true;
      render();
      try {
        const response = await fetch("/api/funds");
        if (response.ok) funds = (await response.json()).filter(f => /^\d+$/.test(f.cik));
      } catch { /* Keep ticker lookup available. */ }
      loading = false;
      render();
    }

    document.querySelector(".search-trigger").addEventListener("click", open);
    document.addEventListener("keydown", event => {
      if (event.key !== "/" || event.ctrlKey || event.altKey || event.metaKey ||
          event.target.closest("input,textarea,select,[contenteditable]") || dialog.open) return;
      event.preventDefault();
      open();
    });
    dialog.querySelector("button").addEventListener("click", () => dialog.close());
    dialog.addEventListener("click", event => {
      if (event.target === dialog) dialog.close();
    });
    field.addEventListener("input", render);
    dialog.addEventListener("keydown", event => {
      if (event.key === "Enter" && event.target === field) list.firstElementChild?.click();
      if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
      event.preventDefault();
      const items = [field, ...list.children];
      const index = items.indexOf(document.activeElement);
      items[(index + (event.key === "ArrowDown" ? 1 : -1) + items.length) % items.length].focus();
    });
  }

  function setupDirectory(container) {
    const filter = container.querySelector("input");
    if (!filter) return;
    const sort = container.querySelector("select");
    const body = container.querySelector("tbody");
    const rows = [...body.rows].map(row => ({row, text: row.dataset.search.toLowerCase()}));
    const count = container.querySelector("output");
    const empty = container.querySelector(".no-data");
    const more = container.querySelector(".more-rows");
    let limit = 50;
    function refresh(reset = true) {
      if (reset) limit = 50;
      const query = filter.value.trim().toLowerCase();
      let total = 0;
      for (const {row, text} of rows) {
        const match = text.includes(query);
        const hidden = !match || total >= limit;
        if (row.hidden !== hidden) row.hidden = hidden;
        if (match) total++;
      }
      count.textContent = Math.min(total,limit) + " / " + total.toLocaleString("en-US");
      empty.hidden = total !== 0;
      more.hidden = limit >= total;
      more.textContent = "Show " + Math.min(50, Math.max(0, total-limit)) + " more";
    }
    more.addEventListener("click", () => {
      const start = limit;
      limit += 50;
      refresh(false);
      body.querySelectorAll("tr:not([hidden])")[start]?.querySelector("a")?.focus({preventScroll:true});
    });
    filter.addEventListener("input", () => refresh());
    sort?.addEventListener("change", () => {
      const key = sort.value;
      rows.sort((a, b) => key === "name" ? a.text.localeCompare(b.text) :
        Number(b.row.dataset[key]) - Number(a.row.dataset[key]));
      body.replaceChildren(...rows.map(item => item.row));
      refresh();
    });
    refresh();
  }

  document.addEventListener("DOMContentLoaded", () => {
    const theme = document.querySelector(".theme");
    theme?.setAttribute("aria-pressed", String(root.dataset.theme === "dark"));
    theme?.addEventListener("click", () => {
      const dark = root.dataset.theme !== "dark";
      root.dataset.theme = dark ? "dark" : "light";
      theme.setAttribute("aria-pressed", String(dark));
      try { localStorage.setItem("13flow-theme", root.dataset.theme); } catch { /* Optional. */ }
    });

    const menu = document.querySelector(".menu");
    const links = document.getElementById("primary-links");
    function toggle(open) {
      links.classList.toggle("open", open);
      menu.setAttribute("aria-expanded", String(open));
    }
    menu?.addEventListener("click", () => toggle(!links.classList.contains("open")));
    document.addEventListener("click", event => {
      if (menu && !menu.contains(event.target)) toggle(false);
    });
    document.addEventListener("keydown", event => {
      if (event.key === "Escape" && links?.classList.contains("open")) {
        toggle(false);
        menu.focus();
      }
    });
    const more = document.querySelector(".recent .more");
    if (more) {
      const list = document.getElementById("filing-list");
      const label = more.textContent;
      more.hidden = list.childElementCount <= 6;
      more.addEventListener("click", () => {
        const expanded = list.classList.toggle("expanded");
        more.setAttribute("aria-expanded", String(expanded));
        more.textContent = expanded ? more.dataset.open : label;
      });
    }
    const finder = document.getElementById("finder");
    if (finder) setupFinder(finder);
    document.querySelectorAll(".directory").forEach(setupDirectory);
  });
})();
