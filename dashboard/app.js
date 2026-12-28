"use strict";
/* The dashboard page. Data: GET /api/snapshot (evals/fixtures/dashboard/CONTRACT.md).
   Titles, repo names and codes are untrusted: they reach the page only as text nodes and
   attribute values, never as markup. null means "not recorded" and is never shown as 0. */

/* ---------- Words ---------- */

// Every reason, result and blocked code of the contract. An unknown code shows as itself.
const REASONS = {
  merged: "PR merged", opened: "PR opened", recovered: "PR opened from an earlier run",
  conflicts_resolved: "Conflicts resolved", merge_waits: "PR waits for its merge",
  person_must_merge: "A person must merge it",
  gate_failed: "Gate failed", gate_timeout: "Gate timed out", base_failed: "Base branch is broken",
  no_change: "No change made", gate_edited: "Agent edited the gate",
  gate_changed_tree: "Gate changed files", merge_unfinished: "Merge not finished",
  merge_rejected: "Merge rejected", round_conflict: "Conflict in the round",
  history_changed: "Branch history changed", time_too_short: "Not enough time left",
  checks_failed: "Required check failed", checks_late: "Required checks too late",
  pr_closed: "PR closed by a person", checks_pending: "Waits for required checks",
  agent_failed: "Agent failed", agent_timeout: "Agent timed out",
  unreadable_result: "Agent result not readable",
  setup: "Setup failed", push_failed: "Push failed", pr_failed: "PR not created",
  merge_call_failed: "Merge call failed", github_refused: "GitHub refused", error: "Worker error",
  no_gate_time: "No time left for the gate", unknown_exit: "Ended with no result",
  timeout: "Run timed out", stopped: "Run stopped", no_gate_slot: "No gate slot in time",
  usage_limit: "Usage limit", base_moved: "Base branch moved", pr_changed: "PR changed",
  merge_busy: "Another merge runs", person_took_it: "A person took it",
  idle: "No work", lane_busy: "Lane busy", paused: "Paused", held: "Held",
  misconfigured: "Settings are wrong",
  pr_open: "PR opened", gate_red: "Gate failed", base_red: "Base branch is broken",
  needs_person: "Needs a person", agent_error: "Agent error", infra_error: "Worker error",
  killed: "Run stopped", no_slot: "No gate slot in time", deferred: "Put off", no_work: "No work",
  slots: "Run slots full", budget: "Budget reached", trust: "Trust check",
  credential: "Credential problem", other: "Other",
};
const PHASES = {
  select: ["Select", "c1"], setup: ["Setup", "c1"], agent: ["Agent", "ca"],
  gate_wait: ["Gate wait", "cw"], gate: ["Gate", "cg"], push: ["Push", "c2"],
  merge: ["Merge", "c2"], finish: ["Finish", "c2"],
};
const COUNT_WORDS = ["No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine"];

const own = (table, key) => (Object.hasOwn(table, key) ? table[key] : null);
const words = (code) => own(REASONS, code) ?? String(code ?? "not recorded");
const lowerFirst = (s) => (/^[A-Z][a-z ]/.test(s) ? s[0].toLowerCase() + s.slice(1) : s);
const plural = (n, one, many = one + "s") => `${count(n)} ${n === 1 ? one : many}`;
const countWord = (n) => COUNT_WORDS[n] ?? count(n);

/* ---------- Values ---------- */

const isNum = (v) => typeof v === "number" && Number.isFinite(v);
const list = (v) => (Array.isArray(v) ? v.filter((x) => x !== null && x !== undefined) : []);
const sum = (values) => values.reduce((a, b) => a + (isNum(b) ? b : 0), 0);
const count = (n) => (isNum(n) ? n.toLocaleString("en-US") : "?");
const dollars = (n) => "$" + n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const time = (iso) => { const t = Date.parse(iso ?? ""); return Number.isNaN(t) ? null : t; };
const byDate = (days, date) => list(days).find((d) => d.date === date) ?? null;

function tokens(n) {
  if (!isNum(n)) return "?";
  for (const [size, mark] of [[1e9, "B"], [1e6, "M"], [1e3, "K"]]) {
    if (n >= size) return (n / size).toFixed(1) + mark;
  }
  return count(n);
}

// A length of time in short words: "45 s", "9 min", "3 h 5 min", "2 days".
function span(seconds) {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s} s`;
  const m = Math.round(s / 60);
  if (m < 120) return `${m} min`;
  if (m < 48 * 60) return m % 60 ? `${Math.floor(m / 60)} h ${m % 60} min` : `${m / 60} h`;
  return `${Math.round(m / 1440)} days`;
}

// Whole minutes only: an age goes down, a wait goes up.
const age = (seconds) => span(seconds < 60 ? seconds : Math.floor(seconds / 60) * 60);
const wait = (seconds) => span(Math.ceil(seconds / 60) * 60);

// The time an agent is in its phase: "6 m 12 s".
function clockSpan(seconds) {
  const s = Math.max(0, Math.round(seconds));
  const two = (n) => String(n).padStart(2, "0");
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} m ${two(s % 60)} s`;
  return `${Math.floor(s / 3600)} h ${two(Math.floor((s % 3600) / 60))} m`;
}

function formatIn(zone, options, t) {
  try {
    return new Intl.DateTimeFormat("en-US", { ...options, timeZone: zone || undefined }).format(t);
  } catch {
    return new Intl.DateTimeFormat("en-US", options).format(t); // a zone that this browser lacks
  }
}
const HM = { hour: "2-digit", minute: "2-digit", hourCycle: "h23" };
const DAY = { weekday: "short", day: "numeric", month: "short" };

/* What every section needs: the snapshot, its own clock and its stale state. */
function context(snap, stale) {
  const zone = typeof snap.timezone === "string" ? snap.timezone : "";
  const at = time(snap.generated_at);
  const days = list(snap.flow?.days);
  const day = (t) => formatIn(zone, DAY, t);
  const names = new Set();
  for (const x of [...list(snap.now?.lanes), ...list(snap.flow?.repos), ...list(snap.now?.agents)]) {
    if (x.repo) names.add(x.repo);
  }
  const today = days.at(-1)?.date ?? list(snap.spend?.days).at(-1)?.date ?? null;
  return {
    snap, stale, at, today, repos: names.size,
    clock: (t) => formatIn(zone, { ...HM, second: "2-digit" }, t),
    // Only the time for the day of the data, else the day too.
    hm: (t) => (at !== null && day(t) === day(at) ? "" : day(t) + ", ") + formatIn(zone, HM, t),
    date: day,
    since: (iso) => { const t = time(iso); return t === null || at === null ? null : (at - t) / 1000; },
    day: (date) => (date === today ? "Today" : weekday(date, "short")),
  };
}
function weekday(date, style) {
  const t = time(`${date}T12:00:00Z`);
  return t === null ? String(date) : new Intl.DateTimeFormat("en-US", { weekday: style, timeZone: "UTC" }).format(t);
}

/* ---------- Nodes ---------- */

const SVG_NS = "http://www.w3.org/2000/svg";
function fill(node, props, children) {
  for (const [key, value] of Object.entries(props ?? {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "css") Object.assign(node.style, value); // CSSOM: the page policy allows it
    else if (key === "tips") node.tips = value;
    else node.setAttribute(key, value === true ? "" : String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false || child === "") continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}
const h = (tag, props, ...children) => fill(document.createElement(tag), props, children);
const s = (tag, props, ...children) => fill(document.createElementNS(SVG_NS, tag), props, children);

const mark = (shape) => s("svg", { width: 18, height: 18, viewBox: "0 0 18 18", "aria-hidden": "true",
  fill: "none", stroke: "currentColor", "stroke-width": 1.6 },
  shape === "fix" ? s("path", { d: "M9 2l7.5 13.5H1.5z" }) : s("circle", { cx: 9, cy: 9, r: 7 }),
  s("path", { d: { done: "M5.5 9l2.5 2.5 4.5-5", fix: "M9 7v4M9 13v.5", optional: "M6 9h6",
    unknown: "M7 7.2a2 2 0 1 1 2.9 1.8q-.9.5-.9 1.4M9 12.4v.6" }[shape] }));

const notRecorded = (title, text) => h("p", { class: "nr" }, h("b", null, title), text && [h("br"), text]);
const key = (...items) => h("div", { class: "key push" },
  items.map(([cls, text]) => h("span", null, h("i", { class: cls }), text)));
const section = (title, aside, ...body) => h("section", null,
  h("div", { class: "head" }, h("h2", null, title), aside), body);
const swatch = (cls, text) => h("span", { class: "ph" }, h("i", { class: cls }), text);

/* Make `old` equal to `next` in place. Nodes that stay keep focus, scroll and selection. */
function morph(old, next) {
  if (old.nodeType !== next.nodeType || old.nodeName !== next.nodeName) {
    old.replaceWith(next);
    return;
  }
  if (old.nodeType === Node.TEXT_NODE) {
    if (old.data !== next.data) old.data = next.data;
    return;
  }
  for (const { name } of [...old.attributes]) {
    if (!next.hasAttribute(name)) old.removeAttribute(name);
  }
  for (const { name, value } of [...next.attributes]) {
    if (old.getAttribute(name) === value) continue;
    if (name === "style") old.style.cssText = next.style.cssText; // setAttribute would break the policy
    else old.setAttribute(name, value);
  }
  old.tips = next.tips;
  const from = [...old.childNodes];
  const to = [...next.childNodes];
  to.forEach((node, i) => (i < from.length ? morph(from[i], node) : old.append(node)));
  from.slice(to.length).forEach((node) => node.remove());
}

/* ---------- Charts ---------- */

/* Axis ticks above 0: two or three round steps that cover `max`, with as little room as possible. */
function ticks(max, whole) {
  const top = isNum(max) && max > 0 ? max : 1;
  let best = whole && top <= 1 ? { step: 1, n: 1 } : null;
  for (const n of best ? [] : [3, 2]) {
    const unit = Math.max(10 ** Math.floor(Math.log10(top / n)), whole ? 1 : 0);
    const round = unit >= 10 ? [1, 2, 2.5, 3, 5, 10] : [1, 2, 3, 5, 10];
    const step = unit * round.find((m) => m * unit * n >= top * (1 - 1e-9));
    if (!best || step * n < best.step * best.n * (1 - 1e-9)) best = { step, n };
  }
  const { step, n } = best;
  const places = Math.max(0, -Math.floor(Math.log10(step) + 1e-9));
  return {
    top: step * n,
    values: Array.from({ length: n }, (_, i) => step * (i + 1)),
    text: (v) => (v >= 1000 ? v / 1000 + "k" : v.toFixed(places)),
  };
}

/* The frame of a chart: grid, value labels, one hit area with exact values for each slot.
   draw(x, y, width) returns the marks of one slot. */
function chart({ name, width, height, max, whole, slots, small, draw, after }) {
  const axis = ticks(max, whole);
  const left = Math.max(26, 12 + 7 * Math.max(...axis.values.map((v) => axis.text(v).length)));
  const base = height - 20;
  const y = (v) => base - (v / axis.top) * (base - 8);
  const step = (width - left) / slots.length;
  const x = (i) => left + step * (i + 0.5);
  const grid = [0, ...axis.values].map((v) => `M${left} ${y(v).toFixed(1)}H${width}`).join("");
  return s("svg", { class: "ch " + (small ? "small-ch" : "wide-ch"), viewBox: `0 0 ${width} ${height}`,
    role: "img", "aria-label": name, tabindex: 0, tips: slots.map((slot) => slot.tip) },
    slots.map((_, i) => s("rect", { class: "hit", x: left + step * i, y: 0, width: step, height: base })),
    s("path", { class: "gr", d: grid }),
    slots.map((slot, i) => draw(slot, x(i), y, step, base)),
    after?.(x, y),
    slots.map((slot, i) => slot.label && s("text", { x: x(i), y: height - 3, "text-anchor": "middle" }, slot.label)),
    axis.values.map((v) => s("text", { x: left - 6, y: y(v) + 4, "text-anchor": "end" }, axis.text(v))));
}
const bar = (cls, x, from, to, width) =>
  to < from && s("path", { class: cls, "stroke-width": width, d: `M${x.toFixed(1)} ${from.toFixed(1)}V${to.toFixed(1)}` });
const missing = (x, step, base) => {
  const width = Math.min(34, step * 0.8);
  return s("rect", { class: "miss", x: x - width / 2, y: 8, width, height: base - 8 });
};
const question = (x, y) => s("text", { x, y: y - 6, "text-anchor": "middle" }, "?");
const speak = (tips) => tips.map((t) => t.join(" ")).join("; ");

/* Worked, opened and merged side by side. A null value has no bar. */
function flowChart(title, slots) {
  const values = slots.flatMap((d) => [d.worked, d.opened, d.merged]).filter(isNum);
  return chart({ name: title, width: 326, height: 140, max: Math.max(0, ...values), whole: true, slots,
    draw(d, x, y, step, base) {
      const w = Math.min(9, step * 0.24);
      const off = w + (step > 20 ? 2 : 0.8);
      const top = isNum(d.worked) && d.worked > 0 ? y(d.worked) : null;
      return [d.missing && missing(x, step, base),
        top !== null && s("rect", { class: "h1", x: x - off - w / 2 + 0.6, y: top + 0.6, width: Math.max(0.5, w - 1.2), height: base - top - 0.6 }),
        isNum(d.opened) && bar("c2", x, base, y(d.opened), w),
        isNum(d.merged) && bar("c3", x + off, base, y(d.merged), w)];
    } });
}

/* ---------- Dashboard sections ---------- */

const itemName = (x) => (isNum(x.pr) ? `PR #${x.pr}` : isNum(x.issue) ? `#${x.issue}` : "");

const ATTENTION = {
  needs_person(a) {
    const items = list(a.items);
    return ["t-red", items.length === 0 ? "A person is needed" : items.length === 1 ? "1 needs a person" : `${items.length} need a person`,
      items.map((x, i) => [i > 0 && h("br"), h("b", null, `${x.repo ?? "?"} ${itemName(x)}`.trim()), ": ", lowerFirst(words(x.reason))])];
  },
  stale_watch(a, c) {
    const ago = c.since(a.last_tick_at);
    return ["t-yel", `Stale watch: ${a.repo ?? "?"}`,
      [ago === null ? "No tick is recorded." : `Last tick ${age(ago)} ago.`,
        isNum(a.interval_s) && ` It should run every ${span(a.interval_s)}.`,
        a.command && [h("br"), h("code", null, a.command)]]];
  },
  usage_pause(a, c) {
    const until = time(a.until);
    const left = c.since(a.until);
    return ["t-ink", `Usage limit: ${a.repo ?? "?"} paused`,
      until === null ? "The end of the pause is not known."
        : `Its workers start again at ${c.hm(until)}${left !== null && left < 0 ? `, in ${wait(-left)}` : ""}.`];
  },
  unknown_cost(a) {
    return ["t-yel", isNum(a.runs) ? `${plural(a.runs, "run")} without a cost` : "Runs without a cost",
      "The CLI reported no dollars for them, so the real spend can be higher."];
  },
  repo_held(a) {
    const why = { suspended: "Its approval does not hold now.", revoked: "Its trust was taken away.",
      "pending-approval": "A person must approve it.", failed: "Its clone failed." };
    return [a.state === "pending-approval" ? "t-ink" : "t-red", `${a.repo ?? "?"}: ${String(a.state ?? "held").replace("-", " ")}`,
      [own(why, a.state) ?? "It needs a person.", " No run starts there.", a.command && [h("br"), h("code", null, a.command)]]];
  },
  people_unknown(a) {
    return ["t-ink", "Open questions not known", `The workers have not yet recorded what needs a person in ${list(a.repos).join(", ") || "some repos"}.`];
  },
  state_error(a) {
    return ["t-red", "The repo list cannot be read", ["Some watched repos are missing here.", a.command && [h("br"), h("code", null, a.command)]]];
  },
  config_error(a) {
    return ["t-red", "The settings cannot be read",
      ["Repos, limits and lanes are not known. This command shows the error.", a.command && [h("br"), h("code", null, a.command)]]];
  },
  stopped(a) {
    return ["t-yel", "Workers are stopped", ["A person stopped them. No new run starts.", a.command && [h("br"), h("code", null, a.command)]]];
  },
  budget_off() {
    return ["t-ink", "No daily budget", "No dollar limit stops the workers."];
  },
};

function attention(c) {
  if (!Array.isArray(c.snap.attention)) return h("p", { class: "calm" }, "What needs attention is not recorded.");
  // Old data cannot say that a watch is late or a pause goes on, so those two go when it is stale.
  const items = list(c.snap.attention).filter((a) => !(c.stale && ["stale_watch", "usage_pause"].includes(a.kind)));
  if (!items.length && !list(c.snap.now?.lanes).length) {
    return h("p", { class: "calm" }, "No repo is watched on this machine. The setup page shows how to start.");
  }
  if (!items.length) {
    return c.stale ? null : h("p", { class: "calm" }, mark("done"), "Nothing needs a person. All watches tick on time.");
  }
  return h("ul", { class: "att", "aria-label": "Needs attention" }, items.map((a) => {
    const [cls, tag, text] = own(ATTENTION, a.kind)?.(a, c) ?? ["t-ink", String(a.kind ?? "Unknown"), a.repo ?? ""];
    return h("li", null, h("b", { class: "tag " + cls }, tag), h("p", null, text));
  }));
}

function pips(used, total) {
  if (!isNum(used) || !isNum(total) || total > 16) return h("span");
  return h("span", { class: "pip" + (total > 6 ? " many" : ""), role: "img", "aria-label": `${used} of ${total}` },
    Array.from({ length: Math.max(used, total) }, (_, i) => h("i", { class: i < used ? "on" : null })));
}
const slotText = (x) => (isNum(x?.used) ? (isNum(x.total) ? `${x.used} of ${x.total}` : `${x.used}`) : "not recorded");

function runBar(phases, limit) {
  if (!phases || typeof phases !== "object") return h("span", { class: "mut" }, "Not recorded");
  const order = Object.keys(PHASES);
  const parts = Object.entries(phases ?? {}).filter(([, v]) => isNum(v) && v > 0)
    .sort((a, b) => (order.indexOf(a[0]) + 99) % 99 - (order.indexOf(b[0]) + 99) % 99);
  const total = sum(parts.map((p) => p[1]));
  const full = Math.max(isNum(limit) && limit > 0 ? limit : 0, total) || 1;
  const tip = parts.map(([name, v]) => `${own(PHASES, name)?.[0] ?? name} ${span(v)}`);
  let at = 0;
  return s("svg", { class: "run", viewBox: "0 0 60 10", preserveAspectRatio: "none", role: "img", tabindex: 0,
    "aria-label": tip.join(", ") || "Phases not recorded", tips: [["Run so far", ...(tip.length ? tip : ["not recorded"])]] },
    s("rect", { class: "hit", width: 60, height: 10 }),
    parts.map(([name, v]) => {
      const from = at;
      at += (v / full) * 60;
      return s("path", { class: own(PHASES, name)?.[1] ?? "c2", "stroke-width": 10,
        d: `M${from.toFixed(2)} 5H${Math.max(from + 0.3, at - 0.25).toFixed(2)}` });
    }));
}

function agentTable(c, agents) {
  const one = c.repos <= 1;
  const limit = c.snap.now.run_limit_s;
  const col = (width, text, cls) => h("th", { scope: "col", class: cls, css: { width } }, text);
  return h("table", { class: agents.length > 5 ? "dense" : null },
    h("thead", null, h("tr", null,
      !one && col("12%", "Repo"), col(one ? "45%" : "33%", "Issue"), col("6%", "Lane"), col("13%", "Phase"),
      col("10%", c.stale && c.at !== null ? `At ${c.hm(c.at)}` : "In phase", "r gap"),
      col("19%", isNum(limit) ? `Run so far, ${span(limit)} limit` : "Run so far"), col("7%", "Total", "r"))),
    h("tbody", null, agents.map((a) => {
      const phase = own(PHASES, a.phase);
      const inPhase = c.since(a.phase_since) ?? (isNum(a.phases?.[a.phase]) ? a.phases[a.phase] : null);
      const total = c.since(a.started);
      return h("tr", null,
        !one && h("th", { scope: "row" }, a.repo ?? "?"),
        h("td", null, h("span", { class: "mut num" }, itemName(a) || "No issue"), a.title ? " " + a.title : null),
        h("td", { class: "num" }, isNum(a.lane) ? a.lane : "?"),
        h("td", null, swatch(phase?.[1] ?? "c2", phase?.[0] ?? String(a.phase ?? "Not known"))),
        h("td", { class: "r num gap" }, inPhase === null ? "?" : clockSpan(inPhase)),
        h("td", null, runBar(a.phases, limit)),
        h("td", { class: "r num" }, total === null ? "?" : `${Math.max(0, Math.round(total / 60))} m`));
    })));
}

function idlePanel(c) {
  const last = c.snap.now.last_run;
  const lastAt = time(last?.at);
  const next = c.since(c.snap.now.next_tick_at);
  return h("div", { class: "idle" },
    h("p", { class: "big" }, "No agents running"),
    last && h("p", null, `The last run finished${lastAt === null ? "" : ` at ${c.hm(lastAt)}`}: `,
      `${last.repo ?? "?"} ${itemName(last)}`.trim(), ", ", lowerFirst(words(last.reason ?? last.result)), "."),
    next !== null && !c.stale && h("p", { class: "mut" },
      next < 0 ? `The next tick is in about ${wait(-next)}.` : "The next tick is due now."));
}

/* Agent sessions that no worker started, or "". */
function others(x) {
  const parts = ["delegated", "interactive", "other"].filter((k) => isNum(x?.[k]) && x[k] > 0).map((k) => `${count(x[k])} ${k}`);
  return parts.length ? `Agent sessions outside the workers: ${parts.join(", ")}.` : "";
}

function nowSection(c) {
  const now = c.snap.now;
  if (!Array.isArray(now?.agents)) return section("Now", null, notRecorded("Not recorded", "The running agents are not known."));
  const agents = list(now.agents);
  const { polls } = c.snap;
  const running = `${agents.length || "no"} agent${agents.length === 1 ? "" : "s"} running`;
  return section("Now", h("span", { class: "mut" }, running + (c.stale ? " when the data stopped" : "")),
    h("div", { class: "now" },
      agents.length ? h("div", null, agentTable(c, agents)) : idlePanel(c),
      h("div", { class: "cap" },
        [["Run slots", now.run_slots], ["Gate slots", now.gate_slots]].map(([name, x]) =>
          [h("span", null, name + " ", h("b", { class: "num" }, slotText(x))), pips(x?.used, x?.total)]),
        h("span", { class: "mut sm wide" }, "Lanes in use"),
        list(now.lanes).map((l) => [
          h("span", null, l.repo ?? "?", l.state && l.state !== "ok" ? h("span", { class: "mut" }, " " + l.state) : null),
          pips(l.used, l.total)]),
        polls && h("span", { class: "mut sm wide num" },
          `Last 24 hours: ${plural(polls.count, "idle poll")}, ${plural(polls.errors, "run")} with an error.`,
          isNum(now.polling) && now.polling > 0 && ` Polls now: ${count(now.polling)}.`),
        others(now.others) && h("span", { class: "mut sm wide num" }, others(now.others)))));
}

const RECORDED_NOTE = { no: "Not recorded", partial: "Partly recorded" };
const partNote = (days) => days.some((d) => own(RECORDED_NOTE, d.recorded))
  && h("p", { class: "mut sm mt" }, "Dashed is a day that is not fully recorded.");

function flowSection(c) {
  const flow = c.snap.flow;
  const days = list(flow?.days);
  if (!days.length) return section("Flow", null, notRecorded("Not recorded", "There are no days to show."));
  const three = (d) => [["Issues worked", d.worked], ["PRs opened", d.opened], ["PRs merged", d.merged]]
    .map(([name, v]) => `${name} ${isNum(v) ? count(v) : "not recorded"}`);
  const total = (rows, name) => (rows.some((r) => isNum(r[name])) ? count(sum(rows.map((r) => r[name]))) : "unknown");
  const totals = (rows) => `${total(rows, "worked")} issues worked, ${total(rows, "opened")} PRs opened, ${total(rows, "merged")} merged`;

  // The 12 hours up to now, and more when there is something before them.
  // On a day with nothing recorded, a 0 for worked or opened means "not recorded".
  const now = byDate(days, c.today);
  const honest = (x) => (now?.recorded === "no" ? { ...x, worked: null, opened: null } : x);
  const hours = list(flow.hours).map(honest);
  const current = c.at === null ? 23 : Number(c.clock(c.at).slice(0, 2));
  const firstUsed = hours.find((x) => x.worked || x.opened || x.merged)?.hour ?? 23;
  const start = Math.max(0, Math.min(current - 11, firstUsed));
  const shown = hours.filter((x) => x.hour >= start && x.hour <= Math.max(current, start + 11));
  const hourSlots = shown.map((x) => {
    const name = String(x.hour).padStart(2, "0");
    return { ...x, label: x.hour % 3 === 0 ? name : null, tip: [`${name}:00 to ${name}:59`, ...three(x)] };
  });
  const daySlots = days.map((d) => ({ ...d, label: c.day(d.date), missing: own(RECORDED_NOTE, d.recorded) !== null,
    tip: [c.day(d.date), ...three(d), ...(own(RECORDED_NOTE, d.recorded) ? [RECORDED_NOTE[d.recorded]] : [])] }));
  const busy = hourSlots.filter((x) => x.worked || x.opened || x.merged).map((x) => x.tip);

  const repos = list(flow.repos).map(honest).toSorted((a, b) => (b.worked ?? 0) - (a.worked ?? 0) || (b.merged ?? 0) - (a.merged ?? 0));
  const most = Math.max(1, ...repos.flatMap((r) => list(r.merged_days)).filter(isNum));
  const rounds = sum(days.map((d) => d.rounds_landed));
  const col = (width, text, cls) => h("th", { scope: "col", class: cls, css: { width } }, text);
  return section("Flow", key(["h1", "Issues worked"], ["c2", "PRs opened"], ["c3", "PRs merged"]),
    h("div", { class: "two" },
      h("div", null, h("h3", null, "Per hour, today"), hourSlots.length
        ? flowChart(`Per hour today: ${totals(hours)}. ${speak(busy)}`, hourSlots) : notRecorded("Not recorded"),
        own(RECORDED_NOTE, now?.recorded) && h("p", { class: "mut sm mt" }, now.recorded === "no" ? "Worked and opened are not recorded today." : "Today is only partly recorded.")),
      h("div", null, h("h3", null, `Per day, ${plural(days.length, "day")}`),
        flowChart(`Per day for ${plural(days.length, "day")}: ${totals(days)}. ${speak(daySlots.map((d) => d.tip))}`, daySlots),
        partNote(days))),
    c.repos > 1 && repos.length > 0 && h("table", { class: "repos" + (repos.length > 5 ? " dense" : "") },
      h("thead", null, h("tr", null, col("28%", "Repo, today"), col("13%", "Worked", "r"), col("13%", "Opened", "r"),
        col("13%", "Merged", "r"), col("33%", "Merged per day", "in"))),
      h("tbody", null, repos.map((r) => h("tr", null, h("th", { scope: "row" }, r.repo ?? "?"),
        [r.worked, r.opened, r.merged].map((v) => h("td", { class: "r num" }, isNum(v) ? count(v) : "?")),
        h("td", { class: "in" }, sparkline(c, r, days, most)))))),
    h("p", { class: "mut sm mt2" }, finishedText(flow.finished_7d),
      rounds > 0 && ` ${plural(rounds, "build round")} landed in ${plural(days.length, "day")}.`));
}

/* Who merged, and what ended without a merge. */
function finishedText(f) {
  if (!isNum(f?.worker) || !isNum(f.person)) return "Merged is merged by the worker. A merge by a person is not in these numbers.";
  const unknown = list(f.unknown_repos);
  return [`Last 7 days: ${count(f.worker)} PRs merged by the worker, ${count(f.person)} by a person.`,
    isNum(f.closed) && f.closed > 0 && ` ${plural(f.closed, "issue")} closed with no merged PR.`,
    unknown.length > 0 && ` Merges by a person are not known yet in ${unknown.join(", ")}.`].filter(Boolean).join("");
}

function sparkline(c, repo, days, most) {
  const values = Array.isArray(repo.merged_days) ? repo.merged_days : [];
  if (!values.length) return h("span", { class: "mut" }, "not recorded");
  const tips = values.map((v, i) => [days[i] ? c.day(days[i].date) : "?", `PRs merged ${isNum(v) ? v : "not recorded"}`]);
  const step = 126 / values.length;
  return s("svg", { class: "spark", viewBox: "0 0 126 20", role: "img", tabindex: 0,
    "aria-label": `${repo.repo}, PRs merged per day: ${speak(tips.map(([d, t]) => [d, t.replace("PRs merged ", "")]))}`, tips },
    values.map((_, i) => s("rect", { class: "hit", x: step * i, width: step, height: 20 })),
    s("path", { class: "gr", d: "M2 19.5H124" }),
    values.map((v, i) => isNum(v) && v > 0 && bar("c3", step * (i + 0.5), 19, 19 - Math.max(1.5, (17 * v) / most), 10)));
}

function gateSentence(c, days, today) {
  // One sentence only when today and an earlier day both have a measured mean.
  const parts = [];
  const before = days.find((d) => d.date !== c.today && d.runs > 0 && isNum(d.gate_wait_s));
  if (isNum(today) && before) parts.push(`It was ${span(before.gate_wait_s)} on ${weekday(before.date, "long")}.`);
  const slots = c.snap.now?.gate_slots?.total;
  const lanes = list(c.snap.now?.lanes);
  if (isNum(slots) && slots > 0 && lanes.length && lanes.every((l) => isNum(l.total))) {
    parts.push(`${countWord(slots)} gate slot${slots === 1 ? " serves" : "s serve"} ${plural(sum(lanes.map((l) => l.total)), "lane")}.`);
  }
  return parts.length ? h("p", { class: "mut" }, parts.join(" ")) : null;
}

function bottleneckSection(c) {
  const b = c.snap.bottlenecks;
  const days = list(b?.days);
  const parts = [["agent_s", "Agent", "ca"], ["gate_wait_s", "Gate wait", "cw"], ["gate_s", "Gate", "cg"]];
  const measured = days.filter((d) => parts.some(([name]) => isNum(d[name])));
  const blocked = c.snap.blocked;
  const blockedList = Array.isArray(blocked) && h("div", { class: "cap num small tight" },
    h("b", null, "Blocked ticks, 24 hours"), h("b", null, count(sum(blocked.map((x) => x?.count)))),
    list(blocked).map((x) => [h("span", null, words(x.code)), h("span", null, count(x.count))]));
  if (!measured.length) {
    const lost = days.some((d) => own(RECORDED_NOTE, d.recorded)) || !days.length;
    return section("Bottlenecks", null, h("div", { class: "stack" },
      lost ? notRecorded("Phase times are not recorded", "The run journal has no phases for these runs. This splits when each phase is recorded.")
        : notRecorded("No runs to measure", `No agent and no gate ran in ${plural(days.length, "day")}.`),
      gateSentence(c, days, null), blockedList));
  }
  const mean = b.mean_7d;
  const hasMean = parts.every(([name]) => isNum(mean?.[name]));
  const queue = b.gate_wait ?? {};
  const today = byDate(days, c.today);
  const minutes = (v) => (v / 60).toFixed(1);
  const slots = days.map((d) => ({ ...d, label: c.day(d.date), missing: own(RECORDED_NOTE, d.recorded) !== null,
    tip: [c.day(d.date), ...(parts.some(([name]) => isNum(d[name]))
      ? [...parts.map(([name, text]) => `${text} ${isNum(d[name]) ? minutes(d[name]) + " min" : "not recorded"}`), plural(d.runs, "run")]
      : own(RECORDED_NOTE, d.recorded) ? [] : ["No runs"]), ...(own(RECORDED_NOTE, d.recorded) ? [RECORDED_NOTE[d.recorded]] : [])] }));
  const max = Math.max(...days.map((d) => sum(parts.map(([name]) => d[name])))) / 60;
  return section("Bottlenecks", key(...parts.map(([, text, cls]) => [cls, text])),
    h("div", { class: "two" },
      h("div", { class: "stack" },
        h("div", null, h("p", { class: "mut sm" }, "Gate wait per run, today"),
          isNum(queue.today_mean_s) ? h("p", { class: "big" }, span(queue.today_mean_s))
            : h("p", null, today?.recorded === "no" ? "Not recorded" : "No runs yet")),
        gateSentence(c, days, queue.today_mean_s),
        hasMean && h("div", { class: "cap num small" }, h("b", null, `Mean per run, ${plural(days.length, "day")}`),
          h("b", null, minutes(sum(parts.map(([name]) => mean[name]))) + " min"),
          parts.map(([name, text, cls]) => [swatch(cls, text), h("span", null, minutes(mean[name]))])),
        isNum(queue.median_s_7d) && isNum(queue.p95_s_7d) && h("div", { class: "cap num small tight" },
          h("b", null, `Gate wait, ${plural(days.length, "day")}`), h("span"),
          h("span", null, "Median"), h("span", null, span(queue.median_s_7d)),
          h("span", null, "95th percentile"), h("span", null, span(queue.p95_s_7d))),
        blockedList),
      h("div", null, h("h3", null, "Minutes per run, by day"),
        chart({ name: `Minutes per run by day, split into agent, gate wait and gate. ${speak(slots.map((d) => d.tip))}`,
          width: 326, height: Math.min(370, 210 + 20 * (c.repos > 1 ? c.repos : 0)), max, slots,
          draw(d, x, y, step, base) {
            let at = 0;
            return [d.missing && missing(x, step, base), parts.map(([name, , cls]) => {
              if (!isNum(d[name]) || d[name] <= 0) return null;
              const from = y(at) - (at > 0 ? 2 : 0);
              at += d[name] / 60;
              return bar(cls, x, from, Math.min(from - 1, y(at)), 22);
            })];
          } }),
        partNote(days))));
}

function qualitySection(c) {
  const q = c.snap.quality;
  const aside = h("span", { class: "mut" }, "issue runs finished, 7 days");
  const lost = isNum(q?.unrecorded) && q.unrecorded > 0;
  if (!isNum(q?.attempts) || !isNum(q.opened)) return section("Quality", aside, notRecorded("Not recorded"));
  const gate = q.first_gate;
  const extra = h("div", { class: "cap num small tight mt2" },
    isNum(q.errors) && q.all_attempts > 0 && [h("span", null, "Runs of any job that ended in an error"),
      h("span", null, `${count(q.errors)} of ${count(q.all_attempts)}`)],
    isNum(gate?.passed) && gate.ran > 0 && [h("span", null, "First gate passed"),
      h("span", null, `${count(gate.passed)} of ${count(gate.ran)}, ${Math.round((100 * gate.passed) / gate.ran)}%`)],
    isNum(gate?.repaired) && gate.ran > gate.passed && [h("span", null, "First gate failed, and the same run fixed it"),
      h("span", null, `${count(gate.repaired)} of ${count(gate.ran - gate.passed)}`)],
    lost && [h("span", null, "Runs with no recorded result"), h("span", null, count(q.unrecorded))],
    list(q.stops).length > 0 && [h("b", null, "Runs that asked for a person"),
      h("b", null, count(sum(list(q.stops).map((r) => r.count)))),
      list(q.stops).map((r) => [h("span", null, words(r.code)), h("span", null, count(r.count))])]);
  if (q.attempts === 0) {
    return section("Quality", aside, lost
      ? notRecorded("Results are not recorded", "The run journal does not say how these runs ended.")
      : notRecorded("No issue runs finished", "The result of each run shows here."), extra);
  }
  const reasons = list(q.reasons);
  const most = Math.max(1, ...reasons.map((r) => r.count).filter(isNum));
  return section("Quality", aside, h("div", { class: "two" },
    h("div", null, h("p", { class: "big" }, `${count(q.opened)} of ${count(q.attempts)}`),
      h("p", { class: "mut mt" }, `runs opened a PR, ${Math.round((100 * q.opened) / q.attempts)}%`),
      isNum(q.usage_limited) && q.usage_limited > 0 && h("p", { class: "mut sm mt2" },
        `${plural(q.usage_limited, "more run")} stopped on the usage limit. `,
        q.usage_limited === 1 ? "It keeps its try and does not count here." : "They keep their try and do not count here."),
      extra),
    h("div", { class: "res num" }, reasons.map((r) => [h("span", null, words(r.code)),
      h("i", { class: r.code === "opened" ? "ok" : null, css: { width: `${isNum(r.count) ? (100 * r.count) / most : 0}%` } }),
      h("span", { class: "r" }, count(r.count))]))));
}

function spendSection(c) {
  const spend = c.snap.spend;
  const days = list(spend?.days);
  if (!days.length) return section("Spend", null, notRecorded("Not recorded", "There are no costs to show."));
  const unsure = (d) => isNum(d.unknown_cost_runs) && d.unknown_cost_runs > 0;
  // A day is known when it has a cost, or when it has no run without one.
  const known = (d) => isNum(d.cost_usd) && !(unsure(d) && d.cost_usd === 0);
  const knownDays = days.filter(known).length;
  const total = spend.total_usd_7d;
  const sure = !days.some(unsure);
  const headline = !isNum(total) || !knownDays ? "cost not known"
    : knownDays < days.length ? `${dollars(total)} in ${knownDays} of ${days.length} days`
      : `${sure ? "" : "at least "}${dollars(total)} in ${plural(days.length, "day")}`;
  const today = byDate(days, c.today);
  const label = (d, i) => (i % 3 === 0 ? c.day(d.date) : null);
  const unknownRuns = (d) => (unsure(d) ? [`${plural(d.unknown_cost_runs, "run")} with no cost`] : []);

  const costSlots = days.map((d, i) => ({ ...d, label: label(d, i),
    tip: [c.day(d.date), known(d) ? `Cost ${dollars(d.cost_usd)}` : "Cost not known", ...unknownRuns(d)] }));
  const costChart = chart({ name: `Cost per day in dollars. ${speak(costSlots.map((d) => d.tip))}`, width: 206, height: 120, small: true,
    max: Math.max(...days.map((d) => (isNum(d.cost_usd) ? d.cost_usd : 0))), slots: costSlots,
    draw: (d, x, y, step, base) => [known(d) && bar("c3", x, base, y(d.cost_usd), 16),
      (unsure(d) || !known(d)) && question(x, known(d) ? y(d.cost_usd) : base)] });

  const each = (d) => (known(d) && isNum(d.cost_per_merged) ? d.cost_per_merged : null);
  const eachSlots = days.map((d, i) => ({ ...d, label: label(d, i),
    tip: [c.day(d.date), each(d) !== null ? `${dollars(each(d))} per merged PR` : known(d) ? "No merged PR" : "Cost not known",
      `PRs merged ${isNum(d.merged) ? d.merged : "not recorded"}`, ...unknownRuns(d)] }));
  const points = days.filter((d) => each(d) !== null).length;
  const eachChart = points < 2
    ? h("div", { class: "mt" }, notRecorded("No trend yet", knownDays < days.length
      ? `${countWord(days.length - knownDays)} of the ${days.length} days ${days.length - knownDays === 1 ? "has" : "have"} no known cost.`
      : "A trend needs two days with a merged PR."))
    : chart({ name: `Cost per merged PR by day, in dollars. ${speak(eachSlots.map((d) => d.tip))}`, width: 206, height: 120, small: true,
      max: Math.max(...days.map((d) => each(d) ?? 0)), slots: eachSlots,
      draw: () => null,
      after(x, y) {
        // The line joins only days that follow each other: a day with no value is a gap.
        const d = days.map((day, i) => (each(day) === null ? "" : `${i > 0 && each(days[i - 1]) !== null ? "L" : "M"}${x(i).toFixed(1)} ${y(each(day)).toFixed(1)}`)).join("");
        return [s("path", { class: "c3", "stroke-width": 2, "stroke-linejoin": "round", d }),
          days.map((day, i) => [each(day) !== null && s("circle", { class: "dot", cx: x(i), cy: y(each(day)), r: i === days.length - 1 ? 4.5 : 3 }),
            unsure(day) && question(x(i), each(day) === null ? y(0) : y(each(day)) - 2)])];
      } });

  const repos = list(spend.repos).filter((r) => isNum(r.cost_usd)).toSorted((a, b) => b.cost_usd - a.cost_usd);
  return section("Spend", h("span", { class: "mut num" }, headline),
    h("div", { class: "two three" },
      h("div", null, h("h3", null, "Cost per day"),
        h("p", { class: "num" }, h("b", null, today && known(today) ? dollars(today.cost_usd) : "Not known"), " ", h("span", { class: "mut" }, "today")),
        costChart, !sure && h("p", { class: "mut sm mt" }, "? is a day with a run that reported no cost.")),
      h("div", null, h("h3", null, "Cost per merged PR"),
        h("p", { class: "num" }, today && each(today) !== null ? [h("b", null, dollars(each(today))), " ", h("span", { class: "mut" }, "today")]
          : h("span", { class: "mut" }, today && !known(today) ? "not known today" : "no merged PR today")),
        eachChart),
      h("div", null, h("h3", null, "Tokens, 7 days"), tokenPanel(spend.tokens_7d))),
    c.repos > 1 && repos.length > 0 && h("div", { class: "mt2" }, h("h3", null, "Cost per repo, 7 days"),
      h("div", { class: "by num" }, repos.map((r) => h("span", null, h("span", null, r.repo ?? "?"), h("span", null, repoCost(r)))))),
    h("p", { class: "mut sm mt2" }, "Dollars are what the CLI reports. The bill can differ."));
}

/* A repo with a run of unknown cost spent more than the known dollars, also when those are 0. */
const repoCost = (r) => (!(r.unknown_cost_runs > 0) ? dollars(r.cost_usd) : r.cost_usd > 0 ? `${dollars(r.cost_usd)} + ?` : "?");

function tokenPanel(t) {
  const classes = [["cache_read", "Cache read", "c1"], ["cache_write", "Cache write", "c2"], ["input", "Input", "c25"], ["output", "Output", "c3"]];
  if (!t || !classes.some(([name]) => isNum(t[name]))) {
    return h("div", { class: "mt" }, notRecorded("Not recorded", "The run journal has no tokens for these runs."));
  }
  const values = classes.map(([name]) => (isNum(t[name]) ? t[name] : 0));
  const total = sum(values);
  const used = values.filter((v) => v > 0).length;
  // Each class that has tokens stays visible: 1.5 units, then its share of the rest.
  const room = 100 - used * 1.5 - Math.max(0, used - 1);
  let at = 0;
  return [h("p", { class: "num" }, h("b", null, tokens(total))),
    s("svg", { class: "tokens", viewBox: "0 0 100 8", preserveAspectRatio: "none", "aria-hidden": "true" },
      values.map((v, i) => {
        if (v <= 0) return null;
        const from = at;
        at = from + 1.5 + (room * v) / total + 1;
        return s("path", { class: classes[i][2], "stroke-width": 8, d: `M${from.toFixed(2)} 4H${(at - 1).toFixed(2)}` });
      })),
    h("div", { class: "cap num small tight" }, classes.map(([name, text, cls]) =>
      [swatch(cls, text), h("span", { title: isNum(t[name]) ? count(t[name]) : null }, isNum(t[name]) ? tokens(t[name]) : "?")])),
    isNum(t.unknown_runs) && t.unknown_runs > 0 && h("p", { class: "mut sm mt" }, `${plural(t.unknown_runs, "run")} reported no tokens.`)];
}

/* ---------- Setup page ---------- */

const STATUS = { done: ["Done", "ok"], fix: ["Fix", "fix"], optional: ["Optional", "na"], unknown: ["Unknown", "na"] };
const tally = (checks) => {
  const n = (status) => checks.filter((x) => x.status === status).length;
  return { done: n("done"), fix: n("fix"), unknown: n("unknown"), all: checks.length - n("optional") };
};
const setupChecks = (snap) => list(snap?.setup?.groups).flatMap((g) => list(g.checks));

function setupPage(c) {
  const groups = list(c.snap.setup?.groups);
  if (!groups.length) return section("Setup", null, notRecorded("Not recorded", "The setup checks are not known."));
  const all = tally(setupChecks(c.snap));
  const lead = [all.fix === 0 ? "Nothing needs a fix." : `${countWord(all.fix)} item${all.fix === 1 ? " needs" : "s need"} a fix.`,
    all.unknown > 0 && `${countWord(all.unknown)} cannot be checked from here.`,
    "This page runs nothing: copy the command into a terminal. One click selects it."].filter(Boolean).join(" ");
  return [h("section", null, h("p", { class: "big" }, `${all.done} of ${all.all} done`), h("p", { class: "mut mt" }, lead)),
    groups.map((g) => safe(g.name ?? "Checks", () => {
      const checks = list(g.checks);
      const n = tally(checks);
      const col = (width, text) => h("th", { scope: "col", css: { width } }, text);
      return section(g.name ?? "Checks", h("span", { class: "mut num" }, `${n.done} of ${n.all} done`),
        h("div", { class: "scroll" }, h("table", { class: "setup" },
          h("thead", null, h("tr", null, col("11%", "Status"), col("47%", "Check"), col("42%", "Command"))),
          h("tbody", null, checks.map((x) => {
            const [text, cls] = own(STATUS, x.status) ?? [String(x.status ?? "Unknown"), "na"];
            return h("tr", null, h("td", null, h("span", { class: "st " + cls }, mark(own(STATUS, x.status) ? x.status : "unknown"), text)),
              h("th", { scope: "row" }, x.text ?? "?", x.detail && [h("br"), h("span", { class: "mut" }, x.detail)]),
              h("td", null, x.command && h("code", { class: "cmd" + (x.status === "fix" ? " do" : "") }, x.command)));
          })))));
    }))];
}

/* ---------- Page ---------- */

const onSetup = location.pathname.replace(/\/+$/, "") === "/setup";
const state = { snap: null, failed: false, changedAt: 0 };

/* One section that fails shows a message. The others still draw. */
function safe(name, draw) {
  try {
    return draw();
  } catch (error) {
    console.error(`${name}:`, error);
    return section(name, null, notRecorded("Cannot show this section", "Its data is not in the expected form."));
  }
}

function header(snap, c) {
  const fix = tally(setupChecks(snap)).fix;
  const link = (href, text, current) => h("a", { href, "aria-current": current ? "page" : null }, text);
  const when = c?.at != null ? c.clock(c.at) : null;
  return h("header", { class: "top" }, h("h1", null, "Agent factory"),
    h("nav", { "aria-label": "Pages" }, link("/", "Dashboard", !onSetup), link("/setup", fix ? `Setup, ${fix} to fix` : "Setup", onSetup)),
    c && h("p", { class: "mut sm push num" }, "Read-only.",
      when && (c.stale ? ` Last data ${when}` : ` Updated ${when}, every ${span(period() / 1000)}`)));
}

function footer(c) {
  const { team, commit, timezone, bad_lines: bad } = c.snap;
  const from = time(c.snap.recorded_from);
  const box = (name, value) => value && h("dl", null, h("dt", null, name), h("dd", null, value));
  return h("footer", { class: "tb" },
    team && h("p", { class: "maker" }, String(team).split(/\s+/).map((word, i) => [i > 0 && h("br"), word])),
    box("Page", onSetup ? "Setup, 2 of 2" : "Dashboard, 1 of 2"), box("Commit", commit), box("Time zone", timezone),
    box("Records since", from !== null && c.date(from)),
    box("Journal lines not readable", isNum(bad) && bad > 0 && count(bad)));
}

function lateRow(c) {
  if (!c.stale) return null;
  // Both are measured on this machine. The second one is for a server clock that is ahead.
  const old = Math.max(Date.now() - (c.at ?? Infinity), Date.now() - state.changedAt) / 1000;
  return h("div", { class: "late", role: "status" },
    h("b", null, `Data is stale. Last data was ${old < 60 ? "less than 1 min" : age(old)} ago${c.at === null ? "" : `, at ${c.hm(c.at)}`}.`),
    h("span", null, "This page is not live. ", state.failed
      ? ["The dashboard server does not answer. Start it again: ", h("code", null, "bin/dashboard")]
      : ["Check the watcher: ", h("code", null, "bin/org-watch status")]));
}

function render() {
  const { snap } = state;
  const c = snap && context(snap, state.failed || snap.stale === true);
  const page = h("div", { id: "app" });
  if (!c) {
    page.append(header(null, null), h("main", null, h("p", { class: "calm" }, state.failed
      ? ["No data yet. The dashboard server does not answer. Start it: ", h("code", null, "bin/dashboard")] : "Loading")));
  } else {
    fill(page, null, [safe("Header", () => header(snap, c)), safe("Age of the data", () => lateRow(c)),
      h("main", { class: c.stale ? "old" : null }, onSetup ? safe("Setup", () => setupPage(c)) : [
        safe("Needs attention", () => attention(c)), safe("Now", () => nowSection(c)),
        h("div", { class: "cols" }, safe("Flow", () => flowSection(c)), safe("Bottlenecks", () => bottleneckSection(c)),
          safe("Quality", () => qualitySection(c)), safe("Spend", () => spendSection(c)))]),
      safe("About this page", () => footer(c))]);
  }
  morph(document.getElementById("app"), page);
  document.title = onSetup ? "Agent factory, setup" : "Agent factory";
  if (tip.svg) showTip(tip.svg, tip.index);
}

/* ---------- Exact values: hover, touch, or focus and the arrow keys ---------- */

const tip = { svg: null, index: 0 };

function showTip(svg, index) {
  const box = document.getElementById("tip");
  for (const rect of document.querySelectorAll(".hit.on")) rect.classList.remove("on");
  const lines = svg?.isConnected ? svg.tips?.[index] : null;
  const hit = lines && svg.querySelectorAll(".hit")[index];
  tip.svg = hit ? svg : null;
  box.hidden = !hit;
  if (!hit) return;
  tip.index = index;
  hit.classList.add("on");
  const next = h("div", null, h("b", null, lines[0]), lines.slice(1).map((line) => h("span", null, line)));
  if (box.textContent !== next.textContent) box.replaceChildren(...next.childNodes);
  const at = hit.getBoundingClientRect();
  const left = at.left + at.width / 2 - box.offsetWidth / 2;
  const above = at.top - box.offsetHeight - 6;
  box.style.left = `${Math.max(4, Math.min(left, document.documentElement.clientWidth - box.offsetWidth - 4))}px`;
  box.style.top = `${above >= 4 ? above : at.bottom + 6}px`;
}

const focusedChart = () => (document.activeElement?.tips && document.activeElement.matches(":focus-visible") ? document.activeElement : null);
document.addEventListener("pointerover", (event) => {
  const hit = event.target.closest?.(".hit");
  if (hit) showTip(hit.ownerSVGElement, [...hit.ownerSVGElement.querySelectorAll(".hit")].indexOf(hit));
  else if (tip.svg && tip.svg !== focusedChart()) showTip(null);
});
document.addEventListener("focusin", (event) => {
  if (event.target.tips && event.target.matches(":focus-visible")) showTip(event.target, event.target.tips.length - 1);
});
document.addEventListener("focusout", () => showTip(null));
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") return showTip(null);
  const svg = event.target.tips ? event.target : null;
  const last = svg ? svg.tips.length - 1 : 0;
  const from = tip.svg === svg ? tip.index : last;
  const to = { ArrowLeft: from - 1, ArrowRight: from + 1, Home: 0, End: last }[event.key];
  if (!svg || to === undefined || event.metaKey || event.ctrlKey || event.altKey) return;
  event.preventDefault();
  showTip(svg, Math.max(0, Math.min(last, to)));
});
document.addEventListener("scroll", () => { if (tip.svg) showTip(tip.svg, tip.index); }, { capture: true, passive: true });

/* ---------- Data ---------- */

const period = () => 1000 * Math.min(3600, Math.max(2, isNum(state.snap?.refresh_s) ? state.snap.refresh_s : 10));
let timer = 0;
let busy = false;

async function poll() {
  if (busy) return; // never two requests at the same time
  busy = true;
  clearTimeout(timer);
  try {
    const answer = await fetch("/api/snapshot", { cache: "no-store", signal: AbortSignal.timeout(20000) });
    if (!answer.ok) throw new Error(`HTTP ${answer.status}`);
    const snap = await answer.json();
    if (typeof snap !== "object" || snap === null || Array.isArray(snap)) throw new Error("not a snapshot");
    if (!state.snap || snap.generated_at !== state.snap.generated_at) state.changedAt = Date.now();
    state.snap = snap;
    state.failed = false;
  } catch {
    state.failed = true; // the last data stays, in the stale state
  }
  busy = false;
  timer = setTimeout(poll, period());
  render();
}
document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
poll();
