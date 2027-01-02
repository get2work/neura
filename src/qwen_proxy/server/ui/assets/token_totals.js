// The Requests tab's tally of tokens (GET /usage/tokens): each used provider over the last day, 30 days and all time, from Neura's own record.

import { get } from "./api.js";
import { el, fill, setText, fmtInt, fmtDate, fmtFull, plural } from "./dom.js";
import { stacked } from "./history.js";

const WINDOWS = [["24h", "Last 24 hours"], ["30d", "Last 30 days"], ["all", "All time"]];
const NAMES = { __proto__: null, qwen: "Qwen", freebuff: "Freebuff", local: "Local models" };
const COUNTS = ["requests", "sent", "received", "cached", "sent_unknown", "received_unknown", "cached_unknown"];
const EVERY_MS = 60_000; // the query covers the whole record, so not at every poll of the requests
const SHORT_FROM = 10_000;
const UNITS = [[1e9, "B"], [1e6, "M"], [1e3, "k"]];

// Why there are none (`reason`), as [sentence, link to the setting]. Without a reason the page does not guess one.
const NONE = {
  __proto__: null,
  off: ["The record of sends is switched off, so tokens are not counted. ", "Turn on QWEN_PROXY_SEND_LOG in Settings"],
  unreadable: ["The record of sends could not be read right now, so there are no totals. This page tries again every minute."],
};
const UNKNOWN = ["There are no token totals at the moment."];

/** 1.2M for 1,234,567. Not fmtTokens, whose binary units are for context sizes: 1,048,576 tokens sent are not "1M". */
export function shortCount(n) {
  if (n < SHORT_FROM) return fmtInt(n);
  const [size, unit] = UNITS.find(([from]) => n >= from * 0.99995); // 999,950 rounds to 1M, not to 1000k
  return `${+(n / size).toFixed(1)}${unit}`;
}

/** Which numbers are too low because some requests did not report theirs, in one line; null when none is. */
function gaps({ sent_unknown: sent = 0, received_unknown: received = 0, cached_unknown: cached = 0, cached: known }) {
  const missing = [...(sent === received ? [["tokens", sent]] : [["tokens sent", sent], ["tokens received", received]]),
    // Without any cached count its place says so already.
    ["cached tokens", known !== null && cached > Math.max(sent, received) ? cached : 0]].filter(([, n]) => n > 0);
  if (missing.length < 2) return missing.length ? `${plural(missing[0][1], "request")} did not report ${missing[0][0]}` : null;
  return `Requests that did not report: ${missing.map(([what, n]) => `${what} ${fmtInt(n)}`).join(", ")}`;
}

/** One period of all providers together. A number nobody reported stays null. */
function sum(all) {
  return Object.fromEntries(COUNTS.map((field) => {
    const known = all.map((totals) => totals[field]).filter((n) => typeof n === "number");
    return [field, known.length ? known.reduce((a, b) => a + b, 0) : null];
  }));
}

/** The used providers. An older server counts only Qwen and does not name it. */
const providersOf = (data) => (Array.isArray(data.providers) ? data.providers : data.windows ? [{ id: "qwen", since: data.since, windows: data.windows }] : []);

export function createTokenTotals() {
  let exact = false;
  let data = null;
  let drawn = null;
  let asked = -Infinity;
  let reading = false;

  const note = el("span", { class: "inline-note" });
  const exactButton = el("button", { class: "btn btn-sm", type: "button", "aria-pressed": "false", text: "Exact numbers", hidden: true, onclick: () => {
    exact = !exact;
    exactButton.setAttribute("aria-pressed", String(exact));
    draw();
  } });
  const about = el("span", { class: "muted small" });
  const body = el("div");
  const node = el("section", { class: "token-totals", "aria-labelledby": "token-totals-title", hidden: true },
    el("div", { class: "section-head" }, el("h3", { id: "token-totals-title", text: "Tokens" }),
      about, note, el("span", { class: "spacer" }), exactButton),
    body);

  function figure(n, unit, ...below) {
    return el("div", {}, typeof n === "number"
      ? el("span", { class: "token-figure", title: `${fmtInt(n)} tokens` }, el("span", { class: "token-value", text: show(n) }), ` ${unit}`)
      : el("span", { class: "token-figure", text: `${unit} not reported` }), below);
  }

  const show = (n) => (exact ? fmtInt(n) : shortCount(n));

  function cell(label, totals) {
    if (!totals || !COUNTS.some((field) => totals[field])) return el("td", { "data-label": label }, el("span", { class: "token-figure", text: totals ? "No requests" : "Not reported" }));
    // 0 only because nobody told. With a sum, each request can still have a send that is missing in it.
    const told = (n, unknown) => (!n && unknown > 0 && unknown === totals.requests ? null : n);
    const { cached } = totals;
    return el("td", { "data-label": label },
      el("div", { class: "token-figures" },
        figure(told(totals.sent, totals.sent_unknown), "sent", typeof cached === "number"
          ? el("span", { class: "cell-sub", title: `${fmtInt(cached)} tokens`, text: `${show(cached)} of it cached` })
          : el("span", { class: "cell-sub", text: "cached not reported" })),
        figure(told(totals.received, totals.received_unknown), "received", el("span", { class: "cell-sub", text: plural(totals.requests, "request") }))),
      el("div", { class: "inline-note", text: gaps(totals) ?? "" }));
  }

  function table(providers, total, periods) {
    const row = (name, since, windows) => el("tr", {},
      el("th", { scope: "row" }, name, since ? el("span", { class: "cell-sub", title: fmtFull(since), text: `counted since ${fmtDate(since)}` }) : null),
      periods.map(([period, label]) => cell(label, windows[period])));
    return el("div", { class: "table-wrap" }, stacked(el("table", { class: `token-table num${exact ? " is-exact" : ""}`, "aria-labelledby": "token-totals-title" },
      el("thead", {}, el("tr", {}, el("th", { scope: "col", text: "Provider" }), periods.map(([, label]) => el("th", { scope: "col", text: label })))),
      el("tbody", {}, providers.map(({ id, since, windows }) => row(NAMES[id] ?? id, since, windows ?? {}))),
      total ? el("tfoot", {}, row("Total", null, total)) : null)));
  }

  function nothing([text, link]) {
    return el("p", { class: "callout" }, text, link ? el("a", { class: "btn-link", href: "#settings/QWEN_PROXY_SEND_LOG", text: link }) : null);
  }

  function draw() {
    const off = data.enabled === false;
    const providers = off ? [] : providersOf(data);
    const periods = WINDOWS.filter(([name]) => providers.some(({ windows }) => windows?.[name]));
    const total = providers.length > 1 ? Object.fromEntries(periods.map(([name]) => [name, sum(providers.map(({ windows }) => windows?.[name]).filter(Boolean))])) : null;
    const unused = !off && Array.isArray(data.providers) && !data.providers.length;
    node.hidden = !off && !unused && !periods.length;
    const key = JSON.stringify([data, exact]);
    if (key === drawn) return; // a read without news must not take the focus or a selection
    exactButton.hidden = ![...providers.map(({ windows }) => windows), total].some((windows) => periods.some(([name]) => ["sent", "received", "cached"].some((field) => windows?.[name]?.[field] >= SHORT_FROM)));
    setText(about, off || unused ? "" : Array.isArray(data.providers) ? "As each provider reported them, for all accounts." : "As Qwen reported them, for all accounts. Only requests to Qwen are counted.");
    fill(body, off ? nothing(NONE[data.reason] ?? UNKNOWN)
      : unused ? el("p", { class: "token-unused muted small", text: "No tokens counted yet. Each provider shows up here with its first request." })
      : table(providers, total, periods));
    drawn = key;
  }

  /** Reads and draws it when the last read is old enough. An older server (404) leaves it out. Never throws. */
  async function refresh() {
    if (reading || Date.now() - asked < EVERY_MS) return;
    reading = true;
    asked = Date.now();
    try {
      const fresh = await get("/usage/tokens");
      if (fresh.enabled === false && fresh.reason === "unreadable" && data?.windows) {
        node.hidden = false;
        setText(note, "Not updated: the record could not be read. These totals are from before.");
        return;
      }
      data = fresh;
      draw();
      setText(note, "");
    } catch (error) {
      node.hidden = error.status === 404;
      // 403: only trusted visitors get them, and the server says so.
      setText(note, error.status === 403 ? error.message : drawn ? `Not updated: ${error.message}` : `Could not read the totals: ${error.message}`);
    } finally {
      reading = false;
    }
  }

  return { node, refresh };
}
