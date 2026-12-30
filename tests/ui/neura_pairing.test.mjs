import { test } from "node:test";
import assert from "node:assert/strict";
import { Event, elements } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { createLocalDevices } = await load("local_devices.js");
const { get, post, session } = await load("api.js");
const idle = () => new Promise((resolve) => setImmediate(resolve));
const path = "/ui/api/local/pairing";
const share = "Pair with another Neura instance";
const secret = `N1-${"q".repeat(72)}`;
const viewOnly = { allow_inference: false, allow_management: false, allow_automatic: false };
const hub = { id: "d-111", name: "Desk", ...viewOnly };
const host = { id: "d-222", name: "Lab", allow_inference: true, allow_management: true, allow_automatic: true };
const by = (selector) => document.querySelector(selector);
const button = (name, root = document) => root.querySelectorAll("button").find((item) => item.textContent === name);
const click = async (name, root) => {
  const control = button(name, root);
  assert.ok(control && !control.disabled, name);
  control.click();
  await idle();
};
const answer = (name) => click(name, by("dialog"));
const input = (selector, value) => {
  const control = by(selector);
  control.value = value;
  control.dispatchEvent(new Event(control.tagName === "SELECT" ? "change" : "input"));
};
function check(index, checked) {
  const control = document.querySelectorAll(".pair-grants input")[index];
  assert.ok(!control.disabled);
  control.checked = checked;
  control.dispatchEvent(new Event("change"));
}
function clean() {
  assert.ok(elements(document.body).every((item) => !item.value.includes(secret) && !item.textContent.includes(secret)
    && ![...item.attributes.values()].some((value) => value.includes(secret))));
}

async function setup(t, { hostname = "127.0.0.1", status = {}, selected = null, denied = 0, tab = false } = {}) {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval", "Date"], now: 1000000 });
  globalThis.location = { hostname, host: `${hostname}:8000` };
  const storage = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
  const saved = [];
  Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: { getItem: () => selected, setItem: (...args) => saved.push(args) } });
  t.mock.method(localStorage, "setItem", (...args) => saved.push(args));
  const data = { status: { name: "Station", addresses: ["192.168.1.31", "10.0.0.9"], address: "", problem: "", listening: false,
    inbound: [], outbound: [], expires_at: null, ...status }, denied, saved, reads: [], posts: [], devices: [] };
  t.mock.method(globalThis, "fetch", async (url, init) => {
    if (url === "/ui/api/session") return data.session ?? Response.json({ token: "page-token" });
    if (init.method === "GET") {
      data.reads.push(url);
      if (url === path) return data.pending ?? (data.denied ? Response.json({}, { status: data.denied }) : Response.json(data.status));
      if (url === "/ui/api/local/devices") return data.roster ?? Response.json({ devices: data.devices });
      return Response.json({}, { status: 503 });
    }
    const body = JSON.parse(init.body);
    data.posts.push([url, body, init.headers["X-QP-Token"]]);
    if (data.result) return data.result;
    const state = data.status;
    if (url === `${path}/invite`) {
      state.expires_at = Date.now() / 1000 + 65;
      state.listening = true;
      state.address = body.address || state.addresses[0];
      return Response.json({ code: secret, expires_at: state.expires_at });
    }
    if (url === `${path}/cancel`) state.expires_at = null;
    if (url === `${path}/join`) state.outbound = [host];
    if (url === `${path}/permissions`) state.inbound = [{ ...state.inbound[0], ...body.grants }];
    if (url === `${path}/revoke`) state.inbound = [];
    if (url === `${path}/forget`) state.outbound = [];
    return Response.json(state);
  });
  let node, start, stop;
  if (tab) {
    const { createLocalInference } = await load("local_inference.js");
    node = document.createElement("section");
    ({ show: start, hide: stop } = createLocalInference(node));
  } else {
    ({ node, start, stop } = createLocalDevices({ get, post, refresh() {}, dirty: () => false }));
  }
  document.body.append(node);
  t.after(() => {
    stop();
    node.remove();
    by("dialog")?.close();
    if (storage) Object.defineProperty(globalThis, "sessionStorage", storage);
    else delete globalThis.sessionStorage;
    delete globalThis.location;
    assert.deepEqual(saved, []);
    assert.ok(data.reads.concat(data.posts.map(([url]) => url)).every((url) => !url.includes(secret)));
  });
  start();
  await idle();
  return { data, node, start, stop, async tick(ms) { t.mock.timers.tick(ms); await idle(); } };
}

async function invite() {
  await click(share);
  await click("Create code");
  await answer("Create code");
}

test("Local models keeps pairing reachable with no peers, even while setup is unavailable", async (t) => {
  const { node, data, tick } = await setup(t, { tab: true });
  assert.ok(!node.querySelector(".local-devices").hidden);
  assert.ok(node.querySelector(".local-layout").hidden);
  await click("Add device");
  const code = by(".pair-editor .field textarea");
  assert.equal(document.activeElement, code);
  assert.equal(code.getAttribute("autocomplete"), "off");
  input(".pair-editor .field textarea", ` ${secret} `);
  input(".pair-editor input", "  Home hub  ");
  await tick(5000);
  assert.equal(document.activeElement, code);
  assert.deepEqual(data.posts, []);
  await click("Connect device");
  assert.deepEqual(data.posts, [[`${path}/join`, { name: "Home hub", code: secret }, "page-token"]]);
  assert.equal(code.value, "");
  clean();
  assert.match(node.textContent, /Device added/);
  assert.ok(button("Forget"));
  assert.equal(button("Edit permissions"), undefined);
  assert.doesNotMatch(by(".pair-links").textContent, /Manage|Chat inference/);
  assert.ok(data.reads.filter((url) => url.endsWith("/devices")).length > 1);
});

test("automatic sharing requires approval, defaults to view only and expires without retaining the copied code", async (t) => {
  const { data, tick } = await setup(t, { hostname: "localhost" });
  const copied = [];
  const original = Object.getOwnPropertyDescriptor(navigator, "clipboard");
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText: (value) => copied.push(value) } });
  t.after(() => { if (original) Object.defineProperty(navigator, "clipboard", original); else delete navigator.clipboard; });
  await click(share);
  assert.equal(by(".pair-mode").textContent, "View only");
  assert.match(by(".pair-grants").textContent, /Local models.*View only.*Qwen.*revoke.*Accounts/);
  assert.ok(document.querySelectorAll(".pair-grants input").every((item) => !item.checked));
  await click("Create code");
  assert.match(by("dialog").textContent, /192\.168\.1\.31.*Station.*View only/);
  assert.deepEqual(data.posts, []);
  await answer("Create code");
  assert.deepEqual(data.posts, [[`${path}/invite`, { name: "Station", address: "192.168.1.31", grants: viewOnly }, "page-token"]]);
  assert.equal(by("textarea[readonly]").value, secret);
  assert.match(by('[role="timer"]').textContent, /1:05/);
  await click("Copy code");
  assert.deepEqual(copied, [secret]);
  await tick(3000);
  assert.match(by('[role="timer"]').textContent, /1:02/);
  await tick(62000);
  clean();
  assert.match(by(".device-pairing").textContent, /expired/i);
  assert.equal(data.posts.length, 1);
});

test("explicit private address, dependent grants and warning survive polls; cancellation clears immediately", async (t) => {
  const { data, tick } = await setup(t);
  data.status.addresses.push("example.org", "8.8.8.8", "10.999.0.1");
  await tick(5000);
  await click(share);
  assert.deepEqual(by(".pair-editor select").options.map((o) => o.value), ["", "192.168.1.31", "10.0.0.9"]);
  input(".pair-editor select", "10.0.0.9");
  input(".pair-editor input", "Studio");
  const automatic = document.querySelectorAll(".pair-grants input")[1];
  assert.ok(automatic.disabled);
  check(0, true);
  check(1, true);
  check(0, false);
  assert.ok(automatic.disabled && !automatic.checked);
  check(0, true);
  check(1, true);
  check(2, true);
  assert.ok(!by(".pair-warning").hidden);
  await tick(5000);
  await click("Create code");
  assert.match(by("dialog").textContent, /10\.0\.0\.9.*Studio.*download.*install.*start or stop/);
  await answer("Cancel");
  assert.deepEqual(data.posts, []);
  await click("Create code");
  await answer("Allow management");
  assert.deepEqual(data.posts[0][1], { name: "Studio", address: "10.0.0.9", grants: { allow_inference: true, allow_automatic: true, allow_management: true } });
  const pending = Promise.withResolvers();
  data.result = pending.promise;
  await click("Cancel code");
  clean();
  assert.deepEqual(data.posts.at(-1), [`${path}/cancel`, {}, "page-token"]);
  data.status.expires_at = null;
  pending.resolve(Response.json(data.status));
  await idle();
  assert.ok(!button(share).disabled);
});

test("host grants, revoke and forget target only the selected relationship, never the active setup device", async (t) => {
  const row = { ...hub, id: `d-${"5".repeat(32)}` };
  const { data, node, tick } = await setup(t, { selected: host.id,
    status: { inbound: [row], outbound: [host], listening: true, address: "10.0.0.9" } });
  const target = by(".device-target strong");
  assert.match(target.textContent, /Switch back/);
  assert.doesNotMatch(by(".pair-links").textContent, /5{32}|Manage/);
  assert.match(by(".pair-links").textContent, /Qwen.*revoke.*Accounts/);
  assert.match(by(".pair-name").textContent, /Local models.*View only/);
  await click("Edit permissions");
  assert.match(by(".pair-grants").textContent, /Local models.*View only.*Qwen.*revoke.*Accounts/);
  check(2, true);
  await click("Save permissions");
  assert.match(by("dialog").textContent, /Desk.*download.*install/);
  await answer("Cancel");
  assert.equal(data.posts.length, 0);
  await click("Save permissions");
  await answer("Allow management");
  const grants = { ...viewOnly, allow_management: true };
  assert.deepEqual(data.posts, [[`${path}/permissions`, { id: row.id, grants, expected: viewOnly }, "page-token"]]);
  await tick(5000);
  assert.match(by(".pair-links").textContent, /Manage/);
  await click("Revoke");
  await answer("Cancel");
  assert.equal(data.posts.length, 1);
  await click("Revoke");
  await answer("Revoke access");
  assert.deepEqual(data.posts.at(-1), [`${path}/revoke`, { id: row.id }, "page-token"]);
  assert.equal(button("Revoke"), undefined);
  await click("Forget");
  assert.match(by("dialog").textContent, /Lab.*does not revoke access/);
  await answer("Forget device");
  assert.deepEqual(data.posts.at(-1), [`${path}/forget`, { id: host.id }, "page-token"]);
  assert.equal(button("Forget"), undefined);
  assert.equal(node.querySelector(".device-target").hidden, false);
  assert.equal(by(".device-target strong"), target);
  assert.ok(data.posts.every(([url]) => url.startsWith(path)));
});

test("a management change before the next poll discards the stale edit and requires fresh approval", async (t) => {
  const expected = { allow_inference: true, allow_management: true, allow_automatic: true };
  const { data, tick } = await setup(t, { status: { inbound: [{ ...hub, ...expected }] } });
  await click("Edit permissions");
  check(0, false);
  const fresh = Promise.withResolvers();
  data.pending = fresh.promise;
  data.status.inbound = [{ ...hub, ...expected, allow_management: false }];
  data.result = Response.json({ error: { message: secret } }, { status: 409 });
  await click("Save permissions");
  assert.match(by(".device-pairing .inline-error").textContent, /changed.*refresh devices.*review/i);
  clean();
  assert.equal(button("Save permissions"), undefined);
  assert.ok(button("Edit permissions").disabled);
  const grants = { ...viewOnly, allow_management: true };
  assert.deepEqual(data.posts, [[`${path}/permissions`, { id: hub.id, grants, expected }, "page-token"]]);
  data.pending = data.result = null;
  fresh.resolve(Response.json(data.status));
  await idle();
  await tick(5000);
  assert.equal(button("Save permissions"), undefined);
  await click("Edit permissions");
  assert.deepEqual(document.querySelectorAll(".pair-grants input").map((item) => item.checked), [true, true, false]);
  check(2, true);
  await click("Save permissions");
  assert.equal(data.posts.length, 1);
  await answer("Allow management");
  assert.deepEqual(data.posts[1], [`${path}/permissions`, { id: hub.id, grants: expected,
    expected: { ...expected, allow_management: false } }, "page-token"]);
});

test("a spent code disappears on poll; hiding clears a still-valid code but leaves a way to cancel", async (t) => {
  const { data, start, stop, tick } = await setup(t);
  await invite();
  data.status.expires_at = null;
  data.status.inbound = [hub];
  await tick(2000);
  clean();
  assert.ok(button("Revoke"));
  await invite();
  assert.equal(by("textarea[readonly]").value, secret);
  stop();
  clean();
  const reads = data.reads.length;
  await tick(10000);
  assert.equal(data.reads.length, reads);
  start();
  await idle();
  clean();
  assert.match(by(".device-pairing").textContent, /cannot be shown again/);
  await click("Cancel code");
  assert.deepEqual(data.posts.at(-1), [`${path}/cancel`, {}, "page-token"]);
  assert.ok(!button(share).disabled);
});

test("join clears on Escape, hide and failed token; no replay or echoed error body", async (t) => {
  const { data, start, stop } = await setup(t);
  await click("Add device");
  const selector = ".pair-editor .field textarea";
  input(selector, secret);
  const original = by(selector);
  original.dispatchEvent(new Event("keydown", { key: "Escape", bubbles: true }));
  assert.equal(original.value, "");
  assert.equal(by(selector), null);
  await click("Add device");
  input(selector, secret);
  stop();
  clean();
  start();
  await idle();
  assert.ok(button("Connect device").disabled);
  input(selector, secret);
  data.result = Response.json({ error: { code: "bad_ui_token", message: `rejected ${secret}` } }, { status: 403 });
  await click("Connect device");
  clean();
  assert.equal(data.posts.length, 1);
  assert.match(by(".device-pairing").textContent, /No retry/);
});

test("a changed grant or auto address during review withdraws consent", async (t) => {
  const { data, tick } = await setup(t);
  await click(share);
  await click("Create code");
  data.status.addresses.reverse();
  await tick(5000);
  await answer("Create code");
  assert.deepEqual(data.posts, []);
  await click("Cancel", by(".pair-editor"));
  data.status.inbound = [hub];
  await tick(5000);
  await click("Edit permissions");
  check(2, true);
  await click("Save permissions");
  data.status.inbound = [{ ...hub, allow_inference: true }];
  await tick(5000);
  await answer("Allow management");
  assert.deepEqual(data.posts, []);
  assert.match(by(".device-pairing").textContent, /changed/);
});

test("a permissions conflict while hidden cannot restore the old form on return", async (t) => {
  const { data, stop, start } = await setup(t, { status: { inbound: [hub] } });
  const reply = Promise.withResolvers();
  data.result = reply.promise;
  await click("Edit permissions");
  check(0, true);
  await click("Save permissions");
  stop();
  reply.resolve(Response.json({}, { status: 409 }));
  await idle();
  start();
  await idle();
  assert.equal(data.posts.length, 1);
  assert.ok(!button("Save permissions"));
  assert.ok(!button("Edit permissions").disabled);
});

test("a delayed session or invite result cannot survive leaving the tab", async (t) => {
  const { data, start, stop } = await setup(t);
  const waiting = Promise.withResolvers();
  data.session = waiting.promise;
  const token = session(true);
  await invite();
  stop();
  start();
  waiting.resolve(Response.json({ token: "page-token" }));
  await token;
  await idle();
  assert.equal(data.posts.length, 0);
  const reply = Promise.withResolvers();
  data.result = reply.promise;
  await click("Create code");
  await answer("Create code");
  assert.equal(data.posts.length, 1);
  stop();
  reply.resolve(Response.json({ code: secret, expires_at: 1065 }));
  await idle();
  clean();
  start();
  await idle();
  clean();
  assert.equal(data.posts.length, 1);
});

test("missing API leaves legacy devices available; refresh reconnects without overlapping reads", async (t) => {
  const { data, tick } = await setup(t, { denied: 404 });
  assert.ok(button(share).disabled);
  data.devices = [{ ...hub, binding: "a".repeat(64), online: true, snapshot: {} },
    { ...host, binding: "a".repeat(64), online: false }];
  const slow = Promise.withResolvers();
  data.pending = slow.promise;
  await click("Refresh devices");
  assert.match(by(".device-grid").textContent, /Local models.*View only/);
  assert.match(by(".device-grid").textContent, /Lab.*Offline/);
  const reads = () => data.reads.filter((url) => url === path).length;
  assert.equal(reads(), 2);
  await tick(15000);
  await click("Refresh devices");
  assert.equal(reads(), 2);
  data.denied = 0;
  data.pending = null;
  slow.resolve(Response.json(data.status));
  await idle();
  assert.equal(reads(), 3);
  assert.ok(!button(share).disabled);
  assert.deepEqual(data.posts, []);
});

test("a remote dashboard does not attempt pairing even when it can see peers", async (t) => {
  const { data, tick } = await setup(t, { hostname: "10.0.0.9" });
  data.devices = [{ ...host, binding: "a".repeat(64), online: false }];
  await tick(5000);
  assert.match(by(".device-grid").textContent, /Lab.*Offline/);
  assert.equal(button(share), undefined);
  assert.equal(button("Add device"), undefined);
  assert.ok(data.reads.every((url) => url !== path));
  assert.deepEqual(data.posts, []);
});

test("a slow roster or stale pairing read cannot overlap another poll or retire a new code", async (t) => {
  const { data, tick } = await setup(t);
  const old = Promise.withResolvers();
  const roster = Promise.withResolvers();
  data.pending = old.promise;
  data.roster = roster.promise;
  const previous = Response.json(data.status);
  await tick(5000);
  const count = data.reads.length;
  await invite();
  await tick(8000);
  assert.equal(data.reads.length, count);
  data.pending = data.roster = null;
  old.resolve(previous);
  roster.resolve(Response.json({ devices: [] }));
  await idle();
  assert.equal(data.reads.length, count + 2);
  assert.equal(by("textarea[readonly]").value, secret);
  assert.equal(data.posts.length, 1);
});

test("an unavailable network disables sharing until discovery recovers; name edits survive", async (t) => {
  const { data, tick } = await setup(t, { status: { addresses: [], problem: "Connect to a private network." } });
  await click(share);
  input(".pair-editor input", "Studio");
  assert.ok(button("Create code").disabled);
  data.status.addresses = ["10.0.0.1"];
  data.status.problem = "";
  await tick(5000);
  await click("Create code");
  assert.match(by("dialog").textContent, /10\.0\.0\.1.*Studio/);
  await answer("Cancel");
  assert.deepEqual(data.posts, []);
});
