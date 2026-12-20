/* Public Confluence view. Geometry uses the signed coordinates from the API.
   Do not jitter coincident points: they represent a selectable group. */
const signalView = (() => {
  "use strict";
  let windowDays = 90;
  const pageSize = 25;
  const groups = new Map([
    ["conviction", "Conviction"], ["institutional", "Institutional bid"],
    ["insider", "Insider conviction"], ["divergent", "Divergent"],
    ["distribution", "Distribution"], ["neutral", "Neutral"]
  ]);
  const number = n => Number.isFinite(n) ? n.toLocaleString("en-US") : "—";
  const score = n => Number.isFinite(n) ? n.toFixed(1) : "—";
  const usd = n => Number.isFinite(n) ? fmtUSD(n) : "—";

  function element(tag, name, value) {
    const node = document.createElement(tag);
    if (name) node.className = name;
    if (value != null) node.textContent = value;
    return node;
  }

  function svgNode(name, attrs, value) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", name);
    for (const [key, val] of Object.entries(attrs)) node.setAttribute(key, val);
    if (value != null) node.textContent = value;
    return node;
  }

  function showMetrics(root, k) {
    const items = [
      ["Signals", number(k.n_signals), number(k.n_conviction) + " in conviction"],
      ["Top signal", k.top_ticker || "—", "Score " + score(k.top_score) + " / 100"],
      ["C-suite clusters", number(k.n_csuite_clusters), "2+ buyers incl. an executive"],
      ["Insider purchases", usd(k.insider_buy_usd), "Last " + windowDays + " days · USD"]
    ];
    const slots = items.map(([title, value, caption]) => {
      const item = element("div", "stat");
      item.append(element("div", "l", title), element("div", "v", value), element("span", "meta", caption));
      return item;
    });
    root.querySelector("#cfl-kpis").replaceChildren(...slots);
  }

  function mapClusters(signals) {
    const points = new Map();
    for (const row of signals) {
      const {x, y} = row.signal;
      if (!Number.isFinite(x) || !Number.isFinite(y) || Math.abs(x) > 1 || Math.abs(y) > 1) continue;
      const key = x + ":" + y;
      if (!points.has(key)) points.set(key, {x, y, rows: []});
      points.get(key).rows.push(row);
    }
    return [...points.values()];
  }

  function drawMap(svg, clusters, choose, selected) {
    const tip = svg.nextElementSibling;
    tip.hidden = true;
    const compact = svg.clientWidth < 480;
    const width = Math.max(260, Math.round(svg.clientWidth));
    const height = compact ? 212 : 238;
    const cx = width / 2, cy = height / 2;
    svg.setAttribute("viewBox", [0, 0, width, height].join(" "));
    svg.replaceChildren();
    const label = (x,y,anchor,value) => svg.append(svgNode("text", {x,y,"text-anchor":anchor},value));
    const layer = svgNode("g", {"aria-hidden":"true"});
    svg.append(layer);
    for (let i=1; i<8; i++) {
      const x = width*i/8, y = height*i/8;
      layer.append(svgNode("path", {d:"M"+x+" 0V"+height+"M0 "+y+"H"+width, class:i===4?"axis":"gridline"}));
    }
    label(10,cy-8,"start","Funds trim");
    label(width-10,cy-8,"end","Funds add");
    label(cx,14,"middle","Net insider buyers");
    label(cx,height-6,"middle","Net insider sellers");

    const maxCount = Math.max(1,...clusters.map(c=>c.rows.length));
    const circles = [];
    function focusPoint(index) {
      circles.forEach((dot,i)=>dot.setAttribute("tabindex", i===index ? "0" : "-1"));
      circles[index].focus({preventScroll:true});
    }
    for (const cluster of clusters) {
      const first = cluster.rows[0].signal;
      const x = cx + cluster.x*(cx-18);
      const y = cy - cluster.y*(cy-24);
      const radius = 3.8 + (compact ? 8 : 13)*Math.sqrt((cluster.rows.length-1)/maxCount);
      const t = Math.max(0,Math.min(1,first.score/100));
      const color = [99,132,215].map((c,i)=>Math.round(c+([251,94,32][i]-c)*t));
      const title = cluster.rows.length===1 ? first.ticker : cluster.rows.length+" tickers · "+first.ticker+" leads";
      const tooltip = title+" · "+score(first.score);
      const index = circles.length;
      const dot = svgNode("circle", {
        cx:x, cy:y, r:radius, fill:"rgb("+color.join(",")+")",
        role:"button", "aria-label":tooltip, "aria-pressed":cluster===selected,
        tabindex:cluster===selected || (!selected && index===0) ? "0" : "-1"
      });
      const reveal = () => {
        tip.textContent = tooltip;
        tip.hidden = false;
        tip.style.left = Math.max(0, Math.min(x - tip.offsetWidth/2, width-tip.offsetWidth))+"px";
        tip.style.top = (y<45 ? y+radius+7 : y-radius-tip.offsetHeight-6)+"px";
      };
      dot.onmouseenter = dot.onfocus = reveal;
      dot.onmouseleave = dot.onblur = () => {tip.hidden=true;};
      dot.onclick = () => choose(cluster);
      dot.onkeydown = event => {
        const step = {ArrowLeft:-1, ArrowUp:-1, ArrowRight:1, ArrowDown:1}[event.key];
        if (step) focusPoint((index + step + circles.length)%circles.length);
        else if (event.key==="Enter" || event.key===" ") choose(cluster);
        else if (event.key==="Escape") tip.hidden=true;
        else return;
        event.preventDefault();
      };
      circles.push(dot);
    }
    // Draw the highest-ranked dot on top where distinct coordinates overlap.
    // Keep circles in rank order for keyboard traversal.
    const points = document.createDocumentFragment();
    for (let i = circles.length - 1; i >= 0; i--) points.append(circles[i]);
    svg.append(points);
  }

  async function showExposure(parent, ticker, period) {
    const note = element("p", null, "Checking comparable 13F weights…");
    parent.append(note);
    try {
      const response = await fetch("/api/exposure?ticker="+encodeURIComponent(ticker),
        {cache:"no-store", credentials:"same-origin", signal:AbortSignal.timeout(8000)});
      if (!response.ok) throw new Error();
      const e = await response.json();
      if (e.schema!=="13flow/exposure/v1" || e.ticker!==ticker || !period || e.periods?.[0]!==period ||
          ![e.filers,e.net,e.mean_change_bp,e.median_change_bp,e.share_change].every(Number.isFinite)) throw new Error();
      const bp = n => (n>0?"+":"")+n.toFixed(n && Math.abs(n)<0.005 ? 6 : 2)+" bp";
      note.textContent = e.filers+" comparable filers · net "+(e.net>0?"+":"")+e.net+
        " · mean weight change "+bp(e.mean_change_bp)+" · median "+bp(e.median_change_bp)+
        " · "+number(e.share_change)+" net shares"+(e.splits_checked?"":" (splits unverified)")+".";
      if (e.divergent) note.append(" ",element("strong","ex-flag","Count and weight diverge"));
    } catch {
      note.textContent = "Comparable 13F weight changes unavailable.";
    }
  }

  function signalDetails(signal, period) {
    const {institutional:inst, insider:ins, breakdown:bd} = signal;
    const body = element("div","sig-details");
    body.append(element("p","reason",signal.rationale));
    const lanes = element("div","lanes");
    const funds = element("div");
    funds.append(element("h4",null,"13F · Fund activity"));
    funds.append(element("p",null,number(inst.funds_accumulating)+" adding · "+number(inst.funds_trimming)+" trimming"));
    if (LIVE && !DEMO_MODE && period) showExposure(funds, signal.ticker, period);
    const tags = element("div","fund-tags");
    for (const fund of inst.fund_labels || []) tags.append(element("span",null,fund));
    funds.append(tags);
    const insiders = element("div");
    insiders.append(element("h4",null,"Form 4 · Insider purchases"));
    const age = ins.days_since_last_buy;
    if (Number.isFinite(age)) {
      insiders.append(element("p",null,"Last buy: "+age+"d before calculation · "+number(ins.n_c_suite_buyers)+" executive buyers"));
    } else {
      insiders.append(element("p",null,ins.n_buyers===0?"No purchases in this window.":"Last purchase date unavailable."));
    }
    for (const buyer of ins.buyers || []) {
      const row = element("div","buyer");
      const stake = buyer.stake_increase_pct;
      row.append(element("span",null,buyer.role || "Insider"), element("strong",null,usd(buyer.value_usd)));
      if (Number.isFinite(stake) && stake>0) row.append(element("span","meta","+"+pct(stake)+" stake"));
      insiders.append(row);
    }
    lanes.append(funds,insiders);
    body.append(lanes);
    if (bd) {
      const legend = element("div","parts");
      for (const [key,label] of [["institutional","Institutions"],["insider","Insiders"],["dollars","Dollars"],["agreement","Agreement"],["penalty","Penalty"]]) {
        if (!Number.isFinite(bd[key]) || (key==="penalty" && !bd[key])) continue;
        const part = element("span",null,label+" ");
        part.append(element("b",null,score(bd[key])));
        legend.append(part);
      }
      body.append(legend);
    }
    if (/^[A-Z0-9][A-Z0-9.\-]{0,11}$/.test(signal.ticker)) {
      const link = element("a","stock-link","Explore "+signal.ticker+" holdings →");
      link.href="/stocks/"+signal.ticker;
      body.append(link);
    }
    return body;
  }

  function signalRow({signal:s,rank,period,revision,window,reload}) {
    const item = element("details","sig");
    const row = element("summary","sig-grid");
    const metric = (name, label, value) => {
      const span = element("span",name);
      span.append(element("span","sr",label+" "),String(value));
      return span;
    };
    const company = element("span","company");
    company.append(element("b",null,s.ticker),element("small",null,s.issuer_name));
    const category = element("span","classification",s.quadrant_label);
    category.dataset.group = s.quadrant;
    const mark = metric("score","Score",score(s.score));
    const bar = element("i");
    bar.style.width = Math.max(0,Math.min(100,s.score))+"%";
    mark.append(bar);
    row.append(metric("rank","Rank",rank+1), company, category,
      metric("adding","Funds adding",number(s.institutional.funds_accumulating)),
      metric("buyers","Buyers",number(s.insider.n_buyers)),
      metric("purchases","Insider purchases",usd(s.insider.buy_value_usd)),mark,element("span","caret"));
    item.append(row);
    item.ontoggle = async () => {
      if (!item.open || item.childElementCount!==1) return;
      if (!revision) {
        item.append(signalDetails(s,period));
        return;
      }
      const notice = element("div","sig-details","Loading signal evidence…");
      notice.setAttribute("role","status");
      item.append(notice);
      try {
        const query = new URLSearchParams({view:"detail", window, ticker:s.ticker, revision});
        const response = await fetch("/api/signals/confluence?"+query,
          {cache:"no-store", credentials:"same-origin", signal:AbortSignal.timeout(8000)});
        if (!notice.isConnected) return;
        if (response.status===409) {
          notice.textContent="A newer ranking is available. ";
          const button=element("button",null,"Refresh ranking");
          button.type="button";
          button.onclick=reload;
          notice.append(button);
          return;
        }
        if (!response.ok) throw new Error();
        const detail = await response.json();
        if (detail.generated_at!==revision || detail.window_days!==window || detail.signal?.ticker!==s.ticker) {
          throw new Error();
        }
        if (notice.isConnected) notice.replaceWith(signalDetails(detail.signal,period));
      } catch {
        notice.textContent="Evidence unavailable. Close and reopen this row to retry.";
        const retry=()=>{
          if (!item.open) {
            notice.remove();
            item.removeEventListener("toggle",retry);
          }
        };
        if (item.open) item.addEventListener("toggle",retry);
        else notice.remove();
      }
    };
    return item;
  }

  function rankedRows(data, revision, window, reload) {
    const period = data.metadata?.universe_coverage?.report_date;
    return data.signals.map((signal, rank)=>({signal,rank,period,revision,window,reload}));
  }

  function unpackRanking(data, window) {
    const {schema,kpis,index,generated_at}=data;
    if (!kpis || (kpis.window_days!=null && kpis.window_days!==window)) throw new Error("Mismatched window");
    const preview=schema==="13flow/confluence-preview/v1";
    if (preview || schema==="13flow/confluence-summary/v1") {
      if (typeof generated_at!=="string" || !generated_at || !Array.isArray(index)
          || !Number.isSafeInteger(kpis.n_signals) || kpis.n_signals<index.length
          || (!preview && kpis.n_signals!==index.length)
          || (kpis.n_signals && !index.length)) throw new Error("Incomplete ranking");
      data.signals=index.map(([ticker,issuer_name,quadrant,quadrant_label,score,x,y,funds,n_buyers,buy_value_usd])=>({
        ticker,issuer_name,quadrant,quadrant_label,score,x,y,
        institutional:{funds_accumulating:funds},insider:{n_buyers,buy_value_usd}
      }));
      return generated_at;
    }
    if (!Array.isArray(data.signals)) throw new Error("Missing signals");
    return null;
  }

  function explore(root, data, revision, reload) {
    const $ = selector => root.querySelector(selector);
    const field = $("#cfl-filter"), order = $(".order"), more = $("#cfl-more");
    const table = $("#cfl-signals"), mix = $("#cfl-mix"), clear = $("#clear-cluster");
    const title = $("#cfl-title"), plot = $("#cfl-quad");
    const all = rankedRows(data,revision,windowDays,reload);
    const clusters = mapClusters(all);
    const sorts = {
      score:s=>s.score, funds:s=>s.institutional.funds_accumulating,
      buyers:s=>s.insider.n_buyers, usd:s=>s.insider.buy_value_usd
    };
    let category, cluster, filtered, shown;

    function appendPage() {
      const slice = filtered.slice(shown, shown+pageSize);
      table.append(...slice.map(signalRow));
      shown += slice.length;
      more.hidden = shown===filtered.length;
      more.textContent = "Show "+Math.min(pageSize,filtered.length-shown)+" more";
      $("#cfl-rankhint").textContent=number(shown)+" of "+number(filtered.length);
    }
    function refresh() {
      const query = field.value.trim().toLowerCase();
      const metric = sorts[order.value];
      const selection = cluster ? cluster.rows : all;
      filtered = selection.filter(({signal:s}) =>
        (!category || category===s.quadrant) &&
        (!query || [s.ticker,s.issuer_name].some(v=>String(v||"").toLowerCase().includes(query))));
      if (order.value!=="score") filtered.sort((a,b)=>metric(b.signal)-metric(a.signal));
      table.replaceChildren();
      shown = 0;
      appendPage();
      if (!filtered.length) table.append(element("p","empty",all.length?"No matching signals.":"No signals for this period."));
      clear.hidden = !(category || cluster || query);
      clear.textContent=(category ? groups.get(category) : cluster ? "Map selection" : "Clear filters")+"  ×";
      mix.querySelectorAll("button").forEach(button=>{
        button.setAttribute("aria-pressed", String(button.dataset.group===category));
      });
      $(".reset").disabled=clear.hidden;
    }
    function draw() {
      drawMap(plot, clusters, value=>select(null, value===cluster ? null : value), cluster);
    }
    function select(key, point, jump=true) {
      category = key;
      cluster = point;
      field.value = "";
      draw();
      refresh();
      if (jump) {
        title.focus({preventScroll:true});
        title.closest(".ranking").scrollIntoView({block:"start"});
      }
    }

    mix.replaceChildren();
    for (const [key,label] of groups) {
      const count = all.filter(item=>item.signal.quadrant===key).length;
      const share = all.length ? 100*count/all.length : 0;
      const button = element("button","mix-row");
      button.dataset.group = key;
      button.disabled = count===0;
      const bar = element("span","mini-bar");
      const fill = element("i");
      fill.style.width=share+"%";
      bar.append(fill);
      button.append(element("span",null,label),bar,element("b",null,number(count)),element("small",null,share.toFixed(1)+"%"));
      button.onclick=()=>select(category===key?null:key,null);
      mix.append(button);
    }
    more.onclick = () => {
      const index = shown;
      appendPage();
      table.children[index]?.querySelector("summary")?.focus({preventScroll:true});
    };
    field.oninput = order.onchange = refresh;
    clear.onclick = () => { select(null,null,false); field.focus(); };
    $(".reset").onclick=()=>select(null,null,false);
    refresh();
    draw();
    let width=plot.clientWidth;
    const observer = new ResizeObserver(()=>{
      if (plot.clientWidth && plot.clientWidth!==width) {
        width=plot.clientWidth;
        draw();
      }
    });
    observer.observe(plot);
    return () => observer.disconnect();
  }

  let dispose;
  function leave() {
    dispose?.();
    dispose=null;
  }

  async function render() {
    V.replaceChildren(document.getElementById("signal-view").content.cloneNode(true));
    const root=V.querySelector(".cfl");
    const content=root.querySelector("#cfl-content"), notice=root.querySelector("#cfl-notice");
    const retry=root.querySelector("#cfl-retry"), time=root.querySelector("#cfl-time");
    const buttons=root.querySelectorAll("[data-w]");
    const charts=root.querySelector("#cfl-charts"), table=root.querySelector("#cfl-signals");
    const field=root.querySelector("#cfl-filter"), order=root.querySelector(".order");
    const expand=root.querySelector("#cfl-expand"), more=root.querySelector("#cfl-more");
    const status=root.querySelector("#cfl-expand-status");
    let version=0;

    function showSnapshot(data) {
      const meta=data.metadata||{};
      const issues=[];
      if (!LIVE) issues.push("Demo sample · illustrative data only.");
      if (meta.served_from_cache && meta.cache_status!=="fresh") {
        issues.push(meta.cache_status==="stale"?"Cached data is stale.":"Cache freshness unknown.");
      }
      notice.textContent=issues.join(" ");
      notice.hidden=!issues.length;
      const date=new Date(data.generated_at);
      if (data.generated_at && Number.isFinite(date.getTime())) {
        time.textContent = "Updated " + date.toLocaleString("en-GB",{
          day:"numeric",month:"short",year:"numeric",hour:"2-digit",minute:"2-digit",timeZone:"UTC"
        })+" UTC";
        time.title=data.generated_at;
      }
      root.querySelector("#cfl-methodology").textContent=[meta.score_interpretation,meta.effective_universe]
        .filter(v=>typeof v==="string").join(" ");
      showMetrics(root,data.kpis);
      content.hidden=false;
    }

    function showExplorer(data, revision) {
      charts.hidden=field.hidden=order.hidden=false;
      expand.hidden=true;
      status.textContent="";
      dispose=explore(root,data,revision,load);
    }

    function showPreview(data, revision, window, isCurrent) {
      const rows=rankedRows(data,revision,window,load);
      charts.hidden=field.hidden=order.hidden=true;
      field.value="";
      order.value="score";
      root.querySelector("#clear-cluster").hidden=true;
      root.querySelector("#cfl-rankhint").textContent=number(rows.length)+" of "+number(data.kpis.n_signals);
      table.replaceChildren(...rows.map(signalRow));
      if (!rows.length) table.append(element("p","empty","No signals for this period."));
      expand.hidden=false;
      more.hidden=rows.length===data.kpis.n_signals;
      more.textContent="Show more signals";
      let pending=false, changed=false;

      async function openFull(focusMap) {
        if (pending || !isCurrent()) return;
        if (changed) { await load(); return; }
        pending=true;
        for (const button of [expand,more]) button.setAttribute("aria-disabled","true");
        status.textContent="Loading the full ranking and map…";
        try {
          const path="/api/signals/confluence?view=summary&window="+window;
          const full=await api(path,fetch(path,{
            cache:"no-store",credentials:"same-origin",signal:AbortSignal.timeout(10000)
          }));
          if (!isCurrent()) return;
          if (full.schema!=="13flow/confluence-summary/v1" || !full.generated_at) throw new Error();
          if (full.generated_at!==revision) {
            changed=true;
            status.textContent="A newer ranking is available. Refresh before exploring.";
            expand.textContent=more.textContent="Refresh Confluence";
            return;
          }
          unpackRanking(full,window);
          showSnapshot(full);
          showExplorer(full,revision);
          const focus=focusMap ? root.querySelector("#cfl-map-title")
            : table.children[rows.length]?.querySelector("summary") || root.querySelector("#cfl-title");
          focus.focus({preventScroll:true});
          focus.scrollIntoView({block:"nearest"});
        } catch {
          if (isCurrent()) status.textContent="Full ranking unavailable. Try again.";
        } finally {
          if (isCurrent()) for (const button of [expand,more]) button.removeAttribute("aria-disabled");
          pending=false;
        }
      }
      expand.onclick=()=>openFull(true);
      more.onclick=()=>openFull(false);
    }

    async function load() {
      leave();
      const current=++version;
      const window=windowDays;
      const mobile=matchMedia("(max-width: 740px)").matches;
      const isCurrent=()=>root.isConnected && version===current;
      for (const button of buttons) button.setAttribute("aria-pressed",String(Number(button.dataset.w)===windowDays));
      content.hidden=retry.hidden=true;
      time.textContent="";
      time.removeAttribute("title");
      status.textContent="";
      expand.textContent="Open full ranking and map";
      for (const button of [expand,more]) button.removeAttribute("aria-disabled");
      notice.textContent="Loading signals…";
      notice.hidden=false;
      try {
        const view=mobile?"preview":"summary";
        const data=await api("/api/signals/confluence?view="+view+"&window="+window);
        if (!isCurrent()) return;
        const revision=unpackRanking(data,window);
        const preview=data.schema==="13flow/confluence-preview/v1";
        if (mobile && LIVE && !preview) throw new Error("Missing preview");
        showSnapshot(data);
        if (preview) showPreview(data,revision,window,isCurrent);
        else showExplorer(data,revision);
      } catch {
        if (!isCurrent()) return;
        content.hidden=true;
        notice.hidden=retry.hidden=false;
        notice.textContent="Data unavailable for this period. Choose another window or retry.";
      }
    }
    retry.querySelector("button").onclick=load;
    for (const button of buttons) button.onclick=()=>{
      const next=Number(button.dataset.w);
      if (next!==windowDays) { windowDays=next; load(); }
    };
    await load();
  }
  return {render,leave};
})();
