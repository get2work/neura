import { test } from "node:test";
import assert from "node:assert/strict";
import { Event, html } from "./dom_stub.mjs";
import { load, loadDashboard } from "./assets.mjs";

const { createMcp } = await load("mcp.js");
const { createPairing } = await load("pairing.js");
const { session } = await load("api.js");
const path = "/ui/api/paired-mcp";
const z13 = { id: `d-${"1".repeat(32)}`, name: "Flow Z13", direction: "outbound", revision: null, tools: [] };
const mac = { id: `d-${"2".repeat(32)}`, name: "Mac mini", online: true, revision: "a".repeat(32),
  tools: [{ server: "notes", tool: "find" }, { server: "notes", tool: "read" }, { server: "lab", tool: "test" }] };
const model = "local/test";
const preview = { server: "notes", tools: [
  { tool: "find", description: "Find <img> matching notes", stamp: "b".repeat(64) },
  { tool: "read", description: "Read notes", stamp: "c".repeat(64) },
] };
const servers = [{ name: "notes", auto_approve: ["find", "read"] }, { name: "lab" },
  { name: "off", disabled: true }, { name: "neura", is_self: true }];
const idle = () => new Promise((resolve) => setImmediate(resolve));
const dialog = () => document.querySelector("dialog");
const button = (name, root = document) => root.querySelectorAll("button").find((node) => node.textContent === name);
async function click(name, root) {
  const item = button(name, root);
  assert.ok(item && !item.disabled && !item.hidden, name);
  item.focus();
  item.click();
  await idle();
}
const answer = (name) => click(name, dialog());
function choose(select, value) {
  assert.ok(!select.disabled && select.options.some((option) => option.value === value));
  select.value = value;
  select.dispatchEvent(new Event("change"));
}
function check(input, checked = true) {
  assert.ok(!input.disabled);
  input.checked = checked;
  input.dispatchEvent(new Event("change"));
}
function task(value) {
  const box = document.querySelector(".paired-mcp textarea");
  box.value = value;
  box.dispatchEvent(new Event("input"));
  return box;
}
const refusal = (status, code) => Response.json({ error: { code, message: "private details" } }, { status });

async function page(t, state = {}, options = {}) {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  globalThis.location = { hostname: options.hostname ?? "127.0.0.1", hash: "#mcp" };
  document.hidden = false;
  const data = { status: structuredClone({ peers: [z13], sources: [mac], model, activity: [], ...state }),
    reads: 0, writes: [], servers: structuredClone(servers), ...options };
  t.mock.method(globalThis, "fetch", async (url, init) => {
    if (url === "/ui/api/session") return data.session ?? Response.json({ token: "dashboard" });
    if (url === "/ui/api/mcp") return Response.json({ servers: data.servers });
    if (url === path && init.method === "GET") {
      data.reads++;
      return data.pending ?? Response.json(data.status);
    }
    const body = JSON.parse(init.body);
    data.writes.push([url, init.method, body, init.headers["X-QP-Token"]]);
    if (url === "/ui/api/mcp/notes/tools") return Response.json({ ok: true, tools: [{ name: "find", allowed: true, auto: true }] });
    if (url === "/ui/api/mcp/notes") {
      const server = data.servers[0];
      if (body.auto_approve) server.auto_approve = ["read"];
      if (body.disabled !== undefined) server.disabled = body.disabled;
      return Response.json(server);
    }
    data.signal = init.signal;
    if (data.reply) return data.reply;
    if (url === `${path}/preview`) return Response.json(preview);
    if (url === `${path}/run`) return Response.json({ answer: "<script>**plain**</script>", calls: ["notes:read"] });
    if (url !== `${path}/share`) return refusal(404);
    const row = data.status.peers.find((peer) => peer.id === body.device);
    if (row.revision !== body.expected) return refusal(409);
    row.tools = body.tools.map(({ server, tool }) => ({ server, tool }));
    row.revision = String(data.writes.length).repeat(32);
    return Response.json({ ok: true });
  });
  const panel = document.createElement("section");
  document.body.append(panel);
  const tab = createMcp(panel);
  t.after(() => {
    tab.hide();
    dialog()?.close();
    document.body.replaceChildren();
    delete globalThis.location;
  });
  assert.equal(data.reads, 0);
  tab.show();
  await idle();
  const card = panel.querySelector(".paired-mcp");
  const [owner, client] = card.querySelectorAll("section");
  const [target, server, source] = card.querySelectorAll("select");
  return { data, tab, card, owner, client, target, server, source, async tick(ms = 10000) { t.mock.timers.tick(ms); await idle(); } };
}

const post = (action, body) => [`${path}/${action}`, "POST", { ...body, confirm: true }, "dashboard"];
async function selectTool({ owner, target, server }) {
  choose(target, z13.id);
  choose(server, "notes");
  await click("Preview tools");
  await answer("Start and preview");
  check(owner.querySelector("input"));
}

test("a pairing links to MCP; an empty roster leaves downstream MCP available", async (t) => {
  const { card, data, tick } = await page(t, { peers: [], sources: [] });
  const pairing = createPairing({}).node;
  assert.equal(pairing.querySelector("a").href, "#mcp");
  assert.match(pairing.textContent, /Share MCP tools.*separate.*local models and Qwen/);
  assert.match(card.textContent, /Sharing is off/);
  assert.equal(card.querySelector(".paired-mcp-panes").hidden, true);
  assert.equal(card.querySelector("a").href, "#local");
  await tick();
  assert.deepEqual(data.writes, []);
  assert.ok(button("Add server"));
});

test("remote dashboards never read or change paired tools", async (t) => {
  const { card, data, tick } = await page(t, {}, { hostname: "192.168.1.11" });
  await tick(60000);
  assert.equal(data.reads, 0);
  assert.match(card.textContent, /directly on each computer/);
  assert.ok(button("Show tools"));
});

test("opt-in preview, save one receipt, keep other servers, revoke offline without starting anything", async (t) => {
  const other = { server: "gone", tool: "cached", extra: "private" };
  const { data, owner, target, server, tick } = await page(t, { peers: [{ ...z13, direction: "inbound", tools: [other], revision: mac.revision }], sources: [] });
  assert.match(owner.textContent, /Off by default/);
  assert.deepEqual(server.options.map((option) => option.value), ["", "notes", "lab"]);
  assert.ok(button("Preview tools").disabled);
  choose(target, z13.id);
  choose(server, "notes");
  await click("Preview tools");
  assert.match(dialog().textContent, /Start notes.*does not share/);
  await answer("Cancel");
  assert.deepEqual(data.writes, []);
  await click("Preview tools");
  await answer("Start and preview");
  assert.deepEqual(data.writes, [post("preview", { server: "notes" })]);
  assert.ok(button("Save sharing").disabled);
  assert.equal(owner.querySelector("img"), null);
  assert.match(owner.textContent, /Find <img>/);
  const box = owner.querySelector("input");
  check(box);
  box.focus();
  await tick();
  assert.equal(owner.querySelector("input"), box);
  assert.ok(box.checked);
  await click("Save sharing");
  assert.match(dialog().textContent, /Flow Z13 \(11111111\).*notes: find.*without asking.*read or change.*Still shared: gone: cached/);
  assert.ok(!html(document.body).includes(preview.tools[0].stamp));
  await answer("Cancel");
  assert.equal(data.writes.length, 1);
  await click("Save sharing");
  await answer("Save sharing");
  const kept = { server: "gone", tool: "cached" };
  assert.deepEqual(data.writes[1], post("share", { device: z13.id, expected: mac.revision,
    tools: [kept, { server: "notes", tool: "find", stamp: preview.tools[0].stamp }] }));
  assert.match(owner.textContent, /2 tools shared/);
  data.servers = [];
  await click("Refresh");
  assert.ok(button("Preview tools").disabled);
  await click("Revoke", owner);
  assert.match(dialog().textContent, /Flow Z13.*gone.*Still shared: notes: find/);
  await answer("Revoke access");
  assert.deepEqual(data.writes[2], post("share", { device: z13.id, expected: "2".repeat(32), tools: [mac.tools[0]] }));
  await click("Revoke", owner);
  await answer("Revoke access");
  assert.deepEqual(data.writes[3], post("share", { device: z13.id, expected: "3".repeat(32), tools: [] }));
  assert.equal(button("Revoke", owner), undefined);
});

test("revoke a whole device, including absent servers, checking the latest revision", async (t) => {
  const { data, target, tick } = await page(t, { peers: [{ ...z13, tools: mac.tools, revision: mac.revision }] }, { servers: [] });
  choose(target, z13.id);
  await click("Revoke all");
  data.status.peers[0].revision = "d".repeat(32);
  await tick();
  await answer("Revoke access");
  assert.deepEqual(data.writes, []);
  await click("Revoke all");
  await answer("Revoke access");
  assert.deepEqual(data.writes, [post("share", { device: z13.id, expected: "d".repeat(32), tools: [] })]);
});

test("local Always allow and enable switches retire a preview and update choices", async (t) => {
  const p = await page(t);
  await selectTool(p);
  await click("Show tools");
  const server = document.querySelector(".server");
  check(server.querySelectorAll("input")[2], false);
  await idle();
  assert.equal(button("Save sharing"), undefined);
  await selectTool(p);
  check(server.querySelector("input"), false);
  await idle();
  assert.equal(button("Save sharing"), undefined);
  assert.equal(p.server.value, "");
  assert.deepEqual(p.server.options.map((item) => item.value), ["", "lab"]);
  check(server.querySelector("input"));
  await idle();
  assert.deepEqual(p.server.options.map((item) => item.value), ["", "notes", "lab"]);
});

test("stale, denied and malformed payloads fail closed without retries or echoing errors", async (t) => {
  const p = await page(t);
  const { data, owner, target, server, card } = p;
  choose(target, z13.id);
  choose(server, "notes");
  for (const reply of [Response.json({ ...preview, server: "lab" }), Response.json({ server: "notes", tools: [mac.tools[0]] }), refusal(403, "bad_ui_token")]) {
    data.reply = reply;
    await click("Preview tools");
    await answer("Start and preview");
    assert.equal(button("Save sharing"), undefined);
  }
  assert.equal(data.writes.length, 3);
  assert.match(owner.textContent, /restarted.*No retry/);
  data.reply = null;
  await selectTool(p);
  await click("Save sharing");
  data.status.peers[0].revision = "d".repeat(32);
  await answer("Save sharing");
  assert.deepEqual(data.writes[4], post("share", { device: z13.id, expected: null,
    tools: [{ server: "notes", tool: "find", stamp: preview.tools[0].stamp }] }));
  assert.match(owner.textContent, /changed.*No retry/);
  assert.equal(button("Save sharing"), undefined);
  await selectTool(p);
  await click("Save sharing");
  data.reply = refusal(403, "bad_ui_token");
  await answer("Save sharing");
  assert.equal(data.writes.length, 7);
  assert.match(owner.textContent, /restarted.*No retry/);
  data.status.peers[0].revision = "invalid";
  await click("Refresh tools");
  assert.match(card.textContent, /Could not check/);
  assert.equal(card.querySelector(".paired-mcp-panes").hidden, true);
  assert.doesNotMatch(card.textContent, /private details/);
});

test("one chosen provider, explicit servers, exact key, UTF-8 limit, plain answers and metadata only", async (t) => {
  const other = { ...mac, id: z13.id, name: "Desk", online: false };
  const { data, client, source, card, tick } = await page(t, { sources: [other, mac] });
  const copied = [];
  const original = Object.getOwnPropertyDescriptor(navigator, "clipboard");
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText: (text) => copied.push(text) } });
  t.after(() => {
    if (original) Object.defineProperty(navigator, "clipboard", original);
    else delete navigator.clipboard;
  });
  choose(source, other.id);
  assert.match(client.textContent, /Offline.*Wake/);
  assert.equal(client.querySelector("input"), null);
  assert.equal(client.querySelector(".copy-btn"), null);
  choose(source, mac.id);
  assert.match(client.textContent, /Online.*notes.*find, read.*lab.*test.*local\/test/);
  client.querySelector(".copy-btn").click();
  assert.deepEqual(copied, [`paired:${mac.id}:${mac.revision}:notes`]);
  task("check");
  assert.ok(button("Run with tools").disabled);
  check(client.querySelector("input"));
  task("é".repeat(8193));
  assert.match(client.textContent, /16 KiB/);
  assert.ok(button("Run with tools").disabled);
  task("é".repeat(8192));
  assert.ok(!button("Run with tools").disabled);
  const box = task("Find my note");
  box.focus();
  const row = { server: "notes", tool: "read", name: mac.name, device: mac.id, at: 1900000000, duration_ms: 25,
    direction: "sent", status: "ok", args: "private details", result: "untrusted" };
  data.status.activity = [row, { ...row, status: "error", direction: "served" }];
  await tick();
  assert.equal(document.activeElement, box);
  assert.equal(box.value, "Find my note");
  assert.ok(client.querySelector("input").checked);
  assert.match(card.querySelector("details").textContent, /Sent to.*Mac mini.*notes: read.*25 ms.*OK.*Served for.*Error/);
  assert.doesNotMatch(html(card), /private details|untrusted/);
  await click("Run with tools");
  assert.match(dialog().textContent, /local\/test.*this computer.*arguments.*Mac mini.*notes: find, read.*change data.*fallback/);
  assert.doesNotMatch(dialog().textContent, /Desk|lab/);
  await answer("Cancel");
  assert.deepEqual(data.writes, []);
  await click("Run with tools");
  await answer("Run with tools");
  assert.deepEqual(data.writes, [post("run", { device: mac.id, revision: mac.revision, servers: ["notes"], model, task: "Find my note" })]);
  assert.match(html(client), /Calls: notes:read.*&lt;script&gt;\*\*plain\*\*&lt;\/script&gt;/);
  check(client.querySelectorAll("input")[1]);
  data.reply = refusal(403, "bad_ui_token");
  await click("Run with tools");
  await answer("Run with tools");
  assert.equal(data.writes.length, 2);
  assert.deepEqual(data.writes[1][2].servers, ["notes", "lab"]);
  assert.match(client.textContent, /restarted.*No retry/);
  assert.doesNotMatch(client.textContent, /private details|plain/);
});

test("changes during consent withdraw the offer; no model or access means no run", async (t) => {
  const { data, client, tick } = await page(t);
  task("hello");
  check(client.querySelector("input"));
  await click("Run with tools");
  data.status.model = null;
  await tick();
  await answer("Run with tools");
  assert.match(client.textContent, /verified managed model.*No fallback/);
  assert.equal(client.querySelector("a").href, "#local");
  assert.ok(button("Run with tools").disabled);
  data.status.model = model;
  await click("Refresh tools");
  await click("Run with tools");
  data.status.sources[0].revision = "e".repeat(32);
  await tick();
  await answer("Run with tools");
  assert.ok(button("Run with tools").disabled);
  data.status.sources[0].tools = [];
  await tick();
  assert.match(client.textContent, /No shared tools/);
  assert.deepEqual(data.writes, []);
});

test("cancellation aborts a slow run even if refresh fails; late answers are ignored", async (t) => {
  const { data, client, tick } = await page(t);
  const waiting = Promise.withResolvers();
  data.reply = waiting.promise;
  check(client.querySelector("input"));
  task("run");
  await click("Run with tools");
  await answer("Run with tools");
  assert.ok(button("Run with tools").disabled);
  data.pending = refusal(503);
  await tick(20000);
  assert.equal(data.signal.aborted, false);
  assert.equal(client.hidden, false);
  data.pending = null;
  await click("Cancel run");
  assert.equal(data.signal.aborted, true);
  waiting.resolve(Response.json({ answer: "late answer", calls: [] }));
  await idle();
  assert.match(client.textContent, /Cancelled.*already sent/);
  assert.doesNotMatch(client.textContent, /late answer/);
  assert.equal(data.writes.length, 1);
});

test("poll only while shown; hiding during session acquisition invalidates a confirmed task", async (t) => {
  const { data, client, tab, tick } = await page(t);
  const waiting = Promise.withResolvers();
  data.session = waiting.promise;
  const pending = session(true);
  check(client.querySelector("input"));
  task("do not send");
  await click("Run with tools");
  await answer("Run with tools");
  tab.hide();
  await tick(12000);
  assert.equal(data.reads, 1);
  tab.show();
  await idle();
  assert.equal(data.reads, 2);
  waiting.resolve(Response.json({ token: "dashboard" }));
  await pending;
  await idle();
  assert.deepEqual(data.writes, []);
});

test("returning to an unchanged catalogue restores the unsent task and its controls immediately", async (t) => {
  const { data, tab, client } = await page(t);
  check(client.querySelector("input"));
  const draft = task("keep my input");
  tab.hide();
  tab.show();
  await idle();
  assert.equal(draft.value, "keep my input");
  assert.equal(client.querySelector("input").checked, true);
  assert.equal(button("Run with tools").disabled, false);
  assert.deepEqual(data.writes, []);
});

test("Restart now warns about a task even after leaving MCP, but not once cleared", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  // loadDashboard sets only the hash. Paired tools require a local hostname at startup.
  const address = { hostname: "127.0.0.1" };
  Object.defineProperty(globalThis, "location", { configurable: true, get: () => address, set: (value) => Object.assign(address, value) });
  const control = { id: "one", restart: { possible: true }, waiting: [{ label: "Port" }] };
  const calls = await loadDashboard(t, {
    session: { token: "stub" }, status: { server: {}, health: {} }, usage: { updated_at: new Date().toISOString() }, control,
    "paired-mcp": { peers: [], sources: [mac], model, activity: [] }, mcp: { servers },
  }, "#mcp");
  const bar = document.getElementById("banner-restart");
  const posts = () => calls.filter(([method]) => method === "POST");
  const draft = task("Find my private note");
  for (const hash of ["#mcp", "#logs"]) {
    if (location.hash !== hash) {
      location.hash = hash;
      window.dispatchEvent(new Event("hashchange"));
      await idle();
    }
    assert.equal(document.getElementById("panel-mcp").hidden, hash !== "#mcp");
    await click("Restart now", bar);
    assert.match(dialog()?.textContent ?? "", /lost then: your task in the MCP tab\./);
    assert.deepEqual(posts(), []);
    await answer("Cancel");
    assert.equal(draft.value, "Find my private note");
  }
  location.hash = "#mcp";
  window.dispatchEvent(new Event("hashchange"));
  await idle();
  task("");
  await click("Restart now", bar);
  assert.equal(dialog(), null);
  assert.deepEqual(posts(), [["POST", "/ui/api/control/restart"]]);
});
