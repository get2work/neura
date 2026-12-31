import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load, loadDashboard } from "./assets.mjs";

const { createMcp } = await load("mcp.js");
const { session } = await load("api.js");
const rev = "a".repeat(64);
const next = "b".repeat(64);
const path = "/ui/api/mcp/desk";
const names = ["notes_read", "ping", "notes_write", "other-info", "files.list", "files.save"];
const idle = () => new Promise((resolve) => setImmediate(resolve));
const button = (label, root = document) => root.querySelectorAll("button").find((node) => node.textContent === label);
const input = (label) => document.querySelectorAll(".server input").find((node) => node.getAttribute("aria-label") === label);
const dialog = () => document.querySelector("dialog");
async function click(label, root) {
  const node = button(label, root);
  assert.ok(node && !node.hidden && !node.disabled, label);
  node.click();
  await idle();
}
async function set(label, value = true) {
  const node = input(label);
  assert.ok(node && !node.disabled, label);
  node.focus();
  node.checked = value;
  node.indeterminate = false;
  node.dispatchEvent(new Event("change"));
  await idle();
}

async function page(t, options = {}) {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  globalThis.location = { hostname: "localhost", hash: "#mcp" };
  const state = {
    reads: 0, probes: [], writes: [], revision: rev, names,
    server: { name: "desk", allowed_tools: ["notes_read", "ping"], auto_approve: ["notes_read", "notes_write"] },
    ...options,
  };
  t.mock.method(globalThis, "fetch", async (url, init) => {
    if (url === "/ui/api/session") return state.token ?? Response.json({ token: "test" });
    if (url === "/ui/api/paired-mcp") return state.pending ?? Response.json({ peers: state.peers ?? [], sources: [], activity: [], model: null });
    if (url === "/ui/api/mcp-transfer") return Response.json({ pending: [] });
    if (url === "/ui/api/mcp") {
      state.reads++;
      return Response.json({ servers: [state.server] });
    }
    const body = JSON.parse(init.body);
    if (url === `${path}/tools`) {
      state.probes.push(body);
      const tools = state.names.map((name) => ({ name, allowed: state.server.allowed_tools?.includes(name) ?? true,
        auto: state.server.auto_approve.includes(name), description: "<img>" }));
      return state.list ?? Response.json({ ok: true, tools, revision: state.revision });
    }
    state.writes.push([url, init.method, body]);
    return state.reply ?? Response.json({ ...state.server, revision: next });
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
  await tab.show();
  await click("Show tools");
  return { tab, panel, state };
}

const write = (body) => [path, "POST", body];

test("category and server counts reflect the listed tools, not dormant grants", async (t) => {
  const { state, panel } = await page(t);
  assert.deepEqual(state.probes, [{ bulk: true }]);
  assert.equal(panel.querySelector("img"), null);
  assert.equal(input("Allow all on desk").indeterminate, true);
  assert.equal(input("Always allow all on desk").indeterminate, true);
  assert.equal(input("Allow all in notes on desk").indeterminate, true);
  assert.equal(input("Always allow all in notes on desk").checked, true);
  assert.equal(input("Always allow all in files on desk").disabled, true);
  assert.equal(input("Always allow notes_write without asking").checked, false);
  assert.equal(input("Always allow notes_write without asking").disabled, true);
  assert.match(input("Allow all in Other on desk").closest("tr").textContent, /Other.*2 tools.*1\/2/);
  assert.equal(input("Allow all in other on desk"), undefined);
  state.server.allowed_tools.push("notes_write");
  state.server.auto_approve = ["notes_read"];
  await set("Allow all in notes on desk");
  assert.deepEqual(state.writes, [write({ revision: rev, allowed: { notes_read: true, notes_write: true } })]);
  assert.equal(input("Allow notes_write").checked, true);
  assert.equal(input("Always allow notes_write without asking").checked, false);
  assert.equal(input("Always allow all in notes on desk").indeterminate, true);
  state.server.allowed_tools = ["ping"];
  state.server.auto_approve = [];
  await set("Allow notes_read", false);
  assert.deepEqual(state.writes[1], write({ revision: next, allowed: { notes_read: false } }));
  assert.equal(input("Allow notes_write").checked, false);
  assert.equal(input("Always allow all in notes on desk").disabled, true);
});

test("confirm the exact allowed subset before granting unattended access; cancellation restores mixed state", async (t) => {
  const { state } = await page(t);
  const label = "Always allow all on desk";
  await set(label);
  assert.match(dialog().textContent, /desk.*without asking.*notes_read.*ping/);
  assert.doesNotMatch(dialog().textContent, /notes_write|files/);
  await click("Cancel", dialog());
  assert.deepEqual(state.writes, []);
  assert.equal(input(label).indeterminate, true);
  await set(label);
  state.server.auto_approve.push("ping");
  await click("Always allow", dialog());
  assert.deepEqual(state.writes, [write({ revision: rev, auto_approve: { notes_read: true, ping: true } })]);
  assert.equal(input(label).checked, true);
  assert.equal(input(label).indeterminate, false);
  state.server.auto_approve = [];
  await set(label, false);
  assert.equal(dialog(), null);
  assert.deepEqual(state.writes[1], write({ revision: next, auto_approve: { notes_read: false, ping: false } }));
});

test("approving an unrelated tool rechecks sharing after an older poll, without restarting or resharing", async (t) => {
  const peer = { id: `d-${"1".repeat(32)}`, name: "Studio", direction: "inbound", revision: "a".repeat(32),
    tools: [{ server: "desk", tool: "notes_read" }] };
  const { state, panel } = await page(t, { peers: [peer] });
  const owner = panel.querySelector(".paired-mcp section");
  assert.match(owner.textContent, /Shared with 1 device.*1 tool shared/);
  const waiting = Promise.withResolvers();
  const stale = Response.json({ peers: [peer], sources: [], activity: [], model: null });
  state.pending = waiting.promise;
  await click("Refresh tools");
  await set("Always allow all on desk");
  state.server.auto_approve.push("ping");
  peer.tools[0].inactive = true;
  state.pending = null;
  await click("Always allow", dialog());
  waiting.resolve(stale);
  await idle();
  assert.match(owner.textContent, /Not sharing.*1 tool paused.*Review tools/);
  assert.doesNotMatch(owner.textContent, /Shared with|1 tool shared/);
  assert.ok(input("Always allow notes_read without asking").checked);
  assert.deepEqual(state.probes, [{ bulk: true }]);
  assert.deepEqual(state.writes, [write({ revision: rev, auto_approve: { notes_read: true, ping: true } })]);
});

test("Share tools to Set permissions focuses the allowed subset; a category grant never includes blocked or unrelated tools", async (t) => {
  const peer = { id: `d-${"1".repeat(32)}`, name: "Studio", direction: "inbound", revision: null, tools: [] };
  const { state } = await page(t, { peers: [peer], server: { name: "desk", allowed_tools: ["notes_read", "ping"], auto_approve: [] } });
  await click("Hide tools");
  await click("Share tools", document.querySelector(".server"));
  await click("Set permissions");
  assert.equal(document.activeElement, input("Always allow all on desk"));
  assert.deepEqual(state.writes, []);
  await set("Always allow all in notes on desk");
  assert.match(dialog().textContent, /desk.*1 tool.*notes_read/);
  assert.doesNotMatch(dialog().textContent, /notes_write|ping/);
  state.server.auto_approve = ["notes_read"];
  await click("Always allow", dialog());
  assert.deepEqual(state.writes, [write({ revision: rev, auto_approve: { notes_read: true } })]);
  assert.equal(input("Always allow all on desk").indeterminate, true);
  assert.equal(input("Always allow all in notes on desk").checked, true);
  assert.equal(button("Share all eligible").disabled, false);
});

test("exact names for each separator and prototype keys, no wildcard or implicit future approvals", async (t) => {
  const tools = ["a:b", "a:c", "b.c", "b.d", "c/d", "c/e", "d__e", "d__f", "e_f", "e_g", "f-g", "f-h", "__proto__", "constructor"];
  const { state } = await page(t, { names: tools, server: { name: "desk", allowed_tools: null, auto_approve: [] } });
  for (const prefix of "abcdef") assert.equal(input(`Allow all in ${prefix} on desk`).checked, true);
  state.server.allowed_tools = [];
  await set("Allow all on desk", false);
  assert.deepEqual(state.writes, [write({ revision: rev, allowed: Object.fromEntries(tools.map((name) => [name, false])) })]);
  assert.equal(input("Always allow all on desk").disabled, true);
  state.server.allowed_tools = tools;
  await set("Allow all on desk");
  assert.deepEqual(state.writes[1], write({ revision: next, allowed: Object.fromEntries(tools.map((name) => [name, true])) }));
});

test("no categories when every prefix is a singleton", async (t) => {
  const { panel } = await page(t, { names: ["a_b", "c_d", "ping"] });
  assert.equal(panel.querySelectorAll("table input").length, 8);
  assert.equal(input("Allow all in Other on desk"), undefined);
});

test("real Other prefixes never hide tools behind the catch-all group", async (t) => {
  const tools = ["Other_a", "Other_b", "Other tools/c", "Other tools/d", "ping"];
  await page(t, { names: tools });
  for (const name of tools) assert.ok(input(`Allow ${name}`), name);
});

test("display namespaced permissions after a write without ever posting an alias", async (t) => {
  const { state } = await page(t, { server: { name: "desk", allowed_tools: ["files.list"], auto_approve: ["files.list"] } });
  state.server.allowed_tools = ["desk__files_list", "notes_read"];
  state.server.auto_approve = ["desk__files_list"];
  await set("Allow notes_read");
  assert.deepEqual(state.writes, [write({ revision: rev, allowed: { notes_read: true } })]);
  assert.equal(input("Allow files.list").checked, true);
  assert.equal(input("Always allow files.list without asking").checked, true);
  await set("Always allow files.list without asking", false);
  assert.deepEqual(state.writes[1], write({ revision: next, auto_approve: { "files.list": false } }));
});

test("legacy tool switches remain, but restoring an old grant needs confirmation", async (t) => {
  const { state } = await page(t, { revision: undefined });
  assert.equal(input("Allow all on desk"), undefined);
  await set("Allow notes_write");
  assert.match(dialog().textContent, /desk.*without asking.*notes_write/);
  await click("Cancel", dialog());
  assert.equal(input("Allow notes_write").checked, false);
  await set("Allow notes_write");
  state.server.allowed_tools.push("notes_write");
  state.reply = Response.json(state.server);
  await click("Always allow", dialog());
  assert.deepEqual(state.writes, [write({ allowed: { notes_write: true } })]);
  assert.equal(input("Always allow notes_write without asking").checked, true);
});

test("duplicate and unusable raw keys or malformed revisions never create editable rows", async (t) => {
  const { state, panel } = await page(t, { names: ["repeat", "repeat"] });
  assert.match(panel.textContent, /duplicate/i);
  for (const names of [["*"], [""], ["name\n"], ["read", "desk__read"], ["files.list", "files_list"], ["ok"]]) {
    state.names = names;
    state.revision = names[0] === "ok" ? "short" : undefined;
    await click("Try again");
    assert.equal(panel.querySelector("table input"), null);
  }
  state.names = [];
  state.revision = rev;
  await click("Try again");
  assert.match(panel.textContent, /offers no tools/);
  assert.deepEqual(state.writes, []);
});

test("one pending change locks switches and refresh; rejection reloads config, not the server", async (t) => {
  const { state, panel } = await page(t);
  const pending = Promise.withResolvers();
  state.reply = pending.promise;
  const old = input("Allow ping");
  await set("Allow all in files on desk");
  assert.ok(panel.querySelectorAll(".server input, .server button").every((node) => node.disabled));
  assert.ok(button("Refresh").disabled);
  old.checked = false;
  old.dispatchEvent(new Event("change"));
  await idle();
  assert.equal(state.writes.length, 1);
  state.server.allowed_tools = ["notes_read"];
  pending.resolve(Response.json({ error: { message: "changed", code: "mcp_changed" } }, { status: 409 }));
  await idle();
  assert.equal(state.reads, 2);
  assert.equal(state.probes.length, 1);
  assert.match(panel.textContent, /changed/i);
  await click("Show tools");
  assert.equal(input("Allow ping").checked, false);
  old.dispatchEvent(new Event("change"));
  await idle();
  assert.equal(state.writes.length, 1);
});

test("bad token and incomplete write responses do not silently retry or fall back to unversioned writes", async (t) => {
  const { state } = await page(t);
  state.reply = Response.json({ error: { code: "bad_ui_token" } }, { status: 403 });
  await set("Allow ping", false);
  assert.deepEqual(state.writes, [write({ revision: rev, allowed: { ping: false } })]);
  await click("Show tools");
  state.reply = Response.json(state.server);
  await set("Allow ping", false);
  assert.equal(state.writes.length, 2);
  assert.equal(state.reads, 3);
  assert.ok(button("Show tools"));
});

test("leaving MCP during confirmation or session lookup invalidates consent", async (t) => {
  const { state, tab } = await page(t);
  await set("Always allow all on desk");
  tab.hide();
  await tab.show();
  await click("Always allow", dialog());
  if (button("Show tools")) await click("Show tools");
  const waiting = Promise.withResolvers();
  state.token = waiting.promise;
  const token = session(true);
  await set("Always allow all on desk");
  await click("Always allow", dialog());
  tab.hide();
  waiting.resolve(Response.json({ token: "late" }));
  await token;
  await idle();
  assert.deepEqual(state.writes, []);
});

test("a late listing cannot populate a replacement server", async (t) => {
  const pending = Promise.withResolvers();
  const { state } = await page(t, { list: pending.promise });
  state.server.target = "replacement";
  await click("Refresh");
  pending.resolve(Response.json({ ok: true, revision: rev, tools: [{ name: "old", allowed: true, auto: false }] }));
  await idle();
  assert.equal(input("Allow old"), undefined);
  assert.ok(button("Show tools"));
});

test("the MCP entry point exposes Show tools but no Share on remote dashboards", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  const calls = await loadDashboard(t, {
    session: { token: "stub" }, status: { server: {}, health: {} }, usage: { updated_at: new Date().toISOString() },
    mcp: { servers: [{ name: "desk", auto_approve: [], allowed_tools: null }] },
    tools: { ok: true, revision: rev, tools: [{ name: "ping", allowed: true, auto: false }] },
  }, "#mcp");
  assert.equal(button("Share"), undefined);
  assert.equal(button("Share tools"), undefined);
  assert.ok(!calls.some(([, url]) => url.startsWith("/ui/api/mcp-transfer")));
  await click("Show tools");
  assert.equal(input("Allow all on desk").checked, true);
  assert.deepEqual(calls.filter(([method]) => method === "POST"), [["POST", `${path}/tools`]]);
});
