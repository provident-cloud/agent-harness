// dashboard/app.js under node, with a DOM of a few lines: what the page says, not how it looks.
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const here = dirname(fileURLToPath(import.meta.url));
const target = process.env.HARNESS_EVAL_TARGET || join(here, "..", "..");
const code = readFileSync(join(target, "dashboard", "app.js"), "utf8");
const sample = readFileSync(join(here, "..", "fixtures", "dashboard", "snapshot.json"), "utf8");
let fails = 0;

class Node {
  constructor(name, text) { Object.assign(this, { nodeName: name, data: text, children: [], attrs: {}, style: {} }); }
  append(...nodes) { this.children.push(...nodes); }
  setAttribute(k, v) { this.attrs[k] = v; }
  get text() { return this.data ?? (this.nodeName === "br" ? "\n" : this.children.map((c) => c.text).join("")); }
  all(name) { return this.children.flatMap((c) => [...(c.nodeName === name ? [c] : []), ...c.all(name)]); }
}

// Runs the page once for each answer. An answer is a snapshot, or null for a failed request.
async function show(answers, path = "/") {
  let drawn = null;
  let next = null;
  const old = { nodeType: 1, nodeName: "OLD", replaceWith(page) { drawn = page; } };
  const document = {
    createElement: (n) => new Node(n), createElementNS: (_, n) => new Node(n), createTextNode: (t) => new Node("#text", t),
    getElementById: () => old, addEventListener() {}, querySelectorAll: () => [], hidden: false,
  };
  const queue = [...answers];
  const box = {
    document, Node, Intl, Date, console: { ...console, error() {} }, AbortSignal, clearTimeout() {},
    location: { pathname: path }, setTimeout(f) { next = f; return 1; }, addEventListener() {},
    fetch: async () => {
      const a = queue.shift();
      if (a === null) throw new Error("refused");
      return { ok: true, status: 200, json: async () => a };
    },
  };
  box.window = box.globalThis = box;
  vm.runInNewContext(code, box);
  for (let i = 0; i < answers.length; i++) {
    for (let turn = 0; turn < 20; turn++) await new Promise((r) => setImmediate(r));
    if (i < answers.length - 1) next();
  }
  return drawn;
}
const snap = (change) => { const s = JSON.parse(sample); change?.(s); return s; };
function expect(ok, what, seen = "") {
  console.log(`${ok ? "ok  " : "FAIL"} ${what}${ok ? "" : ": " + String(seen).slice(0, 600)}`);
  if (!ok) fails += 1;
}
const has = (page, ...words) => words.every((w) => page.text.includes(w));

let page = await show([snap()]);
expect(has(page, "41 of 55", "4 agents running", "Add cursor paging"), "the sample is drawn", page.text);
expect(!page.text.includes("could not be shown") && !page.text.includes("undefined") && !page.text.includes("NaN"), "no broken text", page.text);
expect(!page.text.includes("stale") || page.text.includes("Stale watch"), "live data is not called stale");
expect(has(page, "$74.00 + ?"), "a repo with a run of unknown cost says so", page.text);
expect(has(await show([snap()], "/setup"), "Search index is old", "bin/local index"), "the setup page");

page = await show([snap((s) => { s.stale = true; })]);
expect(has(page, "Data is stale"), "stale from the server", page.text);
page = await show([snap(), null]);
expect(has(page, "Data is stale", "does not answer", "41 of 55"), "a failed request keeps the data and says that it is old", page.text);
page = await show([snap(), null, snap((s) => { s.generated_at = s.last_row_at; })]);
expect(!has(page, "Data is stale"), "and it recovers");
expect(has(await show([null]), "does not answer"), "no data at all");

const calm = "Nothing needs a person";
page = await show([snap((s) => { s.attention = []; })]);
expect(has(page, calm), "all is well");
page = await show([snap((s) => { s.attention = []; s.now.lanes = []; })]);
expect(!has(page, calm) && has(page, "No repo is watched"), "no watched repo is not the same as all is well", page.text);
for (const kind of ["config_error", "stopped", "state_error", "repo_held", "people_unknown", "unknown_cost", "budget_off", "some_new_kind"]) {
  page = await show([snap((s) => { s.attention = [{ kind, repo: "x-repo", repos: ["x-repo"], state: "suspended", runs: 3, command: "bin/x" }]; })]);
  expect(!has(page, calm) && !page.text.includes("undefined"), `attention: ${kind}`, page.text.slice(0, 300));
}

page = await show([snap((s) => {
  for (const d of [...s.flow.days, ...s.bottlenecks.days]) d.recorded = "no";
  for (const x of [...s.flow.days, ...s.flow.hours, ...s.flow.repos]) x.worked = x.opened = null;
  for (const d of [...s.bottlenecks.days, s.bottlenecks.mean_7d]) { d.runs = 0; d.agent_s = d.gate_s = d.gate_wait_s = null; }
  s.bottlenecks.gate_wait = { today_mean_s: null, median_s_7d: null, p95_s_7d: null };
  Object.assign(s.quality, { attempts: 0, opened: 0, all_attempts: 0, errors: 0, unrecorded: 50, reasons: [], first_gate: { passed: 0, ran: 0 } });
  s.spend.tokens_7d = null;
})]);
expect(has(page, "Phase times are not recorded", "Results are not recorded") && !/(^|\D)0 (of 0|min|%)/.test(page.text),
  "null is not recorded, never 0", page.text);
page = await show([snap((s) => { s.spend.repos = [{ repo: "a", cost_usd: 0, unknown_cost_runs: 1 }, { repo: "b", cost_usd: 0, unknown_cost_runs: 0 }]; })]);
expect(has(page, "a?", "b$0.00"), "an unknown cost is not $0.00", page.text);
page = await show([snap((s) => { s.now.run_slots.total = s.now.gate_slots.total = s.now.run_limit_s = null; })]);
expect(!page.text.includes("of null") && !page.text.includes("limitT"), "unknown limits are left out", page.text);

expect(has(await show([snap()]), "by a person", "2 issues closed with no merged PR", "the same run fixed it", "7 of 12",
  "Runs that asked for a person"), "finished issues, repaired gates and stops");
page = await show([snap((s) => { s.flow.finished_7d = null; s.quality.stops = []; delete s.quality.first_gate.repaired; })]);
expect(has(page, "A merge by a person is not in these numbers") && !has(page, "Runs that asked") && !has(page, "same run fixed"),
  "without that data the page says so");
page = await show([snap((s) => { s.flow.finished_7d.unknown_repos = ["x-repo"]; })]);
expect(has(page, "not known yet in x-repo"), "a repo with no list is named");

const evil = "<img src=x onerror=alert(1)>";
page = await show([snap((s) => { s.now.agents[0].title = evil; s.team = evil; s.flow.repos[0].repo = evil; })]);
expect(has(page, evil) && page.all("img").length === 0, "hostile text stays text");
page = await show([snap((s) => { s.flow = 7; s.now = { agents: [{}] }; s.quality = null; })]);
expect(has(page, "Spend", "$157.50"), "one bad part does not hide the others", page.text);

console.log(fails ? `dashboard-page: FAIL (${fails})` : "dashboard-page: all checks held");
process.exit(fails ? 1 : 0);
