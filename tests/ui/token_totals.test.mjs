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
const report = (all = {}, more = {}) => ({ enabled: true, since: SINCE,
  windows: { "24h": totals({ requests: 1, sent: 950, received: 20, cached: 0 }), "30d": totals(), all: totals({ requests: 1312, sent: 2_500_000_000, ...all }) }, ...more });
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
  const cells = () => node.querySelectorAll(".token-window").map((cell) => cell.textContent);
  return Object.assign(page, { tab, panel, node, polls, cells });
}

test("the three periods with short numbers, cached as a part of sent, and the exact ones on demand", async (t) => {
  const page = await open(t, () => report());
  assert.equal(page.node.hidden, false);
  assert.deepEqual(page.cells(), [
    "Last 24 hours1 requestSent950of which cached: 0Received20",
    "Last 30 days10 requestsSent1.2Mof which cached: 800kReceived45.3k",
    `All time since ${fmtDate(SINCE)}${fmtInt(1312)} requestsSent2.5Bof which cached: 800kReceived45.3k`,
  ]);
  assert.ok(page.node.querySelectorAll("span").some((node) => node.title === `${fmtInt(1_234_567)} tokens`));
  const button = page.node.querySelector("button");
  button.click();
  assert.equal(button.getAttribute("aria-pressed"), "true");
  assert.equal(page.cells()[1], `Last 30 days10 requestsSent${fmtInt(1_234_567)}of which cached: ${fmtInt(800_000)}Received${fmtInt(45_300)}`);
  button.click();
  assert.match(page.cells()[1], /Sent1\.2M/);
});

test("short numbers round to the unit they reach, in thousands and not in 1024s", () => {
  assert.deepEqual([0, 9999, 10_000, 999_949, 999_950, 1_048_576, 999_950_000, 2_500_000_000].map(shortCount),
    ["0", fmtInt(9999), "10k", "999.9k", "1M", "1M", "1B", "2.5B"]);
  assert.equal(shortCount(131_072), "131.1k");
});

test("cached that nobody reported says so and is not 0", async (t) => {
  const page = await open(t, () => report({ cached: null, cached_unknown: 1312 }));
  assert.match(page.cells()[2], /of which cached: Not reportedReceived45\.3k$/);
});

test("requests that did not report are counted, together when the same ones left out both", async (t) => {
  const page = await open(t, () => report({ sent_unknown: 12, received_unknown: 12, cached_unknown: 12 }));
  assert.match(page.cells()[2], /45\.3k12 requests did not report tokens$/);
  assert.doesNotMatch(page.cells()[1], /did not report/);
  page.answer = () => report({ sent_unknown: 1, received_unknown: 3, cached_unknown: 40 });
  await page.polls(12);
  assert.match(page.cells()[2], /45\.3kRequests that did not report: tokens sent 1, tokens received 3, cached tokens 40$/);
  page.answer = () => report({ cached_unknown: 1 });
  await page.polls(12);
  assert.match(page.cells()[2], /45\.3k1 request did not report cached tokens$/);
  page.answer = () => report({ sent: 0, sent_unknown: 1312, received_unknown: 0 });
  await page.polls(12);
  assert.match(page.cells()[2], /SentNot reportedof which/, "0 would say that nothing was sent");
  page.answer = () => report({ sent: 70, sent_unknown: 1312, received_unknown: 0 });
  await page.polls(12);
  assert.match(page.cells()[2], /Sent70of which/, "each request had a send that told and one that did not");
});

const without = (reason) => () => ({ enabled: false, since: null, windows: null, ...(reason === undefined ? {} : { reason }) });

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
  assert.match(page.cells()[2], /Received7$/);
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
  assert.match(page.cells()[2], /Received7$/);
});
