import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load, loadDashboard } from "./assets.mjs";

const { createMcp } = await load("mcp.js");
const { session } = await load("api.js");
const path = "/ui/api/mcp-transfer";
const z13 = { id: `d-${"1".repeat(32)}`, name: "Flow Z13", direction: "outbound", revision: null, tools: [] };
const mac = { id: `d-${"2".repeat(32)}`, name: "Mac mini", direction: "inbound", revision: null, tools: [] };
const entry = { name: "notes", transport: "stdio", command: "node", args: ["service.js", "./My Notes"],
  cwd: "D:\\work", url: null, timeout: 12.5, env_keys: [], header_keys: [] };
const stamp = "b".repeat(64);
const offer = { device: mac.id, name: mac.name, id: "a".repeat(32), stamp, entry };
const decision = { device: mac.id, id: offer.id, stamp, confirm: true };
const idle = () => new Promise((resolve) => setImmediate(resolve));
const dialog = () => document.querySelector("dialog");
const button = (label, root = document) => root.querySelectorAll("button").find((node) => node.textContent === label);
const refusal = (status, code) => Response.json({ error: { code, message: "private detail" } }, { status });
async function click(label, root) {
  const control = button(label, root);
  assert.ok(control && !control.disabled && !control.hidden, label);
  control.focus();
  control.click();
  await idle();
}
async function choose(peer) {
  const select = dialog().querySelector("select");
  assert.ok(select.options.some((option) => option.value === peer.id));
  select.value = peer.id;
  select.dispatchEvent(new Event("change"));
  await idle();
}

async function page(t, options = {}) {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  globalThis.location = { hostname: options.host ?? "localhost", hash: "#mcp" };
  document.hidden = false;
  const state = { reads: 0, writes: [], peers: [mac, z13], pending: [], servers: [{ name: "notes", transport: "stdio",
    allowed_tools: [], auto_approve: [], env: { API_KEY: "not for transfer" } }], preview: { entry, stamp }, ...options };
  t.mock.method(globalThis, "fetch", async (url, init) => {
    if (url === "/ui/api/session") return state.session ?? Response.json({ token: "test" });
    if (url === "/ui/api/paired-mcp") return state.paired ?? Response.json({ peers: state.peers, sources: [], activity: [], model: null });
    if (url === "/ui/api/mcp") return Response.json({ servers: state.servers });
    if (url === path && init.method === "GET") {
      state.reads++;
      return state.poll ?? Response.json({ pending: state.pending });
    }
    const body = JSON.parse(init.body);
    state.writes.push([url, init.method, body]);
    if (state.reply) return state.reply;
    if (url === `${path}/preview`) return Response.json(state.preview);
    if (url === `${path}/send`) return Response.json({ ok: true, id: offer.id });
    if (url === `${path}/dismiss` || url === `${path}/accept`) {
      state.pending = state.pending.filter((item) => item.id !== body.id || item.device !== body.device);
      if (body.config) state.servers.push({ ...body.config, allowed_tools: null, auto_approve: [] });
      return Response.json({ ok: true, name: body.config?.name });
    }
    return refusal(404);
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
  assert.equal(state.reads, 0);
  await tab.show();
  await idle();
  return { state, tab, panel, async tick(ms = 8000) { t.mock.timers.tick(ms); await idle(); } };
}
const write = (action, body) => [`${path}/${action}`, "POST", body];
const preview = (peer) => write("preview", { server: entry.name, device: peer.id, confirm: true });
const send = (peer) => write("send", { server: entry.name, device: peer.id, stamp, confirm: true });

test("Share previews the full server for one of two peers, without listing tools or sending permissions or values", async (t) => {
  const { state } = await page(t, { preview: { entry: { ...entry, env_keys: ["API_KEY"] }, stamp } });
  await click("Share");
  assert.equal(dialog().querySelector("select").value, "");
  assert.ok(button("Send copy").disabled);
  assert.deepEqual(state.writes, []);
  await choose(z13);
  assert.deepEqual(state.writes, [preview(z13)]);
  const text = dialog().textContent;
  for (const word of ["notes", "stdio", "node", JSON.stringify(entry.args), entry.cwd, "12.5 s", "API_KEY", "15 minutes", "locally", "cannot revoke"]) {
    assert.ok(text.includes(word), word);
  }
  assert.doesNotMatch(text, /not for transfer/);
  await click("Cancel");
  assert.deepEqual(state.writes, [preview(z13)]);
  await click("Share");
  await choose(mac);
  const submit = button("Send copy");
  submit.click();
  submit.click();
  await idle();
  assert.deepEqual(state.writes, [preview(z13), preview(mac), send(mac)]);
  assert.match(dialog().textContent, /Copy sent to Mac mini.*Review & add/);
  assert.equal(document.activeElement, button("Close", dialog()));
});

test("one recipient previews automatically; secrets, malformed previews and a bad token fail closed without retry", async (t) => {
  const remote = { ...entry, transport: "http", command: null, args: [], cwd: null, url: "https://example.test/mcp", header_keys: ["Authorization"] };
  const { state } = await page(t, { peers: [z13], reply: refusal(409, "mcp_copy_unsafe") });
  await click("Share");
  assert.match(dialog().textContent, /secrets/);
  assert.doesNotMatch(dialog().textContent, /private detail/);
  assert.ok(button("Send copy").disabled);
  await click("Cancel");
  state.reply = null;
  for (const invalid of [{ entry, stamp: "bad" }, { entry: { ...entry, name: "other" }, stamp }, { entry: { ...entry, env: {} }, stamp }]) {
    state.preview = invalid;
    await click("Share");
    assert.ok(button("Send copy").disabled);
    await click("Cancel");
  }
  state.preview = { entry: remote, stamp };
  await click("Share");
  assert.ok(dialog().textContent.includes(remote.url));
  assert.match(dialog().textContent, /Authorization/);
  state.reply = refusal(403, "bad_ui_token");
  await click("Send copy");
  assert.match(dialog().textContent, /restarted.*No retry/);
  assert.deepEqual(state.writes, [...Array(5).fill(preview(z13)), send(z13)]);
});

test("an older preview never replaces the new recipient’s settings; losing the recipient clears consent", async (t) => {
  const waiting = Promise.withResolvers();
  const { state, tick } = await page(t, { reply: waiting.promise });
  await click("Share");
  await choose(z13);
  assert.equal(button("Send copy").disabled, true);
  state.reply = null;
  await choose(mac);
  waiting.resolve(Response.json({ entry: { ...entry, command: "old" }, stamp: "c".repeat(64) }));
  await idle();
  assert.equal(button("Send copy").disabled, false);
  assert.doesNotMatch(dialog().textContent, /Commandold/);
  state.peers = [z13];
  await tick(10000);
  assert.equal(dialog().querySelector("select").value, "");
  assert.equal(button("Send copy").disabled, true);
  assert.deepEqual(state.writes, [preview(z13), preview(mac)]);
});

test("hiding the tab while a send waits for the session cancels it even if reopened", async (t) => {
  const { state, tab } = await page(t, { peers: [z13] });
  await click("Share");
  const waiting = Promise.withResolvers();
  state.session = waiting.promise;
  const token = session(true);
  await click("Send copy");
  tab.hide();
  await tab.show();
  waiting.resolve(Response.json({ token: "new" }));
  await token;
  await idle();
  assert.equal(dialog(), null);
  assert.deepEqual(state.writes, [preview(z13)]);
});

test("an incoming copy appears first even if paired tool status fails; only Add server saves and refreshes the normal list", async (t) => {
  const { state, panel, tick } = await page(t, { paired: refusal(503), servers: [] });
  assert.equal(button("Review & add"), undefined);
  state.pending = [offer];
  await tick();
  assert.ok(panel.textContent.indexOf("Review & add") < panel.textContent.indexOf("Downstream servers"));
  assert.match(panel.querySelector(".mcp-copy").textContent, /notes.*stdio.*Mac mini.*22222222.*all tools/);
  const review = button("Review & add");
  review.focus();
  await tick();
  assert.equal(document.activeElement, button("Review & add"));
  await click("Review & add");
  assert.equal(dialog().querySelector("input").value, entry.name);
  assert.ok(dialog().textContent.includes("service.js"));
  await click("Cancel", dialog());
  assert.equal(panel.querySelector(".server"), null);
  await click("Review & add");
  assert.deepEqual(state.writes, []);
  await click("Add server", dialog());
  assert.deepEqual(state.writes, [write("accept", { ...decision, config: {
    name: entry.name, command: entry.command, args: entry.args, cwd: entry.cwd, url: null, timeout: entry.timeout,
    transport: entry.transport, env: {}, headers: {}, disabled: false,
  } })]);
  assert.equal(dialog(), null);
  assert.equal(button("Review & add"), undefined);
  const server = panel.querySelector(".servers .server");
  assert.match(server.textContent, /notes.*all tools allowed, 0 always allowed/);
  for (const label of ["Show tools", "Share", "Share tools", "Edit", "Delete"]) assert.ok(button(label, server));
});

test("a local name conflict keeps the review and lets the recipient rename without overwriting", async (t) => {
  const { state, panel } = await page(t, { pending: [offer], reply: refusal(409, "mcp_exists") });
  await click("Review & add");
  await click("Add server", dialog());
  const name = dialog().querySelector("input");
  assert.equal(document.activeElement, name);
  assert.equal(state.writes.length, 1);
  assert.doesNotMatch(dialog().textContent, /private detail/);
  name.value = "local-notes";
  state.reply = null;
  await click("Add server", dialog());
  assert.equal(state.writes.length, 2);
  assert.ok(state.writes.every(([url]) => url === `${path}/accept`));
  assert.deepEqual(panel.querySelectorAll(".server .server-name").map((node) => node.textContent), ["notes", "local-notes"]);
});

test("a replacement stamp invalidates an open review; detached and cancelled actions cannot post", async (t) => {
  const { state, tick } = await page(t, { pending: [offer] });
  const old = button("Dismiss");
  await click("Review & add");
  state.pending = [{ ...offer, stamp: "c".repeat(64) }];
  await tick();
  await click("Add server", dialog());
  assert.match(dialog().textContent, /expired/);
  await click("Cancel", dialog());
  old.click();
  assert.equal(dialog(), null);
  await click("Dismiss");
  await click("Cancel", dialog());
  assert.deepEqual(state.writes, []);
  await click("Dismiss");
  await click("Dismiss", dialog());
  assert.deepEqual(state.writes, [write("dismiss", { ...decision, stamp: "c".repeat(64) })]);
  assert.equal(button("Review & add"), undefined);
});

test("a late poll cannot restore a dismissed card and a hidden tab does not poll", async (t) => {
  const { state, tab, tick } = await page(t, { pending: [offer] });
  const waiting = Promise.withResolvers();
  state.poll = waiting.promise;
  await tick();
  state.poll = null;
  await click("Dismiss");
  await click("Dismiss", dialog());
  assert.equal(button("Review & add"), undefined);
  waiting.resolve(Response.json({ pending: [offer] }));
  await idle();
  assert.equal(button("Review & add"), undefined);
  assert.deepEqual(state.writes, [write("dismiss", decision)]);
  tab.hide();
  const reads = state.reads;
  await tick(30000);
  assert.equal(state.reads, reads);
});

test("returning to a review requires a fresh inbox and another explicit Add server", async (t) => {
  const { state, tab, tick } = await page(t, { pending: [offer] });
  await click("Review & add");
  const form = dialog();
  form.querySelector("input").value = "local-notes";
  const add = button("Add server", form);
  const old = Promise.withResolvers();
  state.poll = old.promise;
  await tick();
  document.hidden = true;
  tab.hide();
  const fresh = Promise.withResolvers();
  state.poll = fresh.promise;
  document.hidden = false;
  await tab.show();
  old.resolve(Response.json({ pending: [offer] }));
  await idle();
  assert.ok(form.open);
  assert.ok(add.disabled);
  add.click();
  await idle();
  assert.deepEqual(state.writes, []);
  state.poll = null;
  fresh.resolve(Response.json({ pending: [offer] }));
  await idle();
  assert.deepEqual(state.writes, []);
  await click("Add server", form);
  assert.equal(state.writes.length, 1);
  assert.equal(state.writes[0][2].config.name, "local-notes");
});

test("a sender timeout cancels an approval waiting for a session even after the same copy returns", async (t) => {
  const { state, tick } = await page(t, { pending: [offer] });
  await click("Review & add");
  const form = dialog();
  const waiting = Promise.withResolvers();
  state.session = waiting.promise;
  const token = session(true);
  await click("Add server", form);
  state.poll = Response.json({ pending: [], unavailable: [mac.id] });
  await tick();
  assert.ok(form.open);
  state.poll = null;
  await tick();
  waiting.resolve(Response.json({ token: "late" }));
  await token;
  await idle();
  assert.deepEqual(state.writes, []);
  assert.equal(state.reads, 3);
  await click("Add server", form);
  assert.equal(state.writes.length, 1);
});

test("a delayed session reply cannot unlock a paused review before the next check", async (t) => {
  const { state, tick } = await page(t, { pending: [offer] });
  await click("Review & add");
  const add = button("Add server", dialog());
  const waiting = Promise.withResolvers();
  state.session = waiting.promise;
  const token = session(true);
  await click("Add server", dialog());
  state.poll = Response.json({ pending: [], unavailable: [mac.id] });
  await tick();
  waiting.resolve(Response.json({ token: "late" }));
  await token;
  await idle();
  assert.ok(dialog()?.open && add.disabled);
  assert.equal(state.reads, 2);
  assert.deepEqual(state.writes, []);
  state.poll = null;
  await tick();
  assert.equal(add.disabled, false);
  assert.doesNotMatch(dialog().textContent, /expired/);
  assert.deepEqual(state.writes, []);
});

test("only a timeout for the reviewed peer can defer removal of a missing offer", async (t) => {
  const { state, tick } = await page(t, { pending: [offer] });
  await click("Review & add");
  const add = button("Add server", dialog());
  state.poll = Response.json({ pending: [], unavailable: [mac.id] });
  await tick();
  assert.ok(dialog()?.open && add.disabled);
  state.poll = Response.json({ pending: [], unavailable: [z13.id] });
  await tick();
  assert.equal(dialog(), null);
  add.click();
  await idle();
  assert.deepEqual(state.writes, []);
});

test("failed and changed inbox checks do not enable a resumed draft", async (t) => {
  const { state, tab, tick } = await page(t, { pending: [offer] });
  await click("Review & add");
  const form = dialog();
  const add = button("Add server", form);
  document.hidden = true;
  tab.hide();
  state.poll = refusal(503);
  document.hidden = false;
  await tab.show();
  await idle();
  assert.ok(form.open && add.disabled);
  state.poll = null;
  state.pending = [{ ...offer, stamp: "c".repeat(64) }];
  await tick();
  assert.ok(add.disabled);
  add.click();
  await idle();
  assert.deepEqual(state.writes, []);
  await click("Cancel", form);
  await click("Review & add");
  document.hidden = true;
  tab.hide();
  location.hostname = "127.0.0.1";
  document.hidden = false;
  await tab.show();
  assert.equal(dialog(), null);
  assert.deepEqual(state.writes, []);
});

test("resuming a review cannot revive an approval waiting for a session or follow a changed sender", async (t) => {
  const { state, tab } = await page(t, { pending: [offer] });
  await click("Review & add");
  const waiting = Promise.withResolvers();
  state.session = waiting.promise;
  const token = session(true);
  await click("Add server", dialog());
  async function resume() {
    document.hidden = true;
    tab.hide();
    document.hidden = false;
    await tab.show();
    await idle();
  }
  await resume();
  waiting.resolve(Response.json({ token: "late" }));
  await token;
  await idle();
  assert.deepEqual(state.writes, []);
  assert.ok(dialog()?.open);
  const add = button("Add server", dialog());
  state.pending = [{ ...offer, device: z13.id, name: z13.name }];
  await resume();
  assert.equal(dialog(), null);
  add.click();
  await idle();
  assert.deepEqual(state.writes, []);
});

test("a closed review cannot submit during a delayed session lookup", async (t) => {
  const { state } = await page(t, { pending: [offer] });
  await click("Review & add");
  const waiting = Promise.withResolvers();
  state.session = waiting.promise;
  const token = session(true);
  await click("Add server", dialog());
  dialog().close();
  waiting.resolve(Response.json({ token: "late" }));
  await token;
  await idle();
  assert.deepEqual(state.writes, []);
});

test("no peers or an invalid offer never enables a send or local import", async (t) => {
  const { state } = await page(t, { peers: [], pending: [{ ...offer, id: "bad" }] });
  assert.equal(button("Review & add"), undefined);
  await click("Share");
  assert.match(dialog().textContent, /WireGuard/);
  assert.ok(button("Send copy").disabled);
  assert.deepEqual(state.writes, []);
});

test("a nonlocal dashboard never reads the inbox or exposes sharing actions", async (t) => {
  const { state, tick } = await page(t, { host: "192.168.0.12", pending: [offer] });
  await tick(30000);
  assert.equal(state.reads, 0);
  assert.deepEqual(state.writes, []);
  assert.equal(button("Review & add"), undefined);
  assert.equal(button("Share"), undefined);
  assert.equal(button("Share tools"), undefined);
});

test("a disabled server can be copied without a grant or on/off setting, but Neura itself cannot", async (t) => {
  const { panel, state } = await page(t, { peers: [z13], servers: [
    { name: "notes", disabled: true }, { name: "neura", is_self: true },
  ] });
  const [off, self] = panel.querySelectorAll(".server");
  assert.ok(button("Share tools", off).hidden);
  assert.ok(button("Share", self).hidden);
  button("Share", self).click();
  assert.equal(dialog(), null);
  await click("Share", off);
  assert.match(dialog().textContent, /permissions.*on\/off/);
  await click("Send copy");
  assert.deepEqual(state.writes, [preview(z13), send(z13)]);
});

test("a required key is entered only on the receiver and a bad token never retries the approval", async (t) => {
  const { state } = await page(t, { pending: [{ ...offer, entry: { ...entry, env_keys: ["API_KEY"] } }], reply: refusal(403, "bad_ui_token") });
  await click("Review & add");
  await click("Add server", dialog());
  assert.deepEqual(state.writes, []);
  const key = dialog().querySelector('input[type="password"]');
  key.value = "receiver only";
  await click("Add server", dialog());
  assert.equal(state.writes.length, 1);
  assert.equal(state.writes[0][0], `${path}/accept`);
  assert.deepEqual(state.writes[0][2].config.env, { API_KEY: key.value });
  assert.match(dialog().textContent, /restarted.*No retry/);
  assert.doesNotMatch(dialog().textContent, /receiver only|private detail/);
});

test("dashboard visibility keeps the MCP review draft, leaving MCP closes it even while hidden", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  const address = { hostname: "localhost" };
  Object.defineProperty(globalThis, "location", { configurable: true, get: () => address, set: (value) => Object.assign(address, value) });
  const inbox = { pending: [{ ...offer, entry: { ...entry, env_keys: ["API_KEY"] } }] };
  const responses = {
    session: { token: "stub" }, status: { server: {}, health: {} }, usage: { updated_at: new Date().toISOString() },
    "paired-mcp": { peers: [], sources: [], activity: [], model: null }, mcp: { servers: [] },
    "mcp-transfer": inbox,
  };
  const calls = await loadDashboard(t, responses, "#mcp");
  async function visibility(hidden) {
    document.hidden = hidden;
    document.dispatchEvent(new Event("visibilitychange"));
    await idle();
  }
  await click("Review & add");
  dialog().querySelector("input").value = "renamed";
  dialog().querySelector('input[type="password"]').value = "local only";
  const row = button("Review & add");
  const add = button("Add server", dialog());
  await visibility(true);
  responses["mcp-transfer"] = { pending: [], unavailable: [mac.id] };
  await visibility(false);
  assert.ok(dialog()?.open && add.disabled);
  add.click();
  assert.equal(calls.filter(([, url]) => url === path).length, 2);
  responses["mcp-transfer"] = inbox;
  t.mock.timers.tick(8000);
  await idle();
  assert.ok(dialog()?.open && !add.disabled);
  assert.equal(row, button("Review & add"));
  assert.equal(dialog().querySelector("input").value, "renamed");
  assert.equal(dialog().querySelector('input[type="password"]').value, "local only");
  assert.equal(calls.filter(([, url]) => url === path).length, 3);
  await visibility(true);
  location.hash = "#logs";
  window.dispatchEvent(new Event("hashchange"));
  await visibility(false);
  assert.equal(dialog(), null);
  assert.deepEqual(calls.filter(([method]) => method === "POST"), []);
});
