// Run with the installed Watch runtime, from its verified release directory.
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

const [sha, stream, head] = process.argv.slice(2);
assert.match(sha, /^[a-f0-9]{40}$/);
assert.match(stream, /^[a-f0-9]{32}$/);
assert.ok(Number.isSafeInteger(Number(head)) && Number(head) > 0);
const root = pathToFileURL(process.cwd() + "/");
const { readWatchPanel } = await import(new URL("deploy/watch-panel.mjs", root));
const { createUpstreamGate } = await import(new URL("lib/upstream-policy.mjs", root));
const { relay13FlowJson } = await import(new URL("lib/relay-13flow.mjs", root));
const gate = createUpstreamGate();
const symbols = new Set(), classes = new Set();
let index, requests = 0, pages = 0;

async function fetchImpl(target, options) {
  const url = new URL(target);
  assert.equal(url.origin, "https://13flow.eu");
  assert.match(url.pathname, /^\/api\/watch\/(?:v1\/confluence|v[12]\/panel)$/);
  const digest = url.searchParams.get("page");
  assert.equal(url.search, digest ? "?page=" + digest : "");
  if (digest) assert.match(digest, /^[a-f0-9]{64}$/);
  requests++;
  const response = await fetch(target, { ...options, redirect: "error" });
  assert.equal(response.status, 200);
  if (url.pathname.endsWith("/confluence")) index = (await response.clone().json()).index;
  if (digest) {
    pages++;
    for (const ticker of Object.keys(await response.clone().json())) {
      if (/^[A-Z0-9][A-Z0-9.-]{0,11}$/.test(ticker)) symbols.add(ticker);
      else {
        assert.match(ticker, /^[A-Z]{1,6}\/[A-Z]{1,2}$/);
        classes.add(ticker);
      }
    }
  }
  return response;
}

const projected = await relay13FlowJson("confluence", { fetchImpl, gate });
assert.equal(projected.status, 200);
const signal = await projected.json();
assert.ok(index.length > 0);
assert.equal(signal.kpis.totalSignals, index.length);
assert.deepEqual(signal.quadrants, index.map(row => row.slice(0, 3)), "Quadrants Watch incohérents");
assert.deepEqual(signal.activity, index.map(([t,,, ...fields]) => [t, ...fields]), "Activité Watch incohérente");

const meta = await readWatchPanel([], { fetchImpl, gate });
const response = await fetch("https://13flow.eu/api/events/filings?limit=1",
  { redirect: "error", signal: AbortSignal.timeout(8000) });
assert.equal(response.status, 200);
const journal = await response.json();
assert.equal(journal.producer_revision, sha);
assert.equal(journal.status, "ok");
assert.equal(journal.stream_id, stream);
assert.equal(meta.stream, stream);
assert.equal(journal.head, meta.head);
assert.ok(meta.head >= Number(head));
assert.equal(meta.segments.find(s => s.label === "all").total, classes.size + symbols.size);
const before = requests, all = [...symbols];
assert.ok(all.length && pages);
for (let i = 0; i < all.length; i += 100) {
  const block = all.slice(i, i + 100);
  const data = await readWatchPanel(block, { fetchImpl, gate });
  assert.deepEqual(Object.keys(data.rows).sort(), block.sort());
}
assert.equal(requests, before, "Watch a retéléchargé le panel");
console.log(JSON.stringify({ signals: index.length, head: meta.head, funds: meta.funds,
  pages, watchSymbols: symbols.size, classes: classes.size, requests, reused: true }));
