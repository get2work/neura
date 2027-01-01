// The Requests tab's tally of tokens over the last day, 30 days and all time (GET /usage/tokens), from Neura's own record.

import { get } from "./api.js";
import { el, fill, setText, fmtInt, fmtDate, fmtFull, plural } from "./dom.js";

const WINDOWS = [["24h", "Last 24 hours"], ["30d", "Last 30 days"], ["all", "All time"]];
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
  const body = el("div");
  const node = el("section", { class: "token-totals", "aria-labelledby": "token-totals-title", hidden: true },
    el("div", { class: "section-head" }, el("h3", { id: "token-totals-title", text: "Tokens" }),
      el("span", { class: "muted small", text: "As Qwen reported them, for all accounts. Only requests to Qwen are counted." }), note, el("span", { class: "spacer" }), exactButton),
    body);

  function count(n) {
    if (typeof n !== "number") return el("span", { class: "token-none", text: "Not reported" });
    return el("span", { title: `${fmtInt(n)} tokens`, text: exact ? fmtInt(n) : shortCount(n) });
  }

  function cell(key, label, totals) {
    // 0 only because nobody told. With a sum, each request can still have a send that is missing in it.
    const told = (n, unknown) => (!n && unknown > 0 && unknown === totals.requests ? null : n);
    const since = key === "all" && data.since ? el("span", { class: "muted small", title: fmtFull(data.since), text: ` since ${fmtDate(data.since)}` }) : null;
    return el("div", { class: "token-window", role: "group", "aria-label": label },
      el("div", { class: "token-window-head" }, el("span", {}, el("strong", { text: label }), since),
        el("span", { class: "muted small num", text: plural(totals.requests, "request") })),
      el("dl", { class: "token-figures num" },
        el("div", {}, el("dt", { text: "Sent" }), el("dd", { class: "token-value" }, count(told(totals.sent, totals.sent_unknown))),
          el("dd", { class: "token-cached" }, "of which cached: ", count(totals.cached))),
        el("div", {}, el("dt", { text: "Received" }), el("dd", { class: "token-value" }, count(told(totals.received, totals.received_unknown))))),
      el("div", { class: "inline-note num", text: gaps(totals) ?? "" }));
  }

  function nothing([text, link]) {
    return el("p", { class: "callout" }, text, link ? el("a", { class: "btn-link", href: "#settings/QWEN_PROXY_SEND_LOG", text: link }) : null);
  }

  function draw() {
    const shown = data.enabled === false ? [] : WINDOWS.filter(([name]) => data.windows?.[name]);
    node.hidden = data.enabled !== false && !shown.length;
    const key = JSON.stringify([data, exact]);
    if (key === drawn) return; // a read without news must not take the focus or a selection
    exactButton.hidden = !shown.some(([name]) => ["sent", "received", "cached"].some((field) => data.windows[name][field] >= SHORT_FROM));
    fill(body, data.enabled === false ? nothing(NONE[data.reason] ?? UNKNOWN) : el("div", { class: "token-windows" }, shown.map(([name, label]) => cell(name, label, data.windows[name]))));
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
