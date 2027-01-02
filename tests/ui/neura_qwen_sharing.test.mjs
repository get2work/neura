import { test } from "node:test";
import assert from "node:assert/strict";
import { Event, html } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { createAccounts } = await load("accounts.js");
const { session } = await load("api.js");
const path = "/ui/api/paired-qwen";
const home = { id: "default", label: "Home", stamp: "a".repeat(64) };
const work = { id: "browser-123456abcdef", label: "Work", stamp: "b".repeat(64) };
const hub = { name: "Mac", id: `d-${"1".repeat(32)}`, account: null, grant: null };
const host = { name: "Flow Z13", id: `d-${"2".repeat(32)}`, online: true, binding: "e".repeat(64), grant: "c".repeat(32), model: "qwen3-max" };
const idle = () => new Promise((resolve) => setImmediate(resolve));
const dialog = () => document.querySelector("dialog");
const button = (name, root = document) => root.querySelectorAll("button").find((item) => item.textContent === name);
async function click(name, root = document) {
  const control = button(name, root);
  assert.ok(control && !control.disabled, name);
  control.focus();
  control.click();
  await idle();
}
const answer = (name) => click(name, dialog());
function choose(id, root = document) {
  const select = root.querySelector(".paired-qwen select") ?? root.querySelector("select");
  select.value = id;
  select.dispatchEvent(new Event("change"));
}
const refusal = (status, code) => Response.json({ error: { code, message: "private@example.test" } }, { status });

async function page(t, status = {}, options = {}) {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  globalThis.location = { hostname: options.hostname ?? "127.0.0.1", hash: "#accounts" };
  globalThis.window = document.createElement("div");
  document.hidden = false;
  document.activeElement = document.body;
  const data = { status: structuredClone({ accounts: [home, work], inbound: [hub], outbound: [], ...status }),
    reads: 0, writes: [], localReads: 0, ...options };
  t.mock.method(globalThis, "fetch", async (url, init) => {
    if (url === "/ui/api/session") return data.session ?? Response.json({ token: "dashboard" });
    if (url === "/ui/api/accounts") {
      data.localReads++;
      return Response.json({ browser: [{ id: "default", default: true, label: "My browser", signed_in: true }], code: [], groups: [] });
    }
    if (init.method === "GET" && url === path) {
      data.reads++;
      return data.reply ?? Response.json(data.status);
    }
    const body = JSON.parse(init.body);
    data.writes.push([url, init.method, body, init.headers["X-QP-Token"]]);
    if (data.result) return data.result;
    const row = data.status.inbound.find((item) => item.id === body.device);
    if (body.expected !== (row.revision ?? row.grant)) return refusal(409);
    row.account = body.account;
    row.revision = String(data.writes.length).repeat(32);
    row.grant = body.account ? row.revision : null;
    return Response.json({ ok: true });
  });
  const panel = document.createElement("section");
  document.body.append(panel);
  const tab = createAccounts(panel);
  const card = panel.querySelector(".paired-qwen");
  t.after(() => {
    tab.hide();
    dialog()?.close();
    document.hidden = true;
    document.dispatchEvent(new Event("visibilitychange"));
    document.body.replaceChildren();
    delete globalThis.window;
    delete globalThis.location;
  });
  assert.equal(data.reads, 0);
  tab.show();
  await idle();
  return { data, card, panel, tab, async tick(ms) { t.mock.timers.tick(ms); await idle(); } };
}

function request(account, expected, device = hub.id) {
  return [`${path}/share`, "POST", { device, account: account?.id ?? null, stamp: account?.stamp ?? null, expected, confirm: true }, "dashboard"];
}

test("only the chosen hub can use one confirmed web account, after consent; switch and revoke pin the old grant", async (t) => {
  const other = { ...hub, id: `d-${"3".repeat(32)}` };
  const { card, data } = await page(t, { inbound: [other, hub] });
  const target = () => card.querySelectorAll(".paired-peer")[1];
  assert.match(card.textContent, /Text chat through another computer.*separate chat page.*does not swap accounts, use tools or Qwen Code.*Off by default.*separate from Manage/);
  assert.deepEqual(target().querySelector("select").options.map((option) => option.value), ["", home.id, work.id]);
  assert.ok(button("Share Qwen", target()).disabled);
  choose(work.id, target());
  await click("Share Qwen", target());
  assert.match(dialog().textContent, /Mac \(11111111\).*Work \(browser-123456abcdef\).*Text chat only.*conversation to Qwen.*No login or email.*quota.*memory and personalization.*hub you trust/);
  assert.ok(!html(document.body).includes(work.stamp));
  await answer("Cancel");
  assert.deepEqual(data.writes, []);
  await click("Share Qwen", target());
  await answer("Share Qwen");
  assert.deepEqual(data.writes, [request(work, null)]);
  assert.match(target().textContent, /Permission savedWork.*Revoke ends only this text chat\. Other permissions stay/);
  assert.match(card.querySelector(".paired-peer").textContent, /Off/);
  assert.ok(!html(card).includes(data.status.inbound[1].grant));
  choose(home.id, target());
  await click("Switch account", target());
  assert.match(dialog().textContent, /Home.*replaces access to Work/);
  await answer("Switch account");
  assert.match(target().textContent, /Permission savedHome/);
  await click("Revoke", target());
  assert.match(dialog().textContent, /Mac.*Home.*this text chat.*stay paired and other permissions do not change/);
  await answer("Cancel");
  assert.equal(data.writes.length, 2);
  await click("Revoke", target());
  await answer("Revoke access");
  assert.deepEqual(data.writes, [request(work, null), request(home, "1".repeat(32)), request(null, "2".repeat(32))]);
  assert.equal(data.reads, 4);
  assert.equal(button("Revoke"), undefined);
  assert.doesNotMatch(card.textContent, /Revoke ends/);
  assert.match(card.textContent, /revoked for the text chat of Mac.*Other permissions stay/);
  assert.ok(button("Share Qwen", target()).disabled);
});

test("an offer pending across a share and revoke conflicts, refreshes and needs new consent", async (t) => {
  const { card, data } = await page(t, { inbound: [{ ...hub, revision: null }] });
  choose(home.id);
  await click("Share Qwen");
  const revoked = "f".repeat(32);
  data.status.inbound[0].revision = revoked;
  await answer("Share Qwen");
  assert.deepEqual(data.writes, [request(home, null)]);
  assert.match(card.textContent, /changed.*No retry/);
  assert.equal(data.reads, 2);
  assert.ok(button("Share Qwen").disabled);
  assert.equal(button("Revoke"), undefined);
  assert.ok(!html(card).includes(revoked));
  choose(work.id);
  await click("Share Qwen");
  await answer("Share Qwen");
  assert.deepEqual(data.writes, [request(home, null), request(work, revoked)]);
  assert.match(card.textContent, /Permission savedWork/);
});

test("refresh withdraws a pending offer even when only the revocation revision changed", async (t) => {
  const { card, data } = await page(t, { inbound: [{ ...hub, revision: null }] });
  choose(home.id);
  await click("Share Qwen");
  data.status.inbound[0].revision = "a".repeat(32);
  await click("Refresh sharing", card);
  await answer("Share Qwen");
  assert.deepEqual(data.writes, []);
  assert.ok(button("Share Qwen").disabled);
  data.status.inbound[0].revision = "invalid";
  await click("Refresh sharing");
  assert.match(card.textContent, /Sharing unavailable/);
  assert.equal(card.querySelector("select"), null);
});

test("the same browser slot can be shared again only by confirming its new identity", async (t) => {
  const login = { ...home, stamp: "e".repeat(64) };
  const { data } = await page(t, { inbound: [{ ...hub, account: home.id, grant: host.grant }], accounts: [login] });
  choose(home.id);
  await click("Share again");
  assert.deepEqual(data.writes, []);
  await answer("Share again");
  assert.deepEqual(data.writes, [request(login, host.grant)]);
});

test("the card is only there for somebody with a share, in either direction, and stays once it was", async (t) => {
  const { card, data } = await page(t, { inbound: [hub], outbound: [{ ...host, grant: null, model: null }] });
  assert.equal(card.hidden, true, "a pairing alone is no share: accounts of other computers are added in Accounts");
  data.status.outbound = [host];
  await click("Refresh");
  assert.equal(card.hidden, false);
  data.status.outbound = [{ ...host, online: false, grant: null, model: null }];
  await click("Refresh");
  assert.equal(card.hidden, false, "a host that is offline says nothing of its share");
});

test("no confirmed login and a vanished account still permit revocation", async (t) => {
  const { card, data } = await page(t, { inbound: [] });
  assert.equal(card.hidden, true);
  assert.doesNotMatch(card.textContent, /Sharing is off|set above/);
  data.status.inbound = [{ ...hub, grant: host.grant, account: work.id }];
  data.status.accounts = [];
  await click("Refresh");
  assert.match(card.textContent, /Sign in to a web account on this computer.*Account unavailable/);
  assert.equal(card.querySelector("select"), null);
  await click("Revoke");
  await answer("Revoke access");
  assert.deepEqual(data.writes, [request(null, host.grant)]);
  assert.equal(card.hidden, false, "what became of it is said there");
});

test("host check failure is not an empty pairing list and still permits inbound revocation", async (t) => {
  const { card, data } = await page(t, { inbound: [] });
  data.status.roster_error = true;
  await click("Refresh sharing");
  assert.match(card.textContent, /Could not check paired hosts.*Refresh sharing/);
  assert.doesNotMatch(card.textContent, /Sharing is off|Pair with/);
  data.status.inbound = [{ ...hub, grant: host.grant, revision: host.grant, account: work.id }];
  await click("Refresh sharing");
  assert.match(card.textContent, /Could not check paired hosts/);
  await click("Revoke");
  await answer("Revoke access");
  assert.deepEqual(data.writes, [request(null, host.grant)]);
  assert.match(card.textContent, /Qwen access revoked.*Could not check paired hosts/);
  data.status.inbound = [];
  await click("Refresh sharing");
  delete data.status.roster_error;
  await click("Refresh sharing");
  assert.doesNotMatch(card.textContent, /Could not check/);
});

test("the Mac opens the exact shared host, not another online device; offline and unshared hosts give next steps", async (t) => {
  const { card, data } = await page(t, { inbound: [], accounts: [], outbound: [
    { ...host, id: `d-${"3".repeat(32)}`, online: false, model: null, grant: null },
    { ...host, id: `d-${"4".repeat(32)}`, grant: null, model: null },
    { ...host, id: `d-${"5".repeat(32)}`, model: "qwen4-max" }, host,
  ] });
  assert.match(card.textContent, /Offline.*Wake.*OnlineNot shared.*Share Qwen in Accounts.*OnlineSharedqwen4-max.*OnlineSharedqwen3-max/);
  assert.equal(card.querySelector("select"), null);
  assert.ok(!html(card).includes(host.binding));
  assert.deepEqual(card.querySelectorAll(".paired-peer").map((item) => !!button("Chat", item)), [false, false, true, true]);
  const row = card.querySelectorAll(".paired-peer").at(-1);
  await click("Chat", row);
  assert.match(dialog().textContent, /Flow Z13.*qwen3-max.*d-2{32}/);
  await answer("Close");
  data.status.outbound.at(-1).binding = "f".repeat(64);
  await click("Chat", row);
  assert.equal(button("Start chat", dialog()), undefined, "a replaced device needs a new choice");
  await answer("Close");
  await click("Refresh sharing");
  button("Chat", row).click();
  assert.equal(dialog(), null, "old controls cannot open a chat");
  assert.deepEqual(data.writes, []);
});

test("an old, denied or invalid response leaves local Accounts usable, with no sharing checks on its timer", async (t) => {
  const { card, panel, data, tick } = await page(t, {}, { reply: refusal(404) });
  assert.match(card.textContent, /Update and restart/);
  assert.match(panel.querySelector(".server").textContent, /My browser/);
  await tick(15000);
  assert.equal(data.localReads, 2);
  assert.equal(data.reads, 1);
  data.reply = refusal(403);
  await click("Refresh");
  assert.match(card.textContent, /Access denied.*directly/);
  data.reply = null;
  data.status.accounts[0].stamp = "invalid";
  await click("Refresh sharing");
  assert.match(card.textContent, /Sharing unavailable/);
  assert.equal(card.querySelector("select"), null);
  assert.doesNotMatch(panel.textContent, /private@example/);
  assert.deepEqual(data.writes, []);
});

test("remote dashboards never ask for sharing status", async (t) => {
  const { data, card, tick } = await page(t, {}, { hostname: "10.0.0.7" });
  await click("Refresh");
  await tick(30000);
  assert.equal(card.hidden, true);
  assert.equal(card.querySelector("button"), null);
  assert.equal(data.reads, 0);
});

test("a refusal or restart never replays a grant or echoes private details; a conflict gets fresh state", async (t) => {
  const { data, card } = await page(t);
  for (const [reply, message] of [[refusal(403), /Access denied/], [refusal(403, "bad_ui_token"), /restarted.*Refresh the page.*No retry/], [refusal(409), /changed.*No retry/]]) {
    data.result = reply;
    choose(work.id);
    await click("Share Qwen");
    if (reply.status === 409) data.status.inbound[0] = { ...hub, account: home.id, grant: host.grant };
    const before = data.writes.length;
    await answer("Share Qwen");
    assert.equal(data.writes.length, before + 1);
    assert.match(card.textContent, message);
    assert.equal(card.querySelector("select").value, "");
    assert.doesNotMatch(card.textContent, /private@example/);
  }
  assert.match(card.textContent, /Permission savedHome/);
  assert.deepEqual(data.writes, Array(3).fill(request(work, null)));
});

test("a changed identity while reviewing or a hidden tab while waiting for the write token withdraws consent", async (t) => {
  const { data, card, tab } = await page(t);
  choose(home.id);
  await click("Share Qwen");
  data.status.accounts[0].stamp = "f".repeat(64);
  await click("Refresh sharing", card);
  await answer("Share Qwen");
  assert.match(card.textContent, /Review again/);
  assert.deepEqual(data.writes, []);
  const waiting = Promise.withResolvers();
  data.session = waiting.promise;
  const pending = session(true);
  choose(home.id);
  await click("Share Qwen");
  await answer("Share Qwen");
  tab.hide();
  tab.show();
  waiting.resolve(Response.json({ token: "dashboard" }));
  await pending;
  await idle();
  assert.deepEqual(data.writes, []);
  assert.ok(button("Share Qwen").disabled);
});

test("a slow read neither blocks local accounts nor replaces a newer grant after returning", async (t) => {
  const reply = Promise.withResolvers();
  const { data, card, tab, panel, tick } = await page(t, {}, { reply: reply.promise });
  await click("Refresh");
  assert.equal(data.reads, 1);
  assert.equal(data.localReads, 2);
  assert.match(panel.querySelector(".server").textContent, /My browser/);
  tab.hide();
  await tick(30000);
  assert.equal(data.reads, 1);
  const stale = Response.json(data.status);
  data.reply = null;
  data.status.inbound[0] = { ...hub, account: home.id, grant: host.grant };
  tab.show();
  await idle();
  assert.match(card.textContent, /Permission savedHome/);
  reply.resolve(stale);
  await idle();
  assert.match(card.textContent, /Permission savedHome/);
  await tick(30000);
  assert.equal(data.reads, 2);
});
