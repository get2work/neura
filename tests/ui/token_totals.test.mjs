// The Requests tab's tally of tokens (token_totals.js) over the shape of GET /ui/api/usage/tokens, through the real tab.
import { test } from "node:test";
import assert from "node:assert/strict";
import { load } from "./assets.mjs";

const { createRequests } = await load("requests.js");
const { shortCount } = await load("token_totals.js");
const { el, fmtInt, fmtDate } = await load("dom.js");

const idle = () => new Promise((resolve) => setImmediate(resolve));
const SINCE = "2026-09-03T08:00:00Z";
const totals = (more) => ({ requests: 10, sent: 1_234_567, received: 45_300, cached: 800_000, sent_unknown: 0, received_unknown: 0, cached_unknown: 0, ...more });
const LATER = "2026-12-30T08:00:00Z";
const windows = (day, month, all = month) => ({ "24h": day, "30d": month, all });
/** What an older server says: Qwen's numbers without a name. */
const old = (all = {}, more = {}) => ({ enabled: true, since: SINCE,
  windows: windows(totals({ requests: 1, sent: 950, received: 20, cached: 0 }), totals(), totals({ requests: 1312, sent: 2_500_000_000, ...all })), ...more });
const report = (all, ...others) => {
  const qwen = old(all);
  return { ...qwen, reason: null, providers: [{ id: "qwen", since: SINCE, windows: qwen.windows }, ...others] };
};
const nothing = totals({ requests: 0, sent: 0, received: 0, cached: null });
const freebuff = { id: "freebuff", since: LATER, windows: windows(totals({ requests: 2, sent: 3000, received: 500, cached: null, cached_unknown: 2 }), totals({ requests: 4, sent: 1_000_000, received: 700, cached: null, cached_unknown: 4 })) };
const local = { id: "local", since: LATER, windows: windows(nothing, totals({ requests: 1, sent: 900, received: 80, cached: 100 })) };
const failed = (status, message) => () => Response.json({ error: { message } }, { status });

/** The open tab with a fake clock. `answer` gives what /usage/tokens says and can be changed; `asked` counts its reads. */
async function open(t, answer) {
  const clock = t.mock.timers;
  clock.enable({ apis: ["setInterval", "setTimeout", "Date"], now: Date.parse("2026-12-31T12:00:00Z") });
  const page = { answer, asked: 0, requests: 0 };
  t.mock.method(globalThis, "fetch", async (url) => {
    if (url.startsWith("/ui/api/requests")) {
      page.requests++;
      return Response.json({ requests: [{ id: "r1", t: "2026-12-31T11:59:00Z", model: "qwen4-max", status: 200 }] });
    }
    if (url !== "/ui/api/usage/tokens") return Response.json({}, { status: 404 });
    page.asked++;
    const body = await page.answer();
    return body instanceof Response ? body : Response.json(body);
  });
  document.hidden = false;
  globalThis.window = el("div");
  globalThis.location = { hash: "#requests" };
  const panel = el("section");
  document.body.append(panel);
  const tab = createRequests(panel);
  t.after(() => {
    tab.hide();
    document.body.replaceChildren();
    delete globalThis.window;
    delete globalThis.location;
  });
  tab.show();
  await idle();
  await idle();
  const node = panel.querySelector(".token-totals");
  /** The next polls of the requests, 5 s apart. */
  const polls = async (count) => {
    for (let n = 0; n < count; n++) {
      clock.tick(5000);
      await idle();
      await idle();
    }
  };
  /** Each row as [name, 24 hours, 30 days, all time]; the total, if there is one, is the last. */
  const rows = () => [...node.querySelectorAll("tbody tr"), ...node.querySelectorAll("tfoot tr")].map((row) => [...row.children].map((cell) => cell.textContent));
  /** The periods of the first provider. */
  const cells = () => rows()[0]?.slice(1) ?? [];
  return Object.assign(page, { tab, panel, node, polls, rows, cells });
}

test("one provider: its name, the three periods with short numbers, cached as a part of sent, no total", async (t) => {
  const page = await open(t, () => report());
  assert.equal(page.node.hidden, false);
  assert.deepEqual(page.rows(), [[`Qwencounted since ${fmtDate(SINCE)}`,
    "950 sent0 of it cached20 received1 request",
    "1.2M sent800k of it cached45.3k received10 requests",
    `2.5B sent800k of it cached45.3k received${fmtInt(1312)} requests`]]);
  assert.equal(page.node.querySelector("tfoot"), null);
  assert.ok(page.node.querySelectorAll("span").some((node) => node.title === `${fmtInt(1_234_567)} tokens`));
  const button = page.node.querySelector("button");
  button.click();
  assert.equal(button.getAttribute("aria-pressed"), "true");
  assert.equal(page.cells()[1], `${fmtInt(1_234_567)} sent${fmtInt(800_000)} of it cached${fmtInt(45_300)} received10 requests`);
  button.click();
  assert.match(page.cells()[1], /^1\.2M sent/);
});

test("two providers are separate rows with a total that says what is missing in it", async (t) => {
  const page = await open(t, () => report({}, freebuff));
  assert.deepEqual(page.rows(), [
    [`Qwencounted since ${fmtDate(SINCE)}`, ...page.cells()],
    [`Freebuffcounted since ${fmtDate(LATER)}`, `${fmtInt(3000)} sentcached not reported500 received2 requests`,
      "1M sentcached not reported700 received4 requests", "1M sentcached not reported700 received4 requests"],
    ["Total", `${fmtInt(3950)} sent0 of it cached520 received3 requests2 requests did not report cached tokens`,
      "2.2M sent800k of it cached46k received14 requests4 requests did not report cached tokens",
      `2.5B sent800k of it cached46k received${fmtInt(1316)} requests4 requests did not report cached tokens`],
  ]);
});

test("three providers, and a period in which one was not used says so", async (t) => {
  const page = await open(t, () => report({}, freebuff, local));
  assert.deepEqual(page.rows().map(([name]) => name.replace(/counted.*/, "")), ["Qwen", "Freebuff", "Local models", "Total"]);
  assert.deepEqual(page.rows()[2].slice(1, 3), ["No requests", "900 sent100 of it cached80 received1 request"]);
  assert.match(page.rows()[3][1], /^3,?950 sent/);
  assert.match(page.rows()[3][2], /^2\.2M sent800\.1k of it cached46\.1k received15 requests/);
});

test("the table keeps its meaning for a screen reader where its rows are drawn as blocks", async (t) => {
  const page = await open(t, () => report({}, local));
  const roles = (selector) => page.node.querySelectorAll(selector).map((node) => [node.getAttribute("role"), node.getAttribute("scope")]);
  assert.equal(page.node.querySelector("table").getAttribute("role"), "table");
  assert.deepEqual(roles("thead th"), Array(4).fill(["columnheader", "col"]));
  assert.deepEqual(roles("tbody th"), Array(2).fill(["rowheader", "row"]));
  assert.deepEqual(roles("tfoot th"), [["rowheader", "row"]]);
  assert.equal(page.node.querySelector("tfoot").getAttribute("role"), "rowgroup");
  assert.deepEqual(page.node.querySelectorAll("tfoot td").map((cell) => cell.getAttribute("data-label")), ["Last 24 hours", "Last 30 days", "All time"]);
});

test("only a local model was used: no Qwen row and no total; a provider that is used later joins", async (t) => {
  const page = await open(t, () => ({ ...report(), providers: [local] }));
  assert.deepEqual(page.rows().map(([name]) => name), [`Local modelscounted since ${fmtDate(LATER)}`]);
  assert.equal(page.node.querySelector("button").hidden, true, "every number is exact already");
  const table = page.node.querySelector("table");
  await page.polls(12);
  assert.equal(page.node.querySelector("table"), table, "a read without news leaves it alone");
  page.answer = () => report({}, local);
  await page.polls(12);
  assert.deepEqual(page.rows().map(([name]) => name.replace(/counted.*/, "")), ["Qwen", "Local models", "Total"]);
  assert.equal(page.node.querySelector("button").hidden, false);
});

test("nobody was used yet: a sentence and no empty table", async (t) => {
  const page = await open(t, () => ({ ...report(), providers: [] }));
  assert.equal(page.node.hidden, false);
  assert.match(page.node.textContent, /No tokens counted yet\./);
  assert.doesNotMatch(page.node.textContent, /reported|switched off/);
  assert.equal(page.node.querySelector("table"), null);
  assert.equal(page.node.querySelector("button").hidden, true);
});

test("an older server without providers: its numbers are Qwen's, and it says that only those are counted", async (t) => {
  const page = await open(t, () => old());
  assert.deepEqual(page.rows().map(([name]) => name), [`Qwencounted since ${fmtDate(SINCE)}`]);
  assert.match(page.node.textContent, /Only requests to Qwen are counted\./);
  page.answer = () => report();
  await page.polls(12);
  assert.doesNotMatch(page.node.textContent, /Only requests to Qwen/);
});

test("large numbers, and a total that alone is long enough to be shortened", async (t) => {
  const some = (id, sent) => ({ id, since: LATER, windows: windows(totals({ sent, received: 1, cached: 0 }), totals({ sent, received: 1, cached: 0 })) });
  const page = await open(t, () => ({ ...report(), providers: [some("qwen", 6000), some("local", 6000)] }));
  assert.match(page.rows()[2][1], /^12k sent/);
  const button = page.node.querySelector("button");
  assert.equal(button.hidden, false);
  page.answer = () => ({ ...report(), providers: [some("qwen", 9_876_543_210_900), some("local", 1)] });
  await page.polls(12);
  assert.match(page.rows()[0][1], /^9876\.5B sent/);
  button.click();
  assert.ok(page.rows()[2][1].startsWith(`${fmtInt(9_876_543_210_901)} sent`));
});

test("short numbers round to the unit they reach, in thousands and not in 1024s", () => {
  assert.deepEqual([0, 9999, 10_000, 999_949, 999_950, 1_048_576, 999_950_000, 2_500_000_000].map(shortCount),
    ["0", fmtInt(9999), "10k", "999.9k", "1M", "1M", "1B", "2.5B"]);
  assert.equal(shortCount(131_072), "131.1k");
});

test("cached that nobody reported says so and is not 0", async (t) => {
  const page = await open(t, () => report({ cached: null, cached_unknown: 1312 }));
  assert.match(page.cells()[2], /sentcached not reported45\.3k received/);
});

test("requests that did not report are counted, together when the same ones left out both", async (t) => {
  const page = await open(t, () => report({ sent_unknown: 12, received_unknown: 12, cached_unknown: 12 }));
  assert.match(page.cells()[2], /requests12 requests did not report tokens$/);
  assert.doesNotMatch(page.cells()[1], /did not report/);
  page.answer = () => report({ sent_unknown: 1, received_unknown: 3, cached_unknown: 40 });
  await page.polls(12);
  assert.match(page.cells()[2], /requestsRequests that did not report: tokens sent 1, tokens received 3, cached tokens 40$/);
  page.answer = () => report({ cached_unknown: 1 });
  await page.polls(12);
  assert.match(page.cells()[2], /requests1 request did not report cached tokens$/);
  page.answer = () => report({ sent: 0, sent_unknown: 1312, received_unknown: 0 });
  await page.polls(12);
  assert.match(page.cells()[2], /^sent not reported/, "0 would say that nothing was sent");
  page.answer = () => report({ sent: 70, sent_unknown: 1312, received_unknown: 0 });
  await page.polls(12);
  assert.match(page.cells()[2], /^70 sent/, "each request had a send that told and one that did not");
});

const without = (reason) => () => ({ enabled: false, since: null, windows: null, providers: null, ...(reason === undefined ? {} : { reason }) });

test("a record that is off says so and links to the setting", async (t) => {
  const page = await open(t, without("off"));
  assert.equal(page.node.hidden, false);
  assert.match(page.node.textContent, /The record of sends is switched off.*Turn on QWEN_PROXY_SEND_LOG in Settings/);
  assert.equal(page.node.querySelector("a").href, "#settings/QWEN_PROXY_SEND_LOG");
  assert.equal(page.cells().length, 0);
  assert.equal(page.node.querySelector("button").hidden, true);
  page.answer = () => report();
  await page.polls(12);
  assert.equal(page.cells().length, 3);
});

test("a record that cannot be read does not read as switched off, and without a reason neither is claimed", async (t) => {
  const page = await open(t, without("unreadable"));
  assert.equal(page.node.hidden, false);
  assert.match(page.node.textContent, /could not be read right now, so there are no totals/);
  assert.doesNotMatch(page.node.textContent, /switched off|Turn on|Settings|Not updated/);
  assert.equal(page.node.querySelector("a"), null);
  for (const reason of [undefined, null, "new", "toString"]) {
    page.answer = without(reason);
    await page.polls(12);
    assert.match(page.node.textContent, /There are no token totals at the moment\./);
    assert.doesNotMatch(page.node.textContent, /off|could not be read|Settings/);
  }
  page.answer = without("off");
  await page.polls(12);
  page.answer = without("unreadable");
  await page.polls(12);
  assert.match(page.node.textContent, /could not be read right now/, "no numbers were shown, so none are from before");
  assert.doesNotMatch(page.node.textContent, /from before|switched off/);
});

test("a record that cannot be read any more keeps the numbers and says they are from before", async (t) => {
  const page = await open(t, () => report());
  const before = page.cells();
  page.answer = without("unreadable");
  await page.polls(12);
  assert.equal(page.asked, 2);
  assert.deepEqual(page.cells(), before);
  assert.match(page.node.textContent, /Not updated: the record could not be read\. These totals are from before\./);
  page.node.querySelector("button").click();
  assert.match(page.cells()[1], new RegExp(fmtInt(1_234_567)), "they can still be shown exactly");
  page.answer = () => report({ received: 7 });
  await page.polls(12);
  assert.match(page.cells()[2], /cached7 received/);
  assert.doesNotMatch(page.node.textContent, /from before/);
  page.answer = without("off");
  await page.polls(12);
  assert.equal(page.cells().length, 0);
  assert.match(page.node.textContent, /switched off/);
});

test("an older server without the route, or an answer without periods, leaves it out", async (t) => {
  const page = await open(t, () => Response.json({ detail: "Not Found" }, { status: 404 }));
  assert.equal(page.node.hidden, true);
  assert.equal(page.panel.querySelectorAll(".expander").length, 1, "the requests are there");
  page.answer = () => ({});
  await page.polls(12);
  assert.equal(page.asked, 2);
  assert.equal(page.node.hidden, true);
});

test("a read that fails keeps the last numbers and says so until one works; the requests go on", async (t) => {
  const page = await open(t, failed(500, "sends.db cannot be read"));
  assert.match(page.node.textContent, /Could not read the totals: sends\.db cannot be read/);
  page.answer = () => report();
  await page.polls(12);
  const before = page.cells();
  assert.equal(before.length, 3);
  assert.doesNotMatch(page.node.textContent, /Could not/);
  page.answer = failed(503, "sends.db is busy");
  await page.polls(12);
  assert.deepEqual(page.cells(), before);
  assert.match(page.node.textContent, /Not updated: sends\.db is busy/);
  assert.match(page.panel.querySelector(".live-note").textContent, /^Updated /);
  page.answer = () => report();
  await page.polls(12);
  assert.doesNotMatch(page.node.textContent, /Not updated/);
});

test("a visitor who may not see them reads why, once and not as a failure", async (t) => {
  const page = await open(t, failed(403, "The token totals are only shown to this computer."));
  assert.equal(page.node.querySelector(".inline-note").textContent, "The token totals are only shown to this computer.");
  assert.equal(page.cells().length, 0);
});

test("it is read once a minute, not at every poll or visit, and a slow one holds nothing up", async (t) => {
  const page = await open(t, () => report());
  await page.polls(11);
  assert.deepEqual([page.asked, page.requests], [1, 12]);
  page.tab.hide();
  page.tab.show();
  await idle();
  await idle();
  assert.equal(page.asked, 1);
  const slow = Promise.withResolvers();
  page.answer = () => slow.promise;
  await page.polls(2);
  assert.equal(page.asked, 2);
  const polled = page.requests;
  await page.polls(2);
  assert.deepEqual([page.asked, page.requests], [2, polled + 2]);
  slow.resolve(report({ received: 7 }));
  await idle();
  await idle();
  assert.match(page.cells()[2], /cached7 received/);
});
