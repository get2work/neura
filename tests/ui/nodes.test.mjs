// Paired devices on the Accounts tab (nodes.js, swap.js and their hooks in accounts.js) over a fake /ui/api that keeps state: the
// main node, the accounts of other devices, what other computers may use here, the order in words, the switches and sliders.
import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { el } = await load("dom.js");
const { createAccounts } = await load("accounts.js");
const { merged, orderText, placed } = await load("nodes.js");
const { slider } = await load("swap.js");
const { nameOf, requestAccount } = await load("rotation.js");

const Z13 = `d-${"1".repeat(32)}`;
const MAC = `d-${"2".repeat(32)}`;
const WORK = "browser-aaaaaaaaaaaa";
const FAR = "browser-bbbbbbbbbbbb";
const STAMP = "a".repeat(64);
const now = () => Date.now() / 1000;
const browser = (id, label, more) => ({ id, label, default: id === "default", enabled: true, running: true, signed_in: true, signin: null, group: null, limits: [], ...more });
const far = (id, label, more) => ({ id, kind: "browser", label, use: true, manage: true, enabled: true, signed_in: true, running: true, captcha: false, signin: null, limits: [], models: [], weekly_left_pct: null, estimate: [], ...more });
const member = (more) => ({ id: "node-000000000001", device: Z13, kind: "browser", account: "default", group: null, position: null, problem: null, ...more });
const right = (more) => ({ rev: null, accounts: [], void: [], ...more });
const setting = (key, value, more) => ({ key, value, default: value, pending: null, locked: false, overridden: false, ...more });

const macAccounts = (more) => ({ configured: false, error: null, rotation: { on: true, captcha: "wait", order: "list", return: false, events: ["chat_limit", "model_limit"] },
  browser: [browser("default", "default")], code: [], groups: [], moves: [], ...more });
const online = (accounts, more) => ({ id: Z13, name: "Flow Z13", state: "online", message: null, seen: now(), status: { name: "Flow Z13", busy: 0, grant: { use: true, manage: true, tools: false }, servers: [], accounts }, ...more });
const macNodes = (more) => ({ name: "Mac mini", main: "self", damaged: false, notice: null, members: [member()], local: [], servers: [], inbound: [],
  outbound: [online([far("default", "default")])], fallback: { on: true, can_change: true, rule: null, message: null }, ...more });
const nodeNodes = (more) => ({ ...macNodes(), name: "Flow Z13", main: null, members: [], outbound: [],
  local: [{ kind: "browser", id: "default", label: "default", enabled: true, stamp: STAMP, reason: null },
    { kind: "browser", id: WORK, label: "work", enabled: true, stamp: null, reason: "Neura has not confirmed whose login this is." }],
  servers: [{ name: "git", reason: null }, { name: "db", reason: "It is switched off." }],
  inbound: [{ id: MAC, name: "Mac mini", use: right(), manage: right(), tools: { rev: null, servers: [], void: [] }, reverse: null, problem: null }], ...more });
const allSettings = () => [setting("QWEN_PROXY_ROTATE", "true"), setting("QWEN_PROXY_ROTATE_ON", "chat_limit,model_limit"), setting("QWEN_PROXY_ROTATE_CAPTCHA", "wait"),
  setting("QWEN_PROXY_ROTATE_CAPTCHA_WAIT", "180", { min: 30, max: 180, step: 10 }), setting("QWEN_PROXY_ROTATE_ORDER", "list"), setting("QWEN_PROXY_ROTATE_RETURN", "false"),
  setting("QWEN_PROXY_ROTATE_RESERVE", "true"), setting("QWEN_CODE_RESERVE", "20", { min: 0, max: 100 }), setting("QWEN_CODE_MODE", "off")];

const settle = (ms = 8) => new Promise((resolve) => setTimeout(resolve, ms));
const refusal = (message, status = 409) => Response.json({ error: { message, code: "x" } }, { status });

/** The page over a server in this state. `answer(method, path, sent)` changes it, or gives a Response of its own. */
async function page(t, { accounts = macAccounts(), nodes = macNodes(), settings = allSettings(), answer = () => null, host = "127.0.0.1", chat = null } = {}) {
  const server = { accounts, nodes, settings, chat };
  const writes = [];
  const reads = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    const path = decodeURIComponent(url.replace("/ui/api", ""));
    if (path === "/session") return Response.json({ token: "t" });
    if (options.method !== "GET") {
      const sent = JSON.parse(options.body);
      writes.push([options.method, path, sent]);
      const own = await answer(options.method, path, sent, server);
      if (own) return own;
      if (path === "/settings") return Response.json({ ok: true, applied: true, restart: false, note: null });
      return Response.json(path.startsWith("/nodes") ? server.nodes : server.accounts);
    }
    reads.push(path);
    if (path === "/accounts") return Response.json(server.accounts);
    if (path === "/nodes") return server.nodes instanceof Response ? server.nodes.clone() : Response.json(server.nodes);
    if (path === "/settings") return Response.json({ groups: [{ name: "Accounts", settings: server.settings }] });
    if (path === "/paired-qwen" && server.chat) return Response.json(server.chat);
    return Response.json({});
  });
  document.hidden = false;
  globalThis.window = el("div");
  globalThis.location = { hash: "#accounts", hostname: host };
  const panel = el("section");
  document.body.append(panel);
  const tab = createAccounts(panel);
  t.after(() => {
    tab.hide();
    document.hidden = true;
    document.dispatchEvent(new Event("visibilitychange"));
    document.body.replaceChildren();
  });
  tab.show();
  await settle();
  const all = (root, name) => root.querySelectorAll("button").filter((node) => (node.getAttribute("aria-label") ?? node.textContent) === name);
  return { panel, tab, writes, reads, server, button: (name, root = panel) => all(root, name)[0], dialog: () => document.body.querySelector("dialog"),
    text: () => panel.textContent, key: (key) => panel.querySelectorAll("[data-key]").find((node) => node.dataset.key === key) };
}
const flip = (box) => {
  box.checked = !box.checked;
  box.dispatchEvent(new Event("change"));
};

// ---- one computer, older servers ----

test("a person with one computer sees one line about it, and no settings are read", async (t) => {
  const p = await page(t, { nodes: macNodes({ main: null, members: [], outbound: [] }) });
  assert.match(p.text(), /Qwen accounts on another computer can stand in too: pair it in Devices\./);
  assert.doesNotMatch(p.text(), /Main node|Accounts on other devices|may use here|Moving at a limit|Backup model/);
  assert.ok(!p.reads.includes("/settings"));
});

test("a server without the routes, or one that refuses this caller, shows nothing of it and no error", async (t) => {
  for (const status of [404, 403]) {
    const p = await page(t, { nodes: refusal("no", status) });
    assert.doesNotMatch(p.text(), /Main node|can stand in too|may use here|Not updated/);
    assert.deepEqual(p.panel.querySelectorAll("[role=alert]").map((node) => node.textContent).filter(Boolean), []);
    p.tab.hide();
    p.panel.remove();
  }
});

test("what was shown goes away when the server has the routes no more", async (t) => {
  const p = await page(t);
  assert.match(p.text(), /Main node.*Accounts on other devices/);
  p.server.nodes = refusal("no", 404);
  p.button("Refresh").click();
  await settle();
  assert.doesNotMatch(p.text(), /Main node|Accounts on other devices|on Flow Z13|Not updated/);
});

test("a dashboard opened from another device does not ask for it", async (t) => {
  const p = await page(t, { host: "10.77.0.5" });
  assert.ok(!p.reads.includes("/nodes"));
  assert.doesNotMatch(p.text(), /Main node/);
});

// ---- the main node ----

test("choosing this computer asks first, with where conversations go and the terms", async (t) => {
  const p = await page(t, { nodes: macNodes({ main: null, members: [] }), answer: (method, path, sent, server) => { server.nodes.main = sent.main; } });
  assert.match(p.text(), /Nobody is the main node.*This choice is kept on this computer and changes nothing on the other device/);
  p.button("This computer (Mac mini)").click();
  assert.match(p.dialog().textContent, /Conversations may be sent to the devices that allow it, whose users and Qwen accounts can read them.*Nothing changes on the other devices.*Answers from other devices become part of your conversations, and Qwen on this computer reads them later and may act on them with your tools, so use only devices and people you trust\..*may be against Qwen's terms/);
  p.button("Cancel", p.dialog()).click();
  await settle();
  assert.deepEqual(p.writes, []);
  p.button("This computer (Mac mini)").click();
  p.button("Make it the main node", p.dialog()).click();
  await settle();
  assert.deepEqual(p.writes, [["PUT", "/nodes/main", { main: "self" }]]);
  assert.equal(p.button("This computer (Mac mini)").getAttribute("aria-pressed"), "true");
  p.button("Flow Z13").click(); // sends nothing any more: no question
  await settle();
  assert.deepEqual(p.writes[1], ["PUT", "/nodes/main", { main: Z13 }]);
  assert.match(p.text(), /Requests here use only this computer's accounts/);
});

test("the wrong way round is said with what to do", async (t) => {
  const p = await page(t, { nodes: macNodes({ members: [], outbound: [], inbound: nodeNodes().inbound, notice: { code: "wrong_way", message: "Create a code on Flow Z13 and enter it here." } }) });
  assert.match(p.panel.querySelector(".nodes-main .callout").textContent, /Create a code on Flow Z13 and enter it here\. Open Devices/);
});

test("a device paired both ways is offered once, two of the same name are told apart", async (t) => {
  const twice = nodeNodes().inbound[0];
  const p = await page(t, { nodes: macNodes({ inbound: [{ ...twice, name: "Flow Z13" }, { ...twice, id: `d-${"4".repeat(32)}`, name: "PC" }, { ...twice, id: `d-${"5".repeat(32)}`, name: "PC" }] }) });
  const words = p.panel.querySelector(".nodes-main .segmented").querySelectorAll("button").map((node) => node.textContent);
  assert.deepEqual(words, ["This computer (Mac mini)", "Flow Z13", "PC (44444444)", "PC (55555555)", "Nobody"]);
});

test("a damaged file cannot be changed here", async (t) => {
  const p = await page(t, { nodes: macNodes({ main: null, damaged: true, members: [], outbound: [] }) });
  assert.match(p.text(), /nodes\.json cannot be used/);
  assert.equal(p.button("Nobody").disabled, true);
});

// ---- the order ----

test("a list puts a device's account at its position, else last, and gives it back as it was moved", () => {
  const [a, b, c] = [member({ id: "node-a", position: 1 }), member({ id: "node-b" }), member({ id: "node-c", position: 0 })];
  const list = merged(["x", "y"], [a, b, c]);
  assert.deepEqual(list.map((item) => item.id), ["node-c", "node-a", "x", "y", "node-b"]);
  const other = member({ id: "node-z", group: "else", position: 3 });
  const back = placed(list, [other, a, b, c]);
  assert.deepEqual(back.map(({ id, position }) => [id, position]), [["node-z", 3], ["node-c", 0], ["node-a", 1], ["node-b", null]]);
  assert.deepEqual(merged(["x", "y"], back.slice(1)).map((item) => item.id), list.map((item) => item.id));
});

test("the order in words is that of the real state", () => {
  const say = (nodes, accounts, mode) => orderText(nodes, accounts, mode).map((item) => [item.text, ...item.skipped].join(" "));
  assert.deepEqual(say(macNodes(), macAccounts()), ["Qwen4-max: Mac mini, then Flow Z13. Then Qwen3.8-max: Mac mini."]);
  assert.deepEqual(say(macNodes({ members: [member({ position: 0 })] }), macAccounts()), ["Qwen4-max: Flow Z13, then Mac mini. Then Qwen3.8-max: Mac mini."]);
  assert.match(say(macNodes({ fallback: { on: false } }), macAccounts())[0], /Flow Z13\. After that you get the limit as an error\.$/);
  const off = macAccounts();
  off.rotation.on = false;
  assert.match(say(macNodes(), off)[0], /^Qwen4-max: Mac mini\. .*Moving at a limit is off/);
  const least = macAccounts();
  least.rotation.order = "least_used";
  assert.match(say(macNodes(), least)[0], /^Qwen4-max: Mac mini or Flow Z13, the least used first\./);
  assert.match(say(macNodes({ outbound: [online([], { state: "offline", status: null })] }), macAccounts())[0], /Flow Z13 is skipped now: offline\./);
  assert.match(say(macNodes({ outbound: [online([far("default", "default", { captcha: true })])] }), macAccounts())[0], /Flow Z13 is skipped now: waiting for a captcha\./);
  const noModel = macAccounts();
  noModel.rotation.events = ["chat_limit"];
  assert.match(say(macNodes(), noModel)[0], /limit of one model is off/);
  // The main's whole account at its limit: nobody answers with the backup.
  const whole = macAccounts({ browser: [browser("default", "default", { limits: [{ kind: "chat", until: null }] })] });
  assert.match(say(macNodes(), whole)[0], /Mac mini is at a limit for all its models, so Qwen3\.8-max does not answer there now either/);
});

test("with Qwen Code first, its accounts come first, and groups are named", () => {
  const accounts = macAccounts({ browser: [browser("default", "default"), browser(WORK, "work")], groups: [{ name: "office", browser: ["default", WORK], code: [], projects: [], other_projects: true }] });
  const nodes = macNodes({ members: [member({ group: "office" }), member({ id: "node-2", kind: "code", account: "code-cccccccccccc", group: "office" })], outbound: [online([far("default", "default"), far("code-cccccccccccc", "coder", { kind: "code" })])] });
  assert.equal(orderText(nodes, accounts, "prefer")[0].text, "Qwen4-max: Flow Z13 (Qwen Code), then Mac mini (default), then Mac mini (work), then Flow Z13. Then Qwen3.8-max: Mac mini (default).");
  assert.equal(orderText(nodes, accounts, "off")[0].text, "Qwen4-max: Mac mini (default), then Mac mini (work), then Flow Z13. Then Qwen3.8-max: Mac mini (default).");
  assert.equal(orderText(nodes, accounts, "off")[0].title, "Group office");
});

test("the arrows move a device's account, and the group's own accounts as before", async (t) => {
  const accounts = macAccounts({ browser: [browser("default", "default"), browser(WORK, "work")], groups: [{ name: "office", browser: ["default", WORK], code: [], projects: ["rt"], other_projects: false }] });
  const p = await page(t, { accounts, nodes: macNodes({ members: [member({ group: "office" })] }), answer: (method, path, sent, server) => {
    if (path === "/nodes/members") server.nodes.members = sent.members.map((row) => member(row));
    else Object.assign(server.accounts.groups[0], sent);
  } });
  const names = () => p.panel.querySelectorAll(".order-name").map((node) => node.textContent);
  assert.deepEqual(names(), ["default", "work", "default on Flow Z13"]);
  p.button("Move default on Flow Z13 up").click();
  await settle();
  assert.deepEqual(p.writes[0], ["PUT", "/nodes/members", { members: [{ device: Z13, kind: "browser", account: "default", group: "office", position: 1 }] }]);
  assert.deepEqual(names(), ["default", "default on Flow Z13", "work"]);
  p.button("Move work up").click();
  await settle();
  assert.equal(p.writes[1][2].members[0].position, null, "behind all of this computer's again");
  p.button("Move work up").click();
  await settle();
  assert.deepEqual([p.writes[2][1], p.writes[2][2].browser], ["/accounts/groups/office", [WORK, "default"]]);
  assert.deepEqual(names(), ["work", "default", "default on Flow Z13"]);
});

test("a refused order is said at its list", async (t) => {
  const p = await page(t, { answer: () => refusal("changed meanwhile") });
  p.button("Move default on Flow Z13 up").click();
  await settle();
  assert.match(p.panel.querySelectorAll("[data-card]").find((node) => node.dataset.card === "group:").textContent, /Not saved: changed meanwhile/);
});

// ---- accounts of other devices ----

test("an account there shows its state, limits, models and an estimate that is no meter", async (t) => {
  const p = await page(t, { nodes: macNodes({ outbound: [online([far("default", "default", { limits: [{ kind: "model", model: "qwen4-max", since: now(), until: now() + 7200 }],
    models: ["qwen4-max", "a", "b", "c", "d", "e"].map((id) => ({ id })), estimate: [{ model: "qwen4-max", used_pct: [20, 60], at_least: false, confidence: "low" }] })])] }) });
  const row = p.panel.querySelector(".node-account").textContent;
  assert.match(row, /partly limited.*qwen4-max, a, b, c and 2 more.*qwen4-max limit reached, back at .*\(1h 59m|2h 0m\)/);
  assert.match(row, /qwen4-max 20% to 60%\. Estimate from messages sent through Neura there, not Qwen's meter/);
  assert.match(p.text(), /may be against Qwen's terms/);
});

test("a captcha there is told, and nothing here opens, shows or solves it", async (t) => {
  const p = await page(t, { nodes: macNodes({ outbound: [online([far("default", "default", { captcha: true })])] }) });
  assert.match(p.text(), /Flow Z13 waits for a captcha there\. The person at that device has to solve it\./);
  const row = p.panel.querySelector(".node-account");
  assert.deepEqual(row.querySelectorAll("button").filter((node) => !node.hidden).map((node) => node.textContent), []);
  assert.equal(row.querySelectorAll("a").length, 0);
});

test("offline shows the last known state with its time, and offers nothing to do there", async (t) => {
  const p = await page(t, { nodes: macNodes({ outbound: [online([far("default", "default", { signed_in: false }), far(FAR, "spare")], { state: "offline", message: "Flow Z13 does not answer.", seen: now() - 600 })] }) });
  assert.match(p.text(), /Flow Z13offlineFlow Z13 does not answer\.What follows is from \d\d:\d\d|What follows is from .* \d\d:\d\d/);
  assert.equal(p.button("Open a sign-in window on Flow Z13"), undefined);
  assert.equal(p.key(`${Z13}:browser:${FAR}:on`), undefined);
});

test("nothing allowed, too old and not paired any more each say what is up", async (t) => {
  const p = await page(t, { nodes: macNodes({ members: [member({ device: `d-${"9".repeat(32)}`, problem: "The device is no longer paired." })],
    outbound: [online([], { state: "not_granted", message: "Flow Z13 allows nothing.", status: null }), online([], { id: `d-${"3".repeat(32)}`, name: "Attic", state: "unsupported", message: "Update Neura there.", status: null })] }),
  answer: (method, path, sent, server) => { server.nodes.members = sent.members; } });
  assert.match(p.text(), /nothing allowed yetFlow Z13 allows nothing\..*needs an updateUpdate Neura there.*not paired any more.*no longer paired/);
  const select = p.key("node-000000000001:place");
  select.value = "null";
  select.dispatchEvent(new Event("change"));
  p.key("node-000000000001:save").click();
  await settle();
  assert.deepEqual(p.writes, [["PUT", "/nodes/members", { members: [] }]]);
});

test("a device that refuses this computer is not called unpaired, and both reasons have a check", async (t) => {
  const p = await page(t, { nodes: macNodes({ outbound: [online([], { state: "unpaired", message: "Flow Z13 does not know this computer any more.", status: null })] }) });
  const card = p.panel.querySelectorAll("[data-card]").find((node) => node.dataset.card === Z13).textContent;
  assert.match(card, /Flow Z13refuses this computer.*Either the dashboard is switched off there, or the pairing was removed there/);
  assert.match(card, /whether the Neura dashboard opens.*QWEN_PROXY_UI to true.*Local models → Devices there.*create a pairing code on Flow Z13 and enter it here/);
  assert.match(p.text(), /Flow Z13 is skipped now: refuses this computer\./);
  assert.doesNotMatch(p.text(), /not paired any more|does not know this computer/);
});

test("an account there is put in a group with Save, and what is chosen counts as unsaved until then", async (t) => {
  const accounts = macAccounts({ groups: [{ name: "office", browser: ["default"], code: [], projects: [], other_projects: true }] });
  const p = await page(t, { accounts, nodes: macNodes({ members: [], outbound: [online([far(FAR, "spare")])] }), answer: (method, path, sent, server) => { server.nodes.members = sent.members.map((row) => member(row)); } });
  const key = `${Z13}:browser:${FAR}`;
  assert.equal(p.key(`${key}:save`).hidden, true);
  assert.doesNotMatch(p.text(), /people you trust/);
  const select = p.key(`${key}:place`);
  select.value = '""';
  select.dispatchEvent(new Event("change"));
  assert.match(p.text(), /Answers from other devices become part of your conversations.*use only devices and people you trust/);
  assert.match(p.text(), /Group office takes those requests, so it would get none/);
  select.value = '"office"';
  select.dispatchEvent(new Event("change"));
  assert.equal(p.writes.length, 0, "a select saves nothing by itself");
  assert.deepEqual(p.tab.unsaved(), ["where an account of another device is used"]);
  p.key(`${key}:save`).click();
  await settle();
  assert.deepEqual(p.writes, [["PUT", "/nodes/members", { members: [{ device: Z13, kind: "browser", account: FAR, group: "office", position: null }] }]]);
  assert.deepEqual(p.tab.unsaved(), []);
  assert.match(p.text(), /2spare on Flow Z13ready/);
  assert.doesNotMatch(p.text(), /people you trust/, "said when it is added, not from then on");
});

test("on and off, and a sign-in that opens there", async (t) => {
  const p = await page(t, { nodes: macNodes({ members: [], outbound: [online([far("default", "default"), far(FAR, "spare", { signed_in: false })])] }), answer: (method, path, sent, server) => {
    const account = server.nodes.outbound[0].status.accounts[1];
    if (sent.action === "disable") account.enabled = false;
    if (sent.action === "signin") account.signin = { state: "waiting", reason: null };
    if (sent.action === "cancel_signin") account.signin = { state: "failed", reason: "cancelled" };
  } });
  const key = `${Z13}:browser:${FAR}`;
  assert.equal(p.key(`${Z13}:browser:default:on`), undefined, "the default account is always on");
  p.button("Open a sign-in window on Flow Z13").click();
  await settle();
  assert.deepEqual(p.writes[0], ["POST", "/nodes/manage", { device: Z13, kind: "browser", account: FAR, action: "signin" }]);
  assert.match(p.text(), /A sign-in window is open on Flow Z13\. The person at that device has to sign in\. You can cancel it from here only if this computer asked for it\./);
  p.button("Cancel that sign-in").click();
  await settle();
  assert.match(p.text(), /On Flow Z13: The sign-in was stopped\./);
  flip(p.key(`${key}:on`));
  await settle();
  assert.equal(p.writes[2][2].action, "disable");
  assert.match(p.text(), /switched off there/);
});

test("an account whose state cannot be read is not called switched off, and offers nothing to do", async (t) => {
  const p = await page(t, { nodes: macNodes({ members: [member({ account: FAR })], outbound: [online([far(FAR, "spare", { enabled: null, use: false, signed_in: false, models: [{ id: "qwen4-max" }], limits: [{ kind: "chat", until: now() + 900 }] })])] }) });
  assert.match(p.panel.querySelector(".node-account").textContent, /^sparestate not knownWeb chatIts state is not known right now\.Use it for/, "the other fields say nothing then");
  assert.match(p.text(), /Flow Z13 is skipped now: its state is not known right now\./);
  assert.doesNotMatch(p.text(), /switched off there|not allowed there|not use it/);
  assert.equal(p.key(`${Z13}:browser:${FAR}:on`), undefined);
  assert.equal(p.button("Open a sign-in window on Flow Z13"), undefined);
});

test("the login of the default Qwen Code account is not asked for from here", async (t) => {
  const p = await page(t, { nodes: macNodes({ outbound: [online([far("default", "default", { kind: "code", signed_in: false })])] }) });
  assert.match(p.text(), /Somebody has to log in to Qwen Code on Flow Z13\. That can only be done there\./);
  assert.equal(p.button("Open a sign-in window on Flow Z13"), undefined);
});

test("without the right to manage there is no switch and no sign-in", async (t) => {
  const p = await page(t, { nodes: macNodes({ outbound: [online([far(FAR, "spare", { manage: false, signed_in: false })])] }) });
  assert.equal(p.key(`${Z13}:browser:${FAR}:on`), undefined);
  assert.equal(p.button("Open a sign-in window on Flow Z13"), undefined);
  assert.match(p.text(), /Somebody has to sign in on Flow Z13\. It does not let this computer ask for that/);
});

test("a refused action is said at that account, the switch shows what is there, and a Refresh takes it away", async (t) => {
  const p = await page(t, { nodes: macNodes({ members: [], outbound: [online([far(FAR, "spare")])] }), answer: () => refusal("Flow Z13 does not answer.", 503) });
  const box = () => p.key(`${Z13}:browser:${FAR}:on`);
  flip(box());
  await settle();
  assert.match(p.panel.querySelector(".node-account").textContent, /Not done: Flow Z13 does not answer/);
  assert.equal(box().checked, true);
  p.button("Refresh").click();
  await settle();
  assert.doesNotMatch(p.text(), /Not done/);
});

test("names of accounts on other devices are known in the moves and the requests", async (t) => {
  await page(t);
  assert.equal(nameOf("node-000000000001"), "default on Flow Z13");
  assert.equal(nameOf("node-ffffffffffff"), "an account on another device");
  assert.equal(requestAccount({ account: "node-ffffffffffff", account_label: "x on PC" }), "x on PC");
});

// ---- what other computers may use here ----

test("everything is off at first, the consent is there before saving, and what cannot be allowed says why", async (t) => {
  const p = await page(t, { nodes: nodeNodes() });
  assert.match(p.text(), /Mac mininothing allowed/);
  assert.equal(p.panel.querySelectorAll("button").some((node) => node.textContent === "Revoke"), false);
  p.button("Set what Mac mini (22222222) may use").click();
  const dialog = p.dialog();
  const boxes = dialog.querySelectorAll("input");
  assert.equal(boxes.length, 6);
  assert.ok(boxes.every((box) => !box.checked));
  assert.equal(p.button("Allow this", dialog).disabled, true);
  assert.match(dialog.textContent, /receive their full text.*You solve any captcha here.*Revoking stops it at once/);
  assert.match(dialog.textContent, /for a project runs only in a separate project that this computer makes for it, named like “app \(Mac mini\)”\. Mac mini cannot enter, read or change your own projects and does not learn of them/);
  assert.match(dialog.textContent, /without a project becomes a chat outside your projects.*stay in your Qwen account until you delete them, also after a revoke/);
  assert.match(dialog.textContent, /turn these accounts off and on and ask for a sign-in window.*cancel only a sign-in that it asked for itself.*cannot remove accounts, see passwords, or grant itself more/);
  assert.doesNotMatch(dialog.textContent, /reorder|given an instruction/);
  assert.match(dialog.textContent, /Only tools you set to Always allow.*go back to Mac mini/);
  assert.doesNotMatch(dialog.textContent, /terms (allow|permit)|is allowed by Qwen/i);
  assert.match(dialog.textContent, /workNeura has not confirmed whose login this is/);
  assert.match(dialog.textContent, /dbIt is switched off/);
  assert.deepEqual(boxes.map((box) => box.disabled), [false, true, false, true, true, true], "no tools without an account");
  flip(boxes[0]);
  assert.equal(boxes[4].disabled, false);
  assert.equal(boxes[5].disabled, true);
  flip(boxes[4]);
  assert.match(dialog.textContent, /may run these MCP servers on this computer: git\./);
  flip(boxes[0]);
  assert.match(dialog.textContent, /on this computer: none ticked/);
  assert.equal(p.button("Allow this", dialog).disabled, true);
  assert.equal(p.writes.length, 0);
});

test("the default Qwen Code login is like any other account: allowed when the server says whose it is, else with its reason", async (t) => {
  const nodes = nodeNodes();
  const own = { kind: "code", id: "default", label: "default", enabled: true, stamp: null, reason: "The server's own reason." };
  nodes.local.push(own);
  const p = await page(t, { nodes });
  const open = () => p.button("Set what Mac mini (22222222) may use").click();
  open();
  assert.match(p.dialog().textContent, /default \(Qwen Code\)The server's own reason\./);
  assert.equal(p.dialog().querySelectorAll("input")[2].disabled, true);
  p.button("Cancel", p.dialog()).click();
  await settle();
  Object.assign(own, { stamp: STAMP, reason: null });
  p.button("Refresh").click();
  await settle();
  open();
  flip(p.dialog().querySelectorAll("input")[2]);
  p.button("Allow this", p.dialog()).click();
  await settle();
  assert.deepEqual([p.writes[0][2].use, p.writes[0][2].logins], [[{ kind: "code", id: "default" }], [{ kind: "code", id: "default", stamp: STAMP }]]);
});

const codeLogin = (more) => ({ kind: "code", id: "default", label: "default", enabled: true, stamp: null, manageable: false, reason: "Neura asks Qwen when you open this.", ...more });
const withCode = (more) => {
  const nodes = nodeNodes();
  nodes.local = [...nodes.local.map((row) => ({ ...row, manageable: true })), codeLogin(more)];
  return nodes;
};
const GRANT = "Set what Mac mini (22222222) may use";

test("Qwen is asked whose the default Qwen Code login is when the permissions are opened, and never by a poll", async (t) => {
  const gate = Promise.withResolvers();
  const p = await page(t, { nodes: withCode(), answer: async (method, path, sent, server) => {
    if (path !== "/nodes/confirm") return;
    await gate.promise;
    Object.assign(server.nodes.local.at(-1), { stamp: STAMP, reason: null });
  } });
  p.button("Refresh").click();
  await settle();
  assert.deepEqual(p.writes, []);
  p.button(GRANT).click();
  await settle();
  assert.equal(p.dialog(), null);
  const card = () => p.panel.querySelectorAll("[data-card]").find((node) => node.dataset.card === MAC);
  assert.match(card().textContent, /Asking Qwen whose Qwen Code login this computer has/);
  assert.equal(p.button(GRANT).disabled, true);
  gate.resolve();
  await settle();
  assert.deepEqual(p.writes, [["POST", "/nodes/confirm", { device: MAC }]]);
  assert.doesNotMatch(p.text(), /Asking Qwen/);
  const boxes = p.dialog().querySelectorAll("input");
  assert.equal(boxes.length, 7, "three to use, two to manage, two servers");
  assert.match(p.dialog().textContent, /default \(Qwen Code\) can be used from another computer, but not managed from there\./);
  flip(boxes[2]);
  p.button("Allow this", p.dialog()).click();
  await settle();
  const sent = p.writes[1][2];
  assert.deepEqual([sent.use, sent.manage, sent.logins], [[{ kind: "code", id: "default" }], [], [{ kind: "code", id: "default", stamp: STAMP }]]);
  assert.equal(p.writes.length, 2);
});

test("when Qwen does not say it, or the question fails, only that login cannot be allowed, with the server's reason", async (t) => {
  const answers = [(server) => { server.nodes.local.at(-1).reason = "Qwen answered, but did not say whose it is."; }, () => refusal("no", 503), () => { throw new TypeError("connection lost"); }, () => refusal("no", 404)];
  for (const [index, reply] of answers.entries()) {
    const p = await page(t, { nodes: withCode(), answer: (method, path, sent, server) => (path === "/nodes/confirm" ? reply(server) : null) });
    p.button(GRANT).click();
    await settle();
    const boxes = p.dialog().querySelectorAll("input");
    assert.deepEqual([boxes[0].disabled, boxes[2].disabled], [false, true]);
    assert.match(p.dialog().textContent, index ? /default \(Qwen Code\)Neura asks Qwen when you open this\./ : /default \(Qwen Code\)Qwen answered, but did not say whose it is\./);
    flip(boxes[0]);
    p.button("Allow this", p.dialog()).click();
    await settle();
    assert.deepEqual(p.writes[1][2].use, [{ kind: "browser", id: "default" }]);
    p.tab.hide();
    p.panel.remove();
  }
});

test("while Qwen is asked a revoke works, and then or with the tab left no permissions open", async (t) => {
  for (const leave of [false, true]) {
    const gate = Promise.withResolvers();
    const nodes = withCode();
    nodes.inbound[0].use = right({ rev: "1".repeat(32), accounts: [{ kind: "browser", id: "default" }] });
    const p = await page(t, { nodes, answer: async (method, path, sent, server) => {
      if (path === "/nodes/confirm") {
        const was = structuredClone(server.nodes);
        await gate.promise;
        return Response.json(was);
      }
      server.nodes.inbound[0].use = right({ rev: "2".repeat(32) });
    } });
    p.button("Change what Mac mini (22222222) may use").click();
    await settle();
    if (leave) p.tab.hide();
    else p.button("Revoke these permissions of Mac mini (22222222)").click();
    await settle();
    gate.resolve();
    await settle();
    assert.equal(p.dialog(), null);
    assert.doesNotMatch(p.text(), /Asking Qwen/);
    if (!leave) assert.match(p.text(), /Mac mininothing allowed/, "the older answer is not drawn over it");
    p.tab.hide();
    p.panel.remove();
  }
});

test("an older server is not asked, and its permissions open at once", async (t) => {
  const p = await page(t, { nodes: nodeNodes() });
  p.button(GRANT).click();
  assert.ok(p.dialog());
  assert.deepEqual(p.writes, []);
});

test("the default Qwen Code login of a device is used like any Code account, and an unknown weekly limit is said to be unknown", async (t) => {
  const p = await page(t, { nodes: macNodes({ members: [], outbound: [online([far("default", "default", { kind: "code", manage: false }), far("code-cccccccccccc", "coder", { kind: "code", weekly_left_pct: 62 }), far(FAR, "spare")])] }),
    answer: (method, path, sent, server) => { server.nodes.members = sent.members.map((row) => member(row)); } });
  const rows = p.panel.querySelectorAll(".node-account").map((node) => node.textContent);
  assert.match(rows[0], /defaultreadyQwen Code.*Weekly Agent limit: not known/);
  assert.match(rows[1], /Weekly Agent limit: 62% left/);
  assert.doesNotMatch(rows[2], /Weekly/);
  const key = `${Z13}:code:default`;
  const select = p.key(`${key}:place`);
  select.value = '""';
  select.dispatchEvent(new Event("change"));
  p.key(`${key}:save`).click();
  await settle();
  assert.deepEqual(p.writes[0][2].members, [{ device: Z13, kind: "code", account: "default", group: null, position: null }]);
});

test("the three rights are sent apart with what the person saw, and one click takes all away", async (t) => {
  const p = await page(t, { nodes: nodeNodes(), answer: (method, path, sent, server) => {
    const pair = server.nodes.inbound[0];
    pair.use = right({ rev: "1".repeat(32), accounts: sent.use });
    pair.manage = right({ rev: "2".repeat(32), accounts: sent.manage });
    pair.tools = { rev: "3".repeat(32), servers: sent.tools, void: [] };
  } });
  p.button("Set what Mac mini (22222222) may use").click();
  const boxes = p.dialog().querySelectorAll("input");
  flip(boxes[0]);
  flip(boxes[4]);
  p.button("Allow this", p.dialog()).click();
  await settle();
  assert.equal(p.dialog(), null);
  assert.deepEqual(p.writes[0], ["PUT", "/nodes/grant", { device: MAC, use: [{ kind: "browser", id: "default" }], manage: [], tools: ["git"], logins: [{ kind: "browser", id: "default", stamp: STAMP }],
    confirm: true, expected: { use: null, manage: null, tools: null } }]);
  assert.match(p.text(), /has permissions.*Usedefault.*Managenothing.*MCP toolsgit/);
  p.button("Revoke these permissions of Mac mini (22222222)").click();
  assert.equal(p.dialog(), null, "no question before a revoke");
  await settle();
  assert.deepEqual(p.writes[1][2], { device: MAC, use: [], manage: [], tools: [], logins: [], confirm: true, expected: { use: "1".repeat(32), manage: "2".repeat(32), tools: "3".repeat(32) } });
});

test("a grant that is void is not shown as allowed, and saving something else takes it away", async (t) => {
  const nodes = nodeNodes();
  nodes.inbound[0].use = right({ rev: "1".repeat(32), void: [{ kind: "browser", id: "default" }] });
  const p = await page(t, { nodes });
  assert.match(p.text(), /nothing allowed.*Usenothing.*default was allowed\. Its login has changed or it was removed, so it is not allowed now/);
  assert.ok(p.button("Revoke these permissions of Mac mini (22222222)"));
  p.button("Change what Mac mini (22222222) may use").click();
  const boxes = p.dialog().querySelectorAll("input");
  assert.equal(boxes[0].checked, false);
  assert.match(p.dialog().textContent, /It was allowed before; its login has changed/);
  flip(boxes[2]);
  p.button("Allow this", p.dialog()).click();
  await settle();
  assert.deepEqual([p.writes[0][2].use, p.writes[0][2].manage], [[], [{ kind: "browser", id: "default" }]]);
});

test("what was changed meanwhile is refused in the dialog, and nothing is sent again", async (t) => {
  const p = await page(t, { nodes: nodeNodes(), answer: () => refusal("The permissions changed.") });
  p.button("Set what Mac mini (22222222) may use").click();
  flip(p.dialog().querySelectorAll("input")[0]);
  p.button("Allow this", p.dialog()).click();
  await settle();
  assert.match(p.dialog().textContent, /Not saved: The permissions changed\. Close this and look at it again/);
  assert.equal(document.activeElement.getAttribute("role"), "alert");
  assert.equal(p.writes.length, 1);
});

test("a grant that cannot be read says that nobody has access, and offers no change", async (t) => {
  const nodes = nodeNodes();
  nodes.inbound[0].problem = "the permissions cannot be read, so nobody has access.";
  const p = await page(t, { nodes });
  assert.match(p.text(), /cannot be readThe permissions cannot be read, so nobody has access/);
  assert.equal(p.button("Set what Mac mini (22222222) may use"), undefined);
});

// ---- the text chat through another computer, a permission of its own ----

const chatCard = (p) => p.panel.querySelector(".paired-qwen");
const chatHost = { accounts: [{ id: "default", label: "default", stamp: STAMP }], inbound: [{ id: MAC, name: "Mac mini", account: "default", grant: "c".repeat(32) }], outbound: [] };

test("the text chat is below the other parts and says where the other permissions are set", async (t) => {
  const p = await page(t, { chat: chatHost, nodes: nodeNodes(), answer: (method, path, sent, server) => { server.nodes.inbound[0].use = right({ rev: "1".repeat(32), accounts: sent.use }); } });
  assert.match(p.text(), /What other computers may use here.*Text chat through another computer.*A separate chat page/);
  assert.equal(p.panel.children.at(-1), chatCard(p));
  assert.doesNotMatch(chatCard(p).textContent, /set above/);
  const select = chatCard(p).querySelector("select");
  select.value = "default";
  p.button("Set what Mac mini (22222222) may use").click();
  flip(p.dialog().querySelectorAll("input")[0]);
  p.button("Allow this", p.dialog()).click();
  await settle();
  assert.match(chatCard(p).textContent, /What else Mac mini may use here is set above, under “What other computers may use here”/);
  assert.equal(chatCard(p).querySelector("select").value, "default", "what is chosen in the card stays");
});

test("revoking the permissions leaves the text chat, and the other way round, and each says so", async (t) => {
  const nodes = nodeNodes();
  nodes.inbound[0].use = right({ rev: "1".repeat(32), accounts: [{ kind: "browser", id: "default" }] });
  const p = await page(t, { chat: structuredClone(chatHost), nodes, answer: (method, path, sent, server) => {
    if (path === "/nodes/grant") server.nodes.inbound[0].use = right({ rev: "2".repeat(32), accounts: sent.use });
    if (path !== "/paired-qwen/share") return null;
    Object.assign(server.chat.inbound[0], { account: null, grant: null });
    return Response.json({ ok: true });
  } });
  const permits = () => p.panel.querySelectorAll("[data-card]").find((node) => node.dataset.card === MAC).textContent;
  assert.match(permits(), /Revoke ends all these permissions\. It does not end a text chat shared further below/);
  p.button("Revoke text chat · Mac mini (22222222)").click();
  p.button("Revoke access", p.dialog()).click();
  await settle();
  assert.deepEqual(p.writes.map(([, path]) => path), ["/paired-qwen/share"]);
  assert.match(permits(), /has permissions.*Usedefault/);
  p.server.chat = structuredClone(chatHost);
  p.button("Refresh").click();
  await settle();
  p.button("Revoke these permissions of Mac mini (22222222)").click();
  await settle();
  assert.deepEqual(p.writes.map(([, path]) => path), ["/paired-qwen/share", "/nodes/grant"]);
  assert.match(p.text(), /These permissions of Mac mini are revoked\. A text chat shared further below stays/);
  assert.match(chatCard(p).textContent, /Permission saved.*Revoke ends only this text chat/);
  assert.doesNotMatch(chatCard(p).textContent, /set above/);
});

test("the main is told where the accounts of a device are set, not that the text chat is another way to them", async (t) => {
  const p = await page(t, { chat: { accounts: [], inbound: [], outbound: [] } });
  assert.match(chatCard(p).textContent, /Other use of the accounts on Flow Z13 is set above, under “Accounts on other devices”/);
  p.server.nodes = refusal("no", 404);
  p.button("Refresh").click();
  await settle();
  assert.doesNotMatch(chatCard(p).textContent, /set above/);
});

// ---- switches and sliders ----

test("a slider says its value at every step and saves once when it is let go of", () => {
  const saved = [];
  const made = slider({ id: "s", label: "Reserve", min: 0, max: 100, text: (value) => `Keep ${value}%`, save: (value) => saved.push(value) });
  made.set(20);
  const move = (value) => { made.input.value = String(value); made.input.dispatchEvent(new Event("input")); };
  made.input.dispatchEvent(new Event("pointerdown"));
  for (const value of [25, 30, 41]) move(value);
  made.set(20); // a poll in between
  assert.equal(made.input.value, "41");
  assert.equal(made.node.querySelector("output").textContent, "Keep 41%");
  assert.equal(made.input.getAttribute("aria-valuetext"), "Keep 41%");
  assert.deepEqual(saved, []);
  made.input.dispatchEvent(new Event("change"));
  assert.deepEqual(saved, ["41"]);
  move(50);
  move(41);
  made.input.dispatchEvent(new Event("change"));
  assert.deepEqual(saved, ["41"], "back where it was");
});

test("with the keys it saves once after the last one, or when it is left", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const saved = [];
  const { input, set } = slider({ id: "s", label: "Wait", min: 30, max: 180, step: 10, text: String, save: (value) => saved.push(value) });
  set(100);
  const press = (value) => {
    input.dispatchEvent(new Event("keydown", { key: "ArrowRight" }));
    input.value = String(value);
    input.dispatchEvent(new Event("input"));
    input.dispatchEvent(new Event("change"));
  };
  press(110);
  t.mock.timers.tick(400);
  press(120);
  t.mock.timers.tick(400);
  assert.deepEqual(saved, []);
  t.mock.timers.tick(400);
  assert.deepEqual(saved, ["120"]);
  press(130);
  input.dispatchEvent(new Event("blur"));
  t.mock.timers.tick(2000);
  assert.deepEqual(saved, ["120", "130"]);
});

test("each limit has a switch, and a change is written to its setting", async (t) => {
  const p = await page(t, { answer: (method, path, sent, server) => {
    const row = server.settings.find((item) => item.key === sent.key);
    if (row) row.value = sent.value;
  } });
  const box = p.key("QWEN_PROXY_ROTATE_ON:code_rate");
  assert.equal(box.getAttribute("role"), "switch");
  flip(box);
  await settle();
  p.button("Move at once").click();
  await settle();
  assert.deepEqual(p.writes.map(([, , sent]) => sent), [{ key: "QWEN_PROXY_ROTATE_ON", value: "chat_limit,model_limit,code_rate" }, { key: "QWEN_PROXY_ROTATE_CAPTCHA", value: "now" }]);
  assert.equal(p.button("Move at once").getAttribute("aria-pressed"), "true");
  assert.equal(p.key("QWEN_PROXY_ROTATE_CAPTCHA_WAIT").disabled, true, "only with wait, then move");
  assert.match(p.text(), /There is no slider for the chat limit: Qwen does not report chat use, Neura only has an estimate/);
});

test("a setting from outside is locked, an older server has no captcha wait, and a refused one goes back", async (t) => {
  const settings = allSettings().filter((row) => row.key !== "QWEN_PROXY_ROTATE_CAPTCHA_WAIT");
  settings.find((row) => row.key === "QWEN_PROXY_ROTATE_ORDER").overridden = true;
  const p = await page(t, { settings, answer: () => refusal("config.env cannot be written", 500) });
  assert.equal(p.key("QWEN_PROXY_ROTATE_CAPTCHA_WAIT"), undefined);
  assert.equal(p.button("Least used first").disabled, true);
  assert.match(p.text(), /Set outside the dashboard, which cannot change it/);
  const range = p.key("QWEN_CODE_RESERVE");
  range.value = "60";
  range.dispatchEvent(new Event("input"));
  range.dispatchEvent(new Event("change"));
  await settle();
  assert.match(p.panel.querySelector(".swap").textContent, /Not saved: config\.env cannot be written/);
  assert.equal(p.key("QWEN_CODE_RESERVE").value, "20");
});

test("the captcha wait is said as it is set, with what still waits 3 minutes", async (t) => {
  const p = await page(t, { answer: (method, path, sent, server) => { server.settings.find((row) => row.key === sent.key).value = sent.value; } });
  const said = () => p.panel.querySelector(".rotation-line").textContent;
  assert.match(said(), /waits for you, up to 3 minutes, then moves\. Using/);
  const range = p.key("QWEN_PROXY_ROTATE_CAPTCHA_WAIT");
  range.value = "60";
  range.dispatchEvent(new Event("input"));
  range.dispatchEvent(new Event("change"));
  await settle();
  assert.match(said(), /waits for you, up to 60 seconds, then moves\. One that no other account can take waits 3 minutes/);
  assert.match(p.panel.querySelector(".swap").textContent, /A turn that no other account can take still waits 3 minutes/);
});

test("the backup switch goes through its own route and says what else a backup answers", async (t) => {
  const p = await page(t, { nodes: macNodes({ fallback: { on: false, can_change: true, rule: null, message: null } }), answer: (method, path, sent, server) => { server.nodes.fallback.on = sent.on; } });
  assert.match(p.text(), /When Qwen4-max is used up everywhere, use Qwen3\.8-max on this computerA backup model also answers when Qwen4-max fails in other ways/);
  flip(p.key("backup"));
  await settle();
  assert.deepEqual(p.writes, [["PUT", "/nodes/fallback", { on: true }]]);
  assert.match(p.text(), /Then Qwen3\.8-max: Mac mini\./);
  p.server.nodes.fallback = { on: false, can_change: false, rule: "*=a", message: "A rule of your own decides it." };
  p.button("Refresh").click();
  await settle();
  assert.equal(p.key("backup").disabled, true);
  assert.match(p.text(), /A rule of your own decides it\./);
});

test("the control that was pressed has the focus again after its change", async (t) => {
  const p = await page(t, { nodes: macNodes({ members: [], outbound: [online([far(FAR, "spare")])] }), answer: (method, path, sent, server) => { server.nodes.outbound[0].status.accounts[0].enabled = false; } });
  const key = `${Z13}:browser:${FAR}:on`;
  p.key(key).focus();
  flip(p.key(key));
  assert.equal(document.activeElement.dataset.card, Z13, "the switch is off meanwhile, its card holds the focus");
  await settle();
  assert.equal(document.activeElement, p.key(key));
});

test("a read that began before a change is not drawn over it", async (t) => {
  const p = await page(t, { nodes: macNodes({ members: [], outbound: [online([far(FAR, "spare")])] }), answer: (method, path, sent, server) => { server.nodes.outbound[0].status.accounts[0].enabled = false; } });
  const gate = Promise.withResolvers();
  const was = structuredClone(p.server.nodes);
  const real = globalThis.fetch;
  let held = false;
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (url.endsWith("/nodes") && options.method === "GET" && !held) {
      held = true;
      await gate.promise;
      return Response.json(was);
    }
    return real(url, options);
  });
  p.button("Refresh").click();
  await settle();
  flip(p.key(`${Z13}:browser:${FAR}:on`));
  await settle();
  gate.resolve();
  await settle();
  assert.equal(p.key(`${Z13}:browser:${FAR}:on`).checked, false);
});
