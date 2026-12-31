import { test } from "node:test";
import assert from "node:assert/strict";
import { Event, html } from "./dom_stub.mjs";
import { load, loadDashboard } from "./assets.mjs";

const { createMcp } = await load("mcp.js");
const { createPairedMcp } = await load("paired_mcp.js");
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
    if (url === "/ui/api/mcp") return data.refresh ?? Response.json({ servers: data.servers });
    if (url === "/ui/api/mcp-transfer" && init.method === "GET") return Response.json({ pending: [] });
    if (url === path && init.method === "GET") {
      data.reads++;
      return data.pending ?? Response.json(data.status);
    }
    const body = JSON.parse(init.body);
    data.writes.push([url, init.method, body, init.headers["X-QP-Token"]]);
    if (url === "/ui/api/mcp/notes/tools") return Response.json({ ok: true, revision: "b".repeat(64),
      tools: [{ name: "find", allowed: true, auto: data.servers[0].auto_approve.includes("find") }] });
    if (url === "/ui/api/mcp/notes") {
      const server = data.servers[0];
      for (const [name, allow] of Object.entries(body.auto_approve ?? {})) {
        server.auto_approve = server.auto_approve.filter((tool) => tool !== name);
        if (allow) server.auto_approve.push(name);
      }
      if (body.disabled !== undefined) server.disabled = body.disabled;
      return Response.json({ allowed_tools: null, ...server, revision: "a".repeat(64) });
    }
    data.signal = init.signal;
    if (data.reply) return data.reply;
    if (url === `${path}/preview`) return Response.json({ ...preview,
      tools: preview.tools.filter((item) => data.servers[0].auto_approve.includes(item.tool)) });
    if (url === `${path}/run`) return Response.json({ answer: "<script>**plain**</script>", calls: ["notes:read"] });
    if (url !== `${path}/share`) return refusal(404);
    const row = data.status.peers.find((peer) => peer.id === body.device);
    if (row.revision !== body.expected) return refusal(409);
    row.tools = body.tools.map(({ server, tool, stamp }) => stamp ? { server, tool }
      : row.tools.find((item) => item.server === server && item.tool === tool));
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
  const [server, target, source] = card.querySelectorAll("select");
  return { data, tab, card, owner, client, target, server, source, async tick(ms = 10000) { t.mock.timers.tick(ms); await idle(); } };
}

const post = (action, body) => [`${path}/${action}`, "POST", { ...body, confirm: true }, "dashboard"];
async function selectTool({ owner, target, server }) {
  assert.equal(target.value, z13.id);
  choose(server, "notes");
  await click("Choose tools");
  check(owner.querySelectorAll("input")[1]);
}

test("peer updates include unchanged polls, clear on failure and hide, and ignore late replies", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  globalThis.location = { hostname: "127.0.0.1" };
  const status = { peers: [z13], sources: [], activity: [], model: null };
  const pending = Promise.withResolvers();
  const replies = [status, status, { ...status, sources: null }, status, pending.promise];
  const seen = [];
  const read = t.mock.method(globalThis, "fetch", async () => Response.json(await replies.shift()));
  const tab = createPairedMcp({ onPeers: (rows) => seen.push(rows) });
  t.after(() => { tab.hide(); delete globalThis.location; });
  tab.show();
  await idle();
  for (const ms of [10000, 10000, 60000, 10000]) {
    t.mock.timers.tick(ms);
    await idle();
  }
  assert.equal(read.mock.callCount(), 5);
  assert.deepEqual(seen, [[z13], [z13], [], [z13]]);
  tab.hide();
  pending.resolve(status);
  await idle();
  assert.deepEqual(seen, [[z13], [z13], [], [z13], []]);
});

test("a pairing links to MCP; an empty roster leaves downstream MCP available", async (t) => {
  const { card, data, tick } = await page(t, { peers: [], sources: [] });
  const pairing = createPairing({}).node;
  assert.equal(pairing.querySelector("a").href, "#mcp");
  assert.match(pairing.textContent, /Share MCP tools.*separate.*local models and Qwen/);
  assert.match(card.textContent, /Sharing is off/);
  assert.equal(card.querySelector(".paired-mcp-panes").hidden, true);
  assert.equal(card.querySelector("a").href, "#local");
  await click("Share tools", document.querySelector(".server"));
  assert.equal(document.activeElement, card.querySelector("a"));
  assert.equal(dialog(), null);
  await tick();
  assert.deepEqual(data.writes, []);
  assert.ok(button("Add server"));
});

test("remote dashboards never read or change paired tools", async (t) => {
  const { card, data, tick } = await page(t, {}, { hostname: "192.168.1.11" });
  await tick(60000);
  createPairedMcp().share("notes");
  assert.equal(data.reads, 0);
  assert.deepEqual(data.writes, []);
  assert.match(card.textContent, /directly on each computer/);
  assert.ok(button("Show tools"));
});

test("Share tools on a server focuses its editor; share all previews once and asks for the exact grant", async (t) => {
  const kept = { server: "lab", tool: "find" };
  const { data, owner, server, target } = await page(t, { peers: [{ ...z13, tools: [kept], revision: mac.revision }] });
  const scroll = t.mock.method(owner, "scrollIntoView");
  await click("Share tools", document.querySelector(".server"));
  assert.equal(server.value, "notes");
  assert.equal(target.value, z13.id);
  assert.equal(scroll.mock.callCount(), 1);
  assert.equal(document.activeElement, server);
  assert.match(owner.textContent, /Preview starts notes/);
  assert.deepEqual(data.writes, []);
  assert.equal(dialog(), null);
  const inspect = post("preview", { server: "notes" });
  await click("Share all eligible");
  assert.deepEqual(data.writes, [inspect]);
  assert.match(dialog().textContent, /Flow Z13 \(11111111\).*notes: find, read.*without asking.*Still shared: lab: find/);
  assert.doesNotMatch(html(dialog()), /bbbbbbbb|cccccccc/);
  await answer("Cancel");
  assert.deepEqual(data.writes, [inspect]);
  await click("Share all eligible");
  await answer("Save sharing");
  const grants = preview.tools.map(({ tool, stamp }) => ({ server: "notes", tool, stamp }));
  assert.deepEqual(data.writes, [inspect, inspect, post("share", { device: z13.id, expected: mac.revision, tools: [kept, ...grants] })]);
  assert.match(owner.textContent, /Sharing saved/);
  assert.match(owner.textContent, /3 tools shared/);
});

test("Share tools while the devices are loading keeps the requested server, but never acts on a hidden tab", async (t) => {
  const waiting = Promise.withResolvers();
  const { data, server, target, tab } = await page(t, {}, { pending: waiting.promise });
  const [notes, lab] = document.querySelectorAll(".server");
  await click("Share tools", notes);
  waiting.resolve(Response.json(data.status));
  await idle();
  assert.equal(server.value, "notes");
  assert.equal(target.value, z13.id);
  assert.equal(document.activeElement, server);
  tab.hide();
  button("Share tools", lab).click();
  assert.equal(server.value, "notes");
  assert.deepEqual(data.writes, []);
});

test("Set permissions opens the right server without auto-approving or sharing", async (t) => {
  const { data, server } = await page(t, {}, { servers: [{ name: "notes", auto_approve: [] }, servers[1]] });
  const [notes, lab] = document.querySelectorAll(".server");
  choose(server, "lab");
  await click("Share tools", notes);
  assert.equal(server.value, "notes");
  assert.ok(button("Share all eligible").disabled);
  assert.ok(button("Choose tools").disabled);
  assert.deepEqual(data.writes, []);
  await click("Set permissions");
  assert.ok(button("Hide tools", notes));
  assert.ok(button("Show tools", lab));
  assert.deepEqual(data.writes, [["/ui/api/mcp/notes/tools", "POST", { bulk: true }, "dashboard"]]);
  assert.equal(dialog(), null);
  const approve = notes.querySelectorAll("input").find((input) => input.getAttribute("aria-label")?.includes("Always allow find"));
  assert.equal(approve.checked, false);
  check(approve);
  await idle();
  await click("Share tools", notes);
  assert.equal(data.writes.length, 2);
  assert.deepEqual(data.writes[1][2].auto_approve, { find: true });
  assert.equal(button("Set permissions").hidden, true);
  await click("Share all eligible");
  assert.match(dialog().textContent, /Flow Z13.*notes: find on this computer/);
  await answer("Save sharing");
  assert.deepEqual(data.writes.slice(2), [post("preview", { server: "notes" }), post("share", { device: z13.id, expected: null,
    tools: [{ server: "notes", tool: "find", stamp: preview.tools[0].stamp }] })]);
});

test("a single server is selected; the edit checklist starts from that device and server only", async (t) => {
  const kept = { server: "lab", tool: "read" };
  const old = [mac.tools[0], kept, { server: "notes", tool: "removed" }];
  const { data, owner, server } = await page(t, { peers: [{ ...z13, tools: old, revision: mac.revision }] }, { servers: [servers[0]] });
  assert.equal(server.value, "notes");
  assert.deepEqual(data.writes, []);
  await click("Choose tools");
  assert.equal(dialog(), null);
  const [all, find, read] = owner.querySelectorAll("input");
  assert.ok(all.indeterminate && !all.checked && find.checked && !read.checked);
  assert.match(owner.textContent, /1 of 2 selected/);
  check(all);
  assert.ok(!all.indeterminate && all.checked && find.checked && read.checked);
  check(all, false);
  assert.ok(!all.indeterminate && !all.checked && !find.checked && !read.checked);
  assert.ok(button("Save sharing").disabled);
  check(read);
  assert.ok(all.indeterminate);
  await click("Save sharing");
  assert.match(dialog().textContent, /notes: read.*Still shared: lab: read/);
  await answer("Save sharing");
  assert.deepEqual(data.writes, [post("preview", { server: "notes" }), post("share", { device: z13.id, expected: mac.revision,
    tools: [kept, { server: "notes", tool: "read", stamp: preview.tools[1].stamp }] })]);
});

test("paused tools need a fresh review and consent, without sharing new approvals or resuming other servers", async (t) => {
  const paused = { ...mac.tools[0], inactive: true };
  const absent = { server: "gone", tool: "cached" };
  const peer = { ...z13, revision: mac.revision, tools: [paused, mac.tools[2], { ...absent, inactive: true }] };
  const { data, owner, server, target, tick } = await page(t, { peers: [peer, { ...peer, id: mac.id, name: "Desk", tools: [paused] }] });
  assert.match(owner.textContent, /Shared with 1 device/);
  assert.match(target.options[1].textContent, /1 tool shared.*2 tools paused/);
  assert.match(target.options[2].textContent, /1 tool paused/);
  assert.doesNotMatch(target.options[2].textContent, /shared/);
  choose(target, z13.id);
  await tick();
  assert.deepEqual(data.writes, []);
  assert.match(owner.querySelector(".paired-mcp-options").textContent, /1 tool shared.*2 tools paused.*notes.*find.*Paused.*Review tools/);
  await click("Review tools");
  assert.equal(server.value, "notes");
  assert.deepEqual(data.writes, [post("preview", { server: "notes" })]);
  const [all, find, read] = owner.querySelectorAll("input");
  assert.ok(find.checked && !read.checked && all.indeterminate);
  await click("Save sharing");
  assert.match(dialog().textContent, /notes: find on this computer.*Still shared: lab: test\. Still paused: gone: cached\./);
  await answer("Cancel");
  assert.equal(data.writes.length, 1);
  await click("Save sharing");
  await answer("Save sharing");
  assert.deepEqual(data.writes[1], post("share", { device: z13.id, expected: mac.revision,
    tools: [mac.tools[2], absent, { ...mac.tools[0], stamp: preview.tools[0].stamp }] }));
  assert.match(target.options[1].textContent, /2 tools shared.*1 tool paused/);
});

test("mixed grants on one server name the paused tools and keep a single revoke action", async (t) => {
  const peer = { ...z13, revision: mac.revision, tools: [mac.tools[0], { ...mac.tools[1], inactive: true }] };
  const { owner, data, card, tick } = await page(t, { peers: [peer] });
  const grants = owner.querySelector(".paired-mcp-options");
  assert.match(grants.textContent, /1 tool shared.*1 tool paused.*notes.*Shared: find.*Paused: read/);
  assert.equal(grants.querySelectorAll(".paired-mcp-row").length, 1);
  assert.equal(button("Revoke all"), undefined);
  data.status.peers[0].tools[1].inactive = "private details";
  await tick();
  assert.match(card.textContent, /Could not check sharing/);
  assert.equal(owner.hidden, true);
  assert.doesNotMatch(card.textContent, /private details/);
});

test("offline revoke retains paused names only, even with no downstream servers", async (t) => {
  const peer = { ...z13, revision: mac.revision, tools: [mac.tools[0], mac.tools[2]].map((item) => ({ ...item, inactive: true })) };
  const { data, owner } = await page(t, { peers: [peer], sources: [] }, { servers: [] });
  assert.match(owner.textContent, /Not sharing.*2 tools paused/);
  assert.doesNotMatch(owner.textContent, /Shared with|tools? shared/);
  assert.equal(button("Review tools"), undefined);
  await click("Revoke", owner);
  assert.match(dialog().textContent, /notes.*Still paused: lab: test/);
  assert.doesNotMatch(dialog().textContent, /Still shared/);
  await answer("Revoke access");
  await click("Revoke", owner);
  await answer("Revoke access");
  assert.deepEqual(data.writes, [post("share", { device: z13.id, expected: mac.revision, tools: [mac.tools[2]] }),
    post("share", { device: z13.id, expected: "1".repeat(32), tools: [] })]);
});

test("a status change alone retires consent and detached review buttons", async (t) => {
  const peer = { ...z13, revision: mac.revision, tools: [{ ...mac.tools[0], inactive: true }] };
  const { data, owner, tick } = await page(t, { peers: [peer] });
  const review = button("Review tools", owner);
  await click("Review tools", owner);
  await click("Save sharing");
  delete data.status.peers[0].tools[0].inactive;
  await tick();
  await answer("Save sharing");
  review.click();
  await idle();
  assert.deepEqual(data.writes, [post("preview", { server: "notes" })]);
  assert.match(owner.textContent, /Access changed/);
});

test("an empty preview offers permissions, never an empty replacement", async (t) => {
  const { data, owner, server } = await page(t, { peers: [{ ...z13, tools: mac.tools, revision: mac.revision }] });
  choose(server, "notes");
  data.reply = Response.json({ server: "notes", tools: [] });
  await click("Share all eligible");
  assert.equal(dialog(), null);
  assert.match(owner.textContent, /No eligible tools/);
  assert.ok(!button("Set permissions").hidden);
  assert.deepEqual(data.writes, [post("preview", { server: "notes" })]);
});

test("opt-in preview, save one receipt, keep other servers, revoke offline without starting anything", async (t) => {
  const other = { server: "gone", tool: "cached", extra: "private" };
  const { data, owner, target, server, tick } = await page(t, { peers: [{ ...z13, direction: "inbound", tools: [other], revision: mac.revision }], sources: [] });
  assert.equal(target.value, z13.id);
  assert.deepEqual(server.options.map((option) => option.value), ["", "notes", "lab"]);
  assert.ok(button("Choose tools").disabled);
  choose(server, "notes");
  assert.match(owner.textContent, /Preview starts notes.*Nothing is shared until you confirm/);
  assert.deepEqual(data.writes, []);
  await click("Choose tools");
  assert.deepEqual(data.writes, [post("preview", { server: "notes" })]);
  assert.ok(button("Save sharing").disabled);
  assert.equal(owner.querySelector("img"), null);
  assert.match(owner.textContent, /Find <img>/);
  const box = owner.querySelectorAll("input")[1];
  check(box);
  box.focus();
  await tick();
  assert.equal(owner.querySelectorAll("input")[1], box);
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
  assert.ok(button("Choose tools").disabled);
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
  const always = server.querySelectorAll("input").find((input) => input.getAttribute("aria-label")?.includes("Always allow find"));
  check(always, false);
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

test("late share-all preview cannot follow a changed recipient or server into a grant", async (t) => {
  const other = { ...z13, name: "Desk", id: mac.id };
  const { data, owner, target, server, tick } = await page(t, { peers: [z13, other] });
  await click("Share tools", document.querySelector(".server"));
  assert.equal(document.activeElement, target);
  assert.equal(target.value, "");
  assert.ok(button("Share all eligible").disabled);
  choose(target, other.id);
  const waiting = Promise.withResolvers();
  data.reply = waiting.promise;
  await click("Share all eligible");
  data.status.peers = [z13];
  await tick();
  waiting.resolve(Response.json(preview));
  await idle();
  assert.equal(dialog(), null);
  assert.match(owner.textContent, /Preview expired/);
  assert.equal(target.value, "");
  data.reply = null;
  await click("Share tools", document.querySelector(".server"));
  assert.equal(target.value, z13.id);
  assert.equal(server.value, "notes");
  const refresh = Promise.withResolvers();
  data.refresh = refresh.promise;
  await click("Refresh");
  await click("Share all eligible");
  data.servers[0].auto_approve = ["read"];
  refresh.resolve(Response.json({ servers: data.servers }));
  await idle();
  await answer("Save sharing");
  assert.match(owner.textContent, /Access changed/);
  assert.deepEqual(data.writes, [post("preview", { server: "notes" }), post("preview", { server: "notes" })]);
});

test("leaving MCP while the session token is pending retires confirmed sharing", async (t) => {
  const { data, tab, server } = await page(t);
  choose(server, "notes");
  await click("Share all eligible");
  const waiting = Promise.withResolvers();
  data.session = waiting.promise;
  const pending = session(true);
  await answer("Save sharing");
  tab.hide();
  tab.show();
  await idle();
  waiting.resolve(Response.json({ token: "dashboard" }));
  await pending;
  await idle();
  assert.deepEqual(data.writes, [post("preview", { server: "notes" })]);
});

test("typed preview failures explain why the server cannot share without exposing server errors", async (t) => {
  const { data, owner, server } = await page(t);
  choose(server, "notes");
  for (const [code, advice] of [
    ["mcp_preview_connect", /Could not connect/], ["mcp_preview_empty", /No eligible tools\. Set both Allow and Always allow/],
    ["mcp_preview_unsafe", /cannot be shared safely/], ["mcp_preview_limit", /too large/],
    ["mcp_preview_invalid", /Cannot verify the server configuration/], ["paired_mcp", /Cannot preview these tools/],
  ]) {
    data.reply = refusal(409, code);
    await click("Share all eligible");
    assert.equal(dialog(), null);
    assert.match(owner.textContent, advice);
    assert.doesNotMatch(owner.textContent, /private details|device, tools or model changed/);
    assert.ok(!button("Set permissions").hidden);
  }
  assert.deepEqual(data.writes, Array(6).fill(post("preview", { server: "notes" })));
});

test("incompatible tools are disclosed on both sharing paths, never included in the grant", async (t) => {
  const { data, owner, server } = await page(t);
  choose(server, "notes");
  data.reply = Response.json({ ...preview, skipped: 2 });
  await click("Share all eligible");
  assert.match(dialog().textContent, /notes: find, read.*2 incompatible tools excluded/);
  await answer("Cancel");
  assert.match(owner.textContent, /2 incompatible tools excluded/);
  data.reply = Response.json({ ...preview, skipped: 1 });
  await click("Choose tools");
  assert.match(owner.textContent, /1 incompatible tool excluded/);
  check(owner.querySelectorAll("input")[1]);
  await click("Save sharing");
  assert.match(dialog().textContent, /notes: find .*1 incompatible tool excluded/);
  data.reply = null;
  await answer("Save sharing");
  assert.deepEqual(data.writes[2], post("share", { device: z13.id, expected: null,
    tools: [{ server: "notes", tool: "find", stamp: preview.tools[0].stamp }] }));
  assert.match(owner.textContent, /Sharing saved.*1 incompatible tool excluded/);
  for (const skipped of [-1, 1.5, "private details", null]) {
    data.reply = Response.json({ ...preview, skipped });
    await click("Share all eligible");
    assert.equal(dialog(), null);
    assert.doesNotMatch(owner.textContent, /private details/);
  }
});

test("stale, denied and malformed payloads fail closed without retries or echoing errors", async (t) => {
  const p = await page(t);
  const { data, owner, target, server, card } = p;
  choose(target, z13.id);
  choose(server, "notes");
  for (const reply of [Response.json({ ...preview, server: "lab" }), Response.json({ server: "notes", tools: [mac.tools[0]] }), refusal(403, "bad_ui_token")]) {
    data.reply = reply;
    await click("Share all eligible");
    assert.equal(dialog(), null);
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

test("a paired inbound provider with no live offer is waiting for sharing, not offline", async (t) => {
  const peer = { ...z13, id: mac.id, name: mac.name, direction: "inbound" };
  const { data, client, source, tick } = await page(t, { peers: [z13, peer], sources: [{ ...mac, online: false, revision: null, tools: [] }] });
  assert.equal(source.value, mac.id);
  assert.match(client.textContent, /Mac mini.*Waiting for sharing.*On Mac mini.*MCP.*Share tools.*select this computer.*Share all eligible/);
  assert.doesNotMatch(client.textContent, /Offline|Unavailable|unreachable/i);
  assert.equal(client.querySelector("input"), null);
  assert.ok(button("Run with tools").hidden);
  data.status.sources = [mac];
  await tick();
  assert.match(client.textContent, /Online.*notes.*lab/);
  assert.doesNotMatch(client.textContent, /Waiting for sharing/);
  assert.deepEqual(data.writes, []);
});

test("one provider and one shared server need only a task, run and explicit consent", async (t) => {
  const { data, source, client } = await page(t, { sources: [{ ...mac, tools: mac.tools.slice(0, 2) }] });
  assert.equal(source.value, mac.id);
  assert.ok(client.querySelector("input").checked);
  assert.ok(!client.querySelector("details").open);
  task("Find my note");
  await click("Run with tools");
  assert.deepEqual(data.writes, []);
  assert.match(dialog().textContent, /Mac mini.*notes: find, read/);
  await answer("Run with tools");
  assert.deepEqual(data.writes, [post("run", { device: mac.id, revision: mac.revision, servers: ["notes"], model, task: "Find my note" })]);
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
  assert.match(client.textContent, /Unavailable.*unreachable.*older version/);
  assert.equal(client.querySelector("input"), null);
  assert.equal(client.querySelector(".copy-btn"), null);
  choose(source, mac.id);
  assert.match(client.textContent, /Online.*notes.*find, read.*lab.*test.*local\/test/);
  const advanced = client.querySelector("details");
  assert.ok(!advanced.open && !advanced.hidden);
  advanced.open = true;
  advanced.querySelector(".copy-btn").click();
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
  assert.match(card.querySelectorAll("details").at(-1).textContent, /Sent to.*Mac mini.*notes: read.*25 ms.*OK.*Served for.*Error/);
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
    "paired-mcp": { peers: [], sources: [mac], model, activity: [] }, "mcp-transfer": { pending: [] }, mcp: { servers },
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
