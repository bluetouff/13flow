(() => {
  "use strict";
  const root = document.documentElement;
  root.classList.add("js");
  const isComposing = event => event.isComposing || event.keyCode === 229;

  function setupTheme(button) {
    const meta = document.querySelector('meta[name="color-scheme"]');
    const system = matchMedia("(prefers-color-scheme: dark)");
    const key = "13flow-theme";
    const systemScheme = () => system.matches ? "dark" : "light";
    const renderedScheme = () => meta.content === "light dark" ? systemScheme() : meta.content;
    const sync = () => button.setAttribute("aria-pressed", String(renderedScheme() === "dark"));
    button.addEventListener("click", () => {
      const next = renderedScheme() === "dark" ? "light" : "dark";
      const followSystem = next === systemScheme();
      meta.content = followSystem ? "light dark" : next;
      try {
        if (followSystem) localStorage.removeItem(key);
        else localStorage.setItem(key, next);
      } catch { /* The change still works for this page. */ }
      sync();
    });
    system.addEventListener("change", sync);
    window.addEventListener("storage", event => {
      if (event.key !== key && event.key !== null) return;
      try {
        const saved = localStorage.getItem(key);
        meta.content = saved === "light" || saved === "dark" ? saved : "light dark";
      } catch { return; }
      sync();
    });
    sync();
  }

  function setupFinder(dialog) {
    const fr = root.lang === "fr";
    const field = dialog.querySelector("input");
    const list = dialog.querySelector(".find-matches");
    const status = dialog.querySelector(".find-status");
    const trigger = document.querySelector(".search-trigger");
    let funds, loading, invoker;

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

    async function open(from) {
      if (dialog.open) return;
      invoker = from instanceof HTMLElement && from !== document.body ? from : trigger;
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

    trigger.addEventListener("click", () => open(trigger));
    document.addEventListener("keydown", event => {
      if (!(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey ||
          event.key.toLowerCase() !== "k" || isComposing(event) || dialog.open ||
          event.defaultPrevented || event.target.closest?.("input,textarea,select,[contenteditable]")) return;
      event.preventDefault();
      open(document.activeElement);
    });
    dialog.addEventListener("close", () => {
      if (!dialog.open) invoker?.focus({ preventScroll: true });
    });
    if (!("closedBy" in HTMLDialogElement.prototype)) {
      // Older browsers only dismiss modals through Escape or the form button.
      dialog.addEventListener("click", event => {
        if (event.target !== dialog) return;
        const { left, right, top, bottom } = dialog.getBoundingClientRect();
        if (event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom) {
          dialog.close();
        }
      });
    }
    field.addEventListener("input", render);
    dialog.addEventListener("keydown", event => {
      if (isComposing(event)) return;
      if (event.key === "Enter" && event.target === field) {
        event.preventDefault();
        list.firstElementChild?.click();
      }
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
    const signals = container.classList.contains("signals-list");
    let limit = 50;
    function refresh(reset = true) {
      if (reset) limit = 50;
      const query = filter.value.trim().toLowerCase();
      let total = 0;
      const visible = [];
      for (const {row, text} of rows) {
        const match = text.includes(query);
        const hidden = !match || total >= limit;
        if (signals) {
          if (!hidden) visible.push(row);
        } else if (row.hidden !== hidden) row.hidden = hidden;
        if (match) total++;
      }
      if (signals) {
        body.replaceChildren(...visible);
        root.classList.remove("signals-pending");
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
      if (!signals) body.replaceChildren(...rows.map(item => item.row));
      refresh();
    });
    refresh();
  }

  function setupComparison(container) {
    // All comparison views share one server-rendered route. Keep the document
    // (and its scroll position) alive when only the query changes.
    let rendered = location.search;
    let pending;
    const sections = new Set(["#cockpit", "#gaps", "#moves", "#divergences", "#market-detection-title",
      "#evidence-intro", "#evidence-results", "#score-title", "#timeline", "#method", "#profiles",
      "#capital-links", "#capital-contracts", "#capital-companies", "#capital-exits", "#capital-listings"]);
    const isSection = hash => sections.has(hash) || /^#cik-\d{10}$/.test(hash)
      || /^#symbol-[A-Z0-9./-]{1,12}$/.test(hash);
    const rows = [".watch-levels", ".compare-tabs", ".gap-overview > .gap-head .compare-switch",
      ".gap-summary .compare-switch", ".gap-detail-title .compare-switch", ".evidence-table thead"];

    function position(url, row, top, savedY) {
      if (!url.hash) {
        window.scrollTo(0, savedY ?? 0);
        return;
      }
      if (!isSection(url.hash)) return;
      const control = row && container.querySelector(row);
      const target = control || document.getElementById(url.hash.slice(1)) ||
        container.querySelector(url.hash.startsWith("#cik-") ? "#profiles" : "#evidence-intro, #moves");
      if (!target || !container.contains(target)) return;
      if (target.id === "method") target.open = true;
      if (target.id === "capital-companies" || target.id === "capital-exits") {
        target.closest("details").open = true;
      }
      const header = document.querySelector(".site-header").getBoundingClientRect().bottom;
      const inset = Math.max(header, parseFloat(getComputedStyle(root).scrollPaddingTop) || 0);
      const focus = control?.querySelector("a[aria-current], th[aria-sort] a") || target;
      if (!focus.matches("a, [tabindex]")) focus.tabIndex = -1;
      focus.focus({preventScroll: true});
      const box = target.getBoundingClientRect();
      // Keep a visible control under the pointer. If the sort was clicked at
      // the bottom edge, bring the first result into view as well.
      const first = control?.matches("thead") && container.querySelector(".evidence-table tbody tr");
      const room = innerHeight - box.height - (first ? first.getBoundingClientRect().height : 0);
      const y = control && top >= header && top <= room ? top : inset;
      window.scrollBy(0, box.top - y);
    }

    async function navigate(url, link = null, restoring = false) {
      pending?.abort();
      const request = new AbortController();
      pending = request;
      const row = link && rows.find(selector => link.closest(selector));
      const top = row && link.closest(row).getBoundingClientRect().top;
      try {
        let next;
        if (url.search !== rendered) {
          container.setAttribute("aria-busy", "true");
          // Only adopt the escaped Jinja view from this exact route. Never
          // insert arbitrary response text or follow a redirect to another page.
          const response = await fetch(url.pathname + url.search, {
            mode: "same-origin", redirect: "error", signal: request.signal
          });
          if (!response.ok || response.headers.get("Content-Type")?.split(";")[0] !== "text/html") {
            throw new Error("Comparison unavailable");
          }
          const doc = new DOMParser().parseFromString(await response.text(), "text/html");
          if (request.signal.aborted) return;
          next = doc.querySelector("main#main > .trump-watch");
          if (doc.documentElement.lang !== root.lang || !next?.querySelector("#cockpit") ||
              !next.querySelector("[data-panel]") || !next.querySelector("#profiles") ||
              next.querySelector("script, style, link, base, meta, iframe, object, embed, form")) {
            throw new Error("Unexpected comparison view");
          }
        }
        if (!restoring && url.href !== location.href) {
          history.replaceState({...history.state, comparisonY: window.scrollY}, "");
          history.pushState(null, "", url);
        }
        if (next) {
          container.replaceChildren(...next.children);
          rendered = url.search;
          setupComparisonContent(container, navigate);
        }
        position(url, row, top, history.state?.comparisonY);
      } catch {
        if (request.signal.aborted) return;
        // The same URLs work as ordinary server links without enhancement.
        if (restoring || location.href === url.href) location.reload();
        else location.assign(url);
      } finally {
        if (pending === request) {
          pending = null;
          container.removeAttribute("aria-busy");
        }
      }
    }

    if (!window.fetch || !window.AbortController || !history.pushState) {
      setupComparisonContent(container, url => location.assign(url));
      return;
    }
    setupComparisonContent(container, navigate);
    history.scrollRestoration = "manual";
    container.addEventListener("click", event => {
      if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey ||
          event.shiftKey || event.altKey) return;
      const link = event.target.closest("a[href]");
      if (!link || link.target || link.hasAttribute("download") ||
          link.origin !== location.origin || link.pathname !== location.pathname ||
          !isSection(link.hash)) return;
      event.preventDefault();
      if (location.search === rendered && link.matches("[aria-current]") && (link.search === rendered || !rendered)) {
        pending?.abort();
        return;
      }
      navigate(new URL(link.href), link);
    });
    window.addEventListener("popstate", () => navigate(new URL(location.href), null, true));
    window.addEventListener("pagehide", () => pending?.abort());

    // A shared URL still arrives as a native fragment navigation. Reconcile
    // it once after layout, without pulling a reader back after interaction.
    const initial = new URL(location.href);
    if (isSection(initial.hash)) {
      const cancel = new AbortController();
      for (const type of ["pointerdown", "wheel", "keydown", "touchstart"]) {
        window.addEventListener(type, () => cancel.abort(), {once: true, passive: true, signal: cancel.signal});
      }
      window.addEventListener("pageshow", () => requestAnimationFrame(() => {
        if (!cancel.signal.aborted && initial.href === location.href) position(initial);
        cancel.abort();
      }), {once: true});
    }
  }

  function setupComparisonContent(container, navigate) {
    document.querySelectorAll(".langlinks a").forEach(link => {
      const url = new URL(link.href);
      url.search = location.search;
      link.href = url.href;
    });
    const method = container.querySelector("#method");
    if (location.hash === "#method") method.open = true;
    container.querySelectorAll('a[href="#method"]').forEach(link => {
      link.addEventListener("click", () => { method.open = true; });
    });
    container.querySelectorAll(".activity-filter select").forEach(select => {
      select.addEventListener("change", () => {
        const url = new URL(location.href);
        url.searchParams.delete("page");
        if (select.name === "fund") url.searchParams.delete("person");
        if (select.value) url.searchParams.set(select.name, select.value);
        else url.searchParams.delete(select.name);
        url.hash = "cockpit";
        navigate(url);
      });
    });
    const lookup = container.querySelector(".symbol-lookup");
    if (lookup) {
      const field = lookup.querySelector("input");
      function search() {
        const q = field.value.trim().toUpperCase();
        if (!/^[A-Z0-9./-]{0,12}$/.test(q)) {
          field.setCustomValidity(root.lang === "fr" ? "Symbole invalide" : "Invalid symbol");
          field.reportValidity();
          return;
        }
        const url = new URL(location.href);
        url.searchParams.delete("page");
        url.searchParams.delete("detail");
        if (q) url.searchParams.set("q", q);
        else url.searchParams.delete("q");
        url.hash = "moves";
        navigate(url);
      }
      lookup.querySelector("button").addEventListener("click", search);
      field.addEventListener("input", () => field.setCustomValidity(""));
      field.addEventListener("keydown", event => {
        if (event.key === "Enter" && !isComposing(event)) {
          event.preventDefault();
          search();
        }
      });
    }

    const profiles = container.querySelector("#profiles");
    const field = profiles.querySelector("input");
    const group = profiles.querySelector("select");
    if (!field || !group) return;
    const normalize = s => s.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase();
    const items = [...profiles.querySelectorAll("article")].map(el => [el, normalize(el.textContent)]);
    function filter() {
      const q = normalize(field.value.trim());
      let n = 0;
      for (const [el, text] of items) {
        el.hidden = (group.value !== "" && el.dataset.group !== group.value) || !text.includes(q);
        if (!el.hidden) n++;
      }
      profiles.querySelector("output").textContent = n + " / " + items.length;
      profiles.querySelector(".no-data").hidden = n !== 0;
    }
    group.addEventListener("change", filter);
    field.addEventListener("input", filter);
    filter();
  }

  document.addEventListener("DOMContentLoaded", () => {
    const theme = document.querySelector(".theme");
    if (theme) setupTheme(theme);

    const menu = document.querySelector(".mobile-nav");
    if (menu) {
      function dismissOutside(event) {
        if (menu.open && !menu.contains(event.target)) menu.open = false;
      }
      document.addEventListener("click", dismissOutside);
      document.addEventListener("focusin", dismissOutside);
      menu.addEventListener("keydown", event => {
        if (!menu.open || event.key !== "Escape") return;
        event.preventDefault();
        menu.open = false;
        menu.querySelector("summary").focus();
      });
    }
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
    if (finder && typeof finder.showModal === "function") setupFinder(finder);
    const activitySearch = document.querySelector(".ua-search");
    if (activitySearch) {
      const field = activitySearch.querySelector('input[type="search"]');
      const search = () => {
        const url = new URL(location.href);
        url.searchParams.delete("page");
        const query = field.value.trim();
        if (query) url.searchParams.set("q", query);
        else url.searchParams.delete("q");
        url.hash = "explore";
        location.assign(url.href);
      };
      activitySearch.querySelector("button").addEventListener("click", search);
      field.addEventListener("keydown", event => {
        if (event.key === "Enter" && !isComposing(event)) search();
      });
    }
    document.querySelectorAll(".directory").forEach(setupDirectory);
    document.querySelectorAll(".trump-watch").forEach(setupComparison);
  });
})();
