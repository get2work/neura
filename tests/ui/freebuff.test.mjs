// The Freebuff card of the Providers tab (freebuff.js) over the View of GET /ui/api/freebuff, through the real tab.
import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { createProviders } = await load("providers.js");
const { el } = await load("dom.js");
const { clockText } = await load("limits.js");

const NOW = Date.parse("2027-01-01T12:00:00Z");
const idle = async () => { for (let n = 0; n < 4; n++) await new Promise((resolve) => setImmediate(resolve)); };
const view = (more) => ({ on: true, can_change: true, here: true, state: "ready", message: null, until: null, model: null, waiting: 0, visible: true,
  connected: [], confirmed: false, projects: [], last_error: null, ...more });
const refused = (status, code, message) => Response.json({ error: { code, message } }, { status });
const shown = (node) => {
  for (let at = node; at; at = at.parentNode) if (at.hidden) return false;
  return Boolean(node);
};

/** The open tab. `page.view` is what the server has; `page.write(body)` may answer a write; `page.routing` is GET /projects. */
async function open(t, first, routing = { header: true }) {
  const clock = t.mock.timers;
  clock.enable({ apis: ["setInterval", "setTimeout", "Date"], now: NOW });
  const page = { view: first, reads: 0, writes: [], write: null, routing };
  t.mock.method(globalThis, "fetch", async (url, { method, body }) => {
    const path = url.replace("/ui/api", "");
    if (path === "/session") return Response.json({ token: "test" });
    if (path === "/projects" && page.routing) return Response.json(page.routing);
    if (!path.startsWith("/freebuff")) return Response.json({}, { status: 404 });
    let answer = null;
    if (method === "GET") page.reads++;
    else {
      page.writes.push([method, path, JSON.parse(body)]);
      answer = await page.write?.(JSON.parse(body));
    }
    answer ??= page.view;
    return answer instanceof Response ? answer.clone() : Response.json(answer);
  });
  document.hidden = false;
  const panel = el("section");
  document.body.append(panel);
  const tab = createProviders(panel, { usage: {}, showModels() {} });
  t.after(() => {
    tab.hide();
    document.body.replaceChildren();
    document.activeElement = document.body;
  });
  tab.show();
  await idle();
  const card = panel.querySelector("#provider-freebuff");
  const wait = async (ms) => { clock.tick(ms); await idle(); };
  return Object.assign(page, {
    tab, panel, card, wait,
    box: card.querySelector("#freebuff-on"),
    asked: card.querySelector(".callout"),
    badge: () => card.querySelector(".badge").textContent,
    says: () => card.querySelector(".setup-outcome").textContent,
    button: (text, root = card) => root.querySelectorAll("button").find((node) => node.textContent.startsWith(text)),
    async press(node) { node.click(); await idle(); },
    async flip(on) {
      page.box.checked = on;
      page.box.dispatchEvent(new Event("change"));
      await idle();
    },
    async say(next) {
      page.view = view(next);
      await wait(60_000);
    },
  });
}

test("off at first: the warnings are open before the switch, and switching on sends just that", async (t) => {
  const page = await open(t, view({ on: false, state: "off", connected: null }));
  assert.ok(shown(page.card));
  assert.equal(page.badge(), "Off");
  assert.equal(page.box.checked, false);
  const about = page.card.querySelector("details");
  assert.ok(about.open);
  assert.match(about.textContent, /Before you switch it on.*ads and for training.*one account.*may still restrict.*ask them first.*Gmail, Slack, Notion, Custom MCP\) can act/);
  assert.ok(!shown(page.button("Open window")));
  assert.ok(!shown(page.asked));
  assert.deepEqual(page.writes, []);
  page.write = ({ on }) => (page.view = view({ on, state: "closed", connected: null }));
  await page.flip(true);
  assert.deepEqual(page.writes, [["PUT", "/freebuff", { on: true }]]);
  assert.equal(page.says(), "Switched on.");
  assert.equal(about.open, false);
  assert.ok(shown(page.button("Open window")));
  assert.ok(!shown(page.asked), "a closed window has no services to read");
});

test("a switch that is refused goes back and says why", async (t) => {
  const page = await open(t, view({ on: false, state: "off" }));
  page.write = () => refused(500, "config", "The setting could not be saved.");
  await page.flip(true);
  assert.equal(page.box.checked, false);
  assert.equal(page.says(), "The setting could not be saved.");
});

test("each state is one sentence, with the time only when Freebuff shows one", async (t) => {
  const page = await open(t, view());
  const until = NOW / 1000 + 5400;
  const time = clockText(until * 1000);
  for (const [more, badge, text] of [
    [{}, "Ready", "Freebuff is ready for requests."],
    [{ state: "busy" }, "Busy", "Freebuff is answering a request."],
    [{ state: "busy", message: "Somebody is using Freebuff's window, or an earlier answer still runs in it." }, "Busy", "Somebody is using Freebuff's window, or an earlier answer still runs in it."],
    [{ state: "limit", until, message: "A limit of Freebuff is reached." }, "Limit reached", `The limit of this Freebuff account is reached until ${time}.`],
    [{ state: "limit", until }, "Limit reached", `The limit of this Freebuff account is reached until ${time}.`],
    [{ state: "limit" }, "Limit reached", "The limit of this Freebuff account is reached, and Freebuff shows no time for its end."],
    [{ state: "queued", until }, "In their queue", `Freebuff makes requests wait in its own queue until ${time}.`],
    [{ state: "verification" }, "Needs you", "Freebuff asks for a verification, which you have to do yourself in its window."],
    [{ state: "banned", message: "Freebuff says that this account is blocked. Look in its window." }, "Restricted", "Freebuff says that this account is blocked. Look in its window."],
    [{ state: "banned" }, "Restricted", "Freebuff has restricted this account, so Neura sends it nothing."],
    [{ state: "unknown", message: "Freebuff's window does not answer." }, "Unknown", "Freebuff's window does not answer."],
    [{ state: "toString" }, "Unknown", "Neura does not recognise what the Freebuff window shows, so it sends nothing."],
  ]) {
    await page.say(more);
    assert.equal(page.badge(), badge);
    assert.equal(page.card.querySelector(".freebuff-part p[role=status]").textContent, text);
  }
  await page.say({ last_error: { message: "The Freebuff window is covered. Put it where it can be seen, or choose Open window. Nothing was sent.", at: NOW / 1000 } });
  assert.match(page.card.querySelector(".kv").textContent, /Last error.*The Freebuff window is covered\. Put it where it can be seen, or choose Open window\. Nothing was sent\./);
  await page.say({ state: "busy", model: "fbc/deepseek-flash-slow", waiting: 2, last_error: { message: "No answer in time.", at: NOW / 1000 } });
  assert.match(page.card.querySelector(".kv").textContent, /Last modelfbc\/deepseek-flash-slowWaiting2 requests.*Last error.*No answer in time\./);
});

test("signed out: the window is opened at the computer, and the card follows the sign-in quickly for a while", async (t) => {
  const page = await open(t, view({ state: "signed_out", connected: null }));
  assert.match(page.card.textContent, /Nobody is signed in to Freebuff\./);
  assert.ok(shown(page.card.querySelectorAll("span").find((node) => node.textContent === "Sign in to Freebuff in that window.")));
  assert.ok(!shown(page.asked));
  await page.wait(2000);
  assert.equal(page.reads, 1, "not quickly before the window was opened");
  await page.press(page.button("Open window"));
  assert.deepEqual(page.writes, [["POST", "/freebuff/open", {}]]);
  await page.wait(2000);
  assert.equal(page.reads, 2);
  page.view = view();
  await page.wait(2000);
  assert.equal(page.badge(), "Ready");
  await page.wait(2000);
  assert.equal(page.reads, 3);
  await page.wait(58_000);
  assert.equal(page.reads, 4);
  page.tab.hide();
  await page.wait(120_000);
  assert.equal(page.reads, 4, "nothing is read while another tab is open");
});

test("starting: the server's message when it has one, and the card looks again soon without a warning", async (t) => {
  const page = await open(t, view({ state: "starting", connected: null }));
  const text = () => page.card.querySelector(".freebuff-part p[role=status]").textContent;
  assert.equal(text(), "The Freebuff window is opening.");
  page.view = view({ state: "starting", connected: null, message: "Neura is reading which services are connected to Freebuff." });
  await page.wait(2000);
  assert.equal(text(), "Neura is reading which services are connected to Freebuff.");
  assert.ok(!shown(page.asked));
  page.view = view();
  await page.wait(2000);
  assert.equal(text(), "Freebuff is ready for requests.");
});

test("connected services: requests with tools are refused until exactly the shown list is confirmed", async (t) => {
  const page = await open(t, view({ connected: ["Gmail", "Slack"] }));
  assert.ok(shown(page.asked));
  assert.match(page.asked.textContent, /Gmail, Slack\..*refuses requests with tools until you confirm this list/);
  page.write = () => {
    page.view = view({ connected: ["Gmail", "Slack", "Notion"] });
    return refused(409, "stale", "Another list.");
  };
  await page.press(page.button("Confirm"));
  assert.deepEqual(page.writes.at(-1), ["POST", "/freebuff/confirm", { connected: ["Gmail", "Slack"] }]);
  assert.match(page.says(), /list has changed, so nothing was confirmed/);
  assert.match(page.asked.textContent, /Gmail, Slack, Notion\./);
  assert.ok(shown(page.asked));
  page.write = ({ connected }) => (page.view = view({ connected, confirmed: true }));
  await page.press(page.button("Confirm"));
  assert.deepEqual(page.writes.at(-1)[2], { connected: ["Gmail", "Slack", "Notion"] });
  assert.ok(!shown(page.asked));
  assert.match(page.card.querySelector(".kv").textContent, /Gmail, Slack, Notion \(confirmed\)/);
  await page.say({ connected: ["Gmail", "Slack", "Notion"], confirmed: true });
  assert.match(page.says(), /^Confirmed\./);
  await page.say({ connected: ["Gmail", "Slack", "Notion", "Mail"] });
  assert.ok(shown(page.asked));
  assert.equal(page.says(), "", "a new service takes the old word back");
});

test("a list that cannot be read is asked about too and confirmed as null; an empty one is not", async (t) => {
  const page = await open(t, view({ connected: null }));
  assert.ok(shown(page.asked));
  assert.match(page.asked.textContent, /does not know which services.*Open window makes it look again.*while Neura cannot read the list, it refuses requests with tools unless you confirm/);
  page.write = () => (page.view = view({ connected: null, confirmed: true }));
  await page.press(page.button("Confirm without a list"));
  assert.deepEqual(page.writes, [["POST", "/freebuff/confirm", { connected: null }]]);
  assert.ok(!shown(page.asked));
  await page.say({ connected: [] });
  assert.ok(!shown(page.asked));
});

test("projects: changing, adding and removing instructions, with the focus back on the project", async (t) => {
  const docs = { name: "docs", instructions: "Answer in English.", files: 3 };
  const page = await open(t, view({ projects: [docs, { name: "app", instructions: "", files: null }] }));
  const rows = () => page.card.querySelector(".freebuff-projects").children.map((node) => node.textContent);
  assert.match(rows()[0], /docs3 files.*Answer in English\.freebuff\/chat@docs/);
  assert.match(rows()[1], /^appChangeNo instructions/);
  page.write = ({ name, instructions }) => {
    const rest = page.view.projects.filter((project) => project.name !== name);
    return (page.view = view({ projects: instructions ? [...rest, { name, instructions, files: 0 }] : rest }));
  };
  const dialog = () => document.querySelector("dialog");
  const change = (name) => page.card.querySelectorAll("button").find((node) => node.dataset.project === name);
  await page.press(change("docs"));
  assert.equal(dialog().querySelectorAll("input").length, 0, "the name stays");
  assert.equal(dialog().querySelector("textarea").value, "Answer in English.");
  dialog().querySelector("textarea").value = "Answer in German.";
  await page.press(page.button("Save", dialog()));
  assert.deepEqual(page.writes, [["PUT", "/freebuff/project", { name: "docs", instructions: "Answer in German." }]]);
  assert.equal(dialog(), null);
  assert.equal(document.activeElement, change("docs"));

  await page.press(page.button("Add project"));
  const [name, text] = [dialog().querySelector("input"), dialog().querySelector("textarea")];
  for (const [typed, said] of [["", /name is needed/], ["a@b", /without =/], ["docs", /in the list already/], ["new one", /Enter the instructions/]]) {
    name.value = typed;
    await page.press(page.button("Add project", dialog()));
    assert.match(dialog().textContent, said);
  }
  assert.equal(page.writes.length, 1);
  text.value = "Be brief.";
  await page.press(page.button("Add project", dialog()));
  assert.deepEqual(page.writes.at(-1)[2], { name: "new one", instructions: "Be brief." });

  await page.press(change("docs"));
  dialog().querySelector("textarea").value = "  ";
  await page.press(page.button("Save", dialog()));
  assert.deepEqual(page.writes.at(-1)[2], { name: "docs", instructions: "" });
  assert.equal(page.says(), "Removed the instructions of docs.");
  assert.equal(document.activeElement, page.button("Add project"));
});

test("a model name with a project: the way to the switch while it is off or not known, nothing while it is on", async (t) => {
  const page = await open(t, view(), { header: false });
  const line = page.card.querySelector("a").parentNode;
  const again = async (routing) => {
    page.routing = routing;
    page.tab.hide();
    page.tab.show();
    await idle();
  };
  assert.ok(shown(line));
  assert.equal(line.textContent, "A model name with a project is refused until you switch on “By model id” on the Projects tab, which counts for Qwen too.");
  assert.equal(line.querySelector("a").getAttribute("href"), "#projects");
  await again({ header: true });
  assert.ok(!shown(line));
  await again(null);
  assert.ok(shown(line));
  assert.match(line.textContent, /^A model name with a project works only with “By model id” on the Projects tab/);
});

test("a poll without news keeps the focus in the projects", async (t) => {
  const page = await open(t, view({ projects: [{ name: "docs", instructions: "Hi", files: 1 }] }));
  const button = page.button("Change");
  button.focus();
  await page.say({ projects: [{ name: "docs", instructions: "Hi", files: 1 }] });
  assert.ok(button.isConnected);
  await page.say({ projects: [{ name: "docs", instructions: "Hi", files: 2 }] });
  assert.equal(document.activeElement, page.button("Change"));
});

test("on another device the state shows and what only the computer can do is off, with the reason", async (t) => {
  const page = await open(t, view({ here: false, connected: ["Gmail"], projects: [{ name: "docs", instructions: "Hi", files: 1 }] }));
  assert.equal(page.badge(), "Ready");
  for (const control of [page.box, page.button("Open window"), page.button("Confirm")]) assert.equal(control.disabled, true);
  assert.match(page.card.querySelector("#freebuff-locked").textContent, /Only at the computer that Neura runs on/);
  assert.ok(!page.button("Change").disabled);
  await page.say({ can_change: false });
  assert.equal(page.box.disabled, true);
  assert.equal(page.button("Open window").disabled, false);
  assert.match(page.card.querySelector("#freebuff-locked").textContent, /QWEN_PROXY_FREEBUFF is set outside/);
});

test("the model name can be copied", async (t) => {
  const page = await open(t, view());
  const copied = [];
  Object.defineProperty(globalThis, "navigator", { configurable: true, value: { clipboard: { writeText: async (text) => { copied.push(text); } } } });
  await page.press(page.button("Copy"));
  assert.deepEqual(copied, ["freebuff/chat"]);
});

test("a failed read keeps the card and says so; an older server has no card and is asked once", async (t) => {
  const page = await open(t, view());
  page.view = refused(503, "busy", "Try later.");
  await page.wait(60_000);
  assert.ok(shown(page.card));
  assert.match(page.card.textContent, /Not updated: Try later\./);
  await page.say({});
  assert.doesNotMatch(page.card.textContent, /Not updated/);
  page.view = Response.json({ detail: "Not Found" }, { status: 404 });
  await page.wait(60_000);
  assert.equal(page.card.hidden, true);
  const { reads } = page;
  page.tab.show();
  await page.wait(120_000);
  assert.equal(page.reads, reads);
});

for (const [what, answer] of [["404", () => Response.json({ detail: "Not Found" }, { status: 404 })], ["an answer that is no View", () => ({})]]) {
  test(`from the start without the route (${what}): no card and no word of it`, async (t) => {
    const page = await open(t, answer());
    assert.equal(page.card.hidden, true);
    assert.equal(page.says(), "");
  });
}
