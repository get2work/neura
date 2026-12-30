import { test } from "node:test";
import assert from "node:assert/strict";
import { Event, FakeFile } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { createChat } = await load("chat.js");
const idle = () => new Promise((resolve) => setImmediate(resolve));
const modelKey = "qwen-proxy.chat.model";
const model = "local/test-1.5";
const host = { id: model, owned_by: "local", capabilities: { vision: false } };
const peer = (id = "lab") => ({ id, name: `Desk ${id}`, address: `https://10.0.0.${id === "lab" ? 2 : 3}:8443`,
  online: true, allow_inference: true, allow_management: false, allow_automatic: false,
  binding: (id === "lab" ? "a" : "b").repeat(64), snapshot: { model_id: model, state: "ready", verified: true,
    settings: { mode: "managed", context: 8192, max_tokens: 512, vision: true } } });
const confirm = () => document.querySelector("dialog .btn-primary").click();
const change = (field, value) => {
  field.value = value;
  field.dispatchEvent(new Event("change"));
};
const sse = (text) => `data: ${JSON.stringify({ choices: [{ delta: { content: text } }] })}\n\n`;
const stream = (body) => new Response(body, { headers: { "Content-Type": "text/event-stream" } });

async function open(t, overrides = {}) {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  const state = { here: [host], devices: [peer(), peer("den")], turns: [], replies: [], ...overrides };
  const panel = document.createElement("section");
  document.body.append(panel);
  localStorage.setItem(modelKey, state.saved ?? model);
  t.mock.method(globalThis, "fetch", async (url, init) => {
    if (url === "/v1/models?provider=local") return state.hostRead ?? Response.json({ data: state.here });
    if (url === "/ui/api/local/devices") return state.peerRead ?? Response.json({ devices: state.devices });
    if (url !== "/v1/chat/completions") throw new Error(`Unexpected ${url}`);
    state.turns.push({ ...init, body: JSON.parse(init.body) });
    const reply = state.replies.shift();
    if (typeof reply === "function") return reply(init.signal);
    return reply ?? stream(sse("hel") + sse("lo") + "data: [DONE]\n\n");
  });
  const chat = createChat(panel);
  t.after(() => {
    chat.hide();
    panel.remove();
    document.querySelector("dialog")?.close();
    localStorage.removeItem(modelKey);
  });
  chat.show();
  await idle();
  const find = (selector) => panel.querySelector(selector);
  const picker = find("#chat-model");
  const input = find("#chat-input");
  const option = (id) => picker.options.find((opt) => !opt.disabled && opt.textContent.startsWith(`${id} ·`));
  const choose = (id) => {
    const item = option(id);
    assert.ok(item, `expected a selectable model on ${id}`);
    change(picker, item.value);
  };
  const send = async (text) => {
    input.value = text;
    input.dispatchEvent(new Event("keydown", { key: "Enter" }));
    await idle();
  };
  const tick = async () => {
    t.mock.timers.tick(15000);
    await idle();
  };
  return Object.assign(state, { panel, find, picker, input, option, choose, send, chat, tick });
}

function assertRemote(turn, row) {
  assert.equal(turn.method, "POST");
  assert.deepEqual(turn.headers, { "Content-Type": "application/json", Accept: "text/event-stream",
    "X-Local-Device": row.id, "X-Local-Bindings": `${row.id}:${row.binding}` });
  assert.equal(turn.credentials, "omit");
  assert.equal(turn.redirect, "error");
  assert.equal(turn.referrerPolicy, "no-referrer");
  assert.equal(turn.body.model, row.snapshot.model_id);
  assert.equal(turn.body.stream, true);
  assert.deepEqual(Object.keys(turn.body).sort(), ["messages", "model", "stream"]);
}

test("same model on three machines: explicit peer choice, streaming history and confirmed switches", async (t) => {
  const { find, picker, input, choose, option, send, turns } = await open(t);
  assert.equal(picker.value, model);
  assert.equal(new Set(picker.options.map((opt) => opt.value)).size, 3);
  const groups = picker.querySelectorAll("optgroup").map((g) => g.getAttribute("label"));
  assert.match(groups[0], /This proxy/);
  assert.match(groups[1], /Desk lab.*10\.0\.0\.2/);
  assert.match(groups[2], /Desk den/);
  assert.equal(find(".composer-attach").disabled, true);
  choose("lab");
  assert.equal(picker.value, option("lab").value);
  assert.doesNotMatch(localStorage.getItem(modelKey), /lab|aaaa|10\.0/);
  assert.match(find(".chat-notice").textContent, /Remote.*Desk lab.*10\.0\.0\.2.*full conversation.*512/);
  assert.equal(find(".composer-attach").disabled, false);
  await send("one");
  assert.match(find(".msg-model").textContent, /local\/test-1\.5.*Desk lab/);
  assert.match(find(".msg-assistant").getAttribute("aria-label"), /Desk lab/);
  assert.equal(find(".msg-md").textContent, "hello");
  await send("two");
  assertRemote(turns[0], peer());
  assertRemote(turns[1], peer());
  assert.deepEqual(turns[1].body.messages, [{ role: "user", content: "one" }, { role: "assistant", content: "hello" }, { role: "user", content: "two" }]);
  input.value = "private draft";
  const files = find("input[type=file]");
  files.files = [new FakeFile("private.png", "image", "image/png")];
  files.dispatchEvent(new Event("change"));
  choose("den");
  assert.match(document.querySelector("dialog").textContent, /Desk den.*device.*draft and attachments/);
  document.querySelector("dialog").close();
  assert.equal(picker.value, option("lab").value);
  assert.equal(input.value, "private draft");
  assert.equal(find(".att-tray").childElementCount, 1);
  choose("den");
  confirm();
  assert.equal(input.value, "");
  assert.equal(find(".att-tray").childElementCount, 0);
  assert.equal(find(".chat-log").textContent, "");
  assert.equal(turns.length, 2);
  await send("new");
  assertRemote(turns[2], peer("den"));
  assert.deepEqual(turns[2].body.messages, [{ role: "user", content: "new" }]);
  choose("here");
  confirm();
  await send("here");
  assert.deepEqual(turns[3].body.messages, [{ role: "user", content: "here" }]);
  assert.deepEqual(turns[3].headers, { "Content-Type": "application/json", Accept: "text/event-stream" });
  assert.match(find(".msg-model").textContent, /This proxy/);
});

test("paired devices show the model and name while selection and consent keep the actual destination", async (t) => {
  const row = { ...peer(`d-${"a".repeat(32)}`), name: "Studio laptop" };
  const ui = await open(t, { devices: [row] });
  const text = `${model} · Studio laptop`;
  const option = ui.picker.options[1];
  assert.equal(option.textContent, text);
  ui.input.value = "draft";
  change(ui.picker, option.value);
  assert.match(document.querySelector("dialog").textContent, /Remote · Studio laptop \(aaaaaaaa\).*10\.0\.0\.3/);
  confirm();
  assert.match(ui.find(".chat-notice").textContent, /Studio laptop \(aaaaaaaa\).*10\.0\.0\.3.*full conversation/);
  await ui.send("first");
  assertRemote(ui.turns[0], row);
  ui.chat.hide();
  let finish;
  ui.peerRead = new Promise((resolve) => { finish = resolve; });
  await ui.chat.show();
  assert.equal(ui.picker.options[0].textContent, `${text} (checking)`);
  finish(Response.json({ devices: [] }));
  await idle();
  assert.equal(ui.picker.options[0].textContent, `${text} (unavailable)`);
  assert.equal(ui.picker.value, "");
});

test("paired devices with duplicate names show short IDs even if the selected device goes offline", async (t) => {
  const devices = ["a", "b"].map((digit) => ({ ...peer(`d-${digit.repeat(32)}`), name: "Studio" }));
  const ui = await open(t, { devices });
  const first = `${model} · Studio (aaaaaaaa)`;
  const second = `${model} · Studio (bbbbbbbb)`;
  assert.deepEqual(ui.picker.options.map((opt) => opt.textContent), [`here · ${model}`, first, second]);
  change(ui.picker, ui.picker.options[1].value);
  devices[0].online = false;
  await ui.tick();
  assert.deepEqual(ui.picker.options.map((opt) => opt.textContent), [`${first} (unavailable)`, `here · ${model}`, second]);
});

test("host and peer reads are independent; no automatic remote choice even when this proxy is off", async (t) => {
  let finish;
  const ui = await open(t, { peerRead: new Promise((resolve) => { finish = resolve; }) });
  await ui.send("here only");
  assert.equal(ui.turns.length, 1);
  assert.equal(ui.turns[0].headers["X-Local-Device"], undefined);
  const discovery = fetch.mock.calls.find(({ arguments: [url] }) => url === "/ui/api/local/devices");
  assert.ok(discovery, "peer discovery should run alongside the host read");
  ui.chat.hide();
  assert.equal(discovery.arguments[1].signal.aborted, true);
  ui.peerRead = null;
  ui.hostRead = Response.json({}, { status: 503 });
  await ui.chat.show();
  finish(Response.json({ devices: [peer("old")] }));
  await idle();
  assert.equal(ui.option("old"), undefined);
  assert.equal(ui.picker.value, "");
  await ui.send("not for either remote");
  assert.equal(ui.turns.length, 1);
  ui.choose("den");
  confirm();
  await ui.send("den only");
  assertRemote(ui.turns[1], peer("den"));
  assert.deepEqual(ui.turns[1].body.messages, [{ role: "user", content: "den only" }]);
  ui.chat.hide();
  const count = fetch.mock.callCount();
  await ui.tick();
  assert.equal(fetch.mock.callCount(), count);
});

test("an unavailable or changed destination never falls back, reconnect restores only the original binding", async (t) => {
  const ui = await open(t, { here: [], saved: "local/" });
  assert.equal(ui.picker.options.length, 3);
  assert.equal(ui.picker.value, "");
  assert.equal(ui.picker.options[0].disabled, true);
  ui.choose("lab");
  await ui.send("private");
  ui.here = [host];
  const lab = peer();
  for (const changes of [{ online: false }, { allow_inference: false }, { snapshot: { ...lab.snapshot, verified: false } },
    { snapshot: { ...lab.snapshot, state: "starting" } }, { snapshot: { ...lab.snapshot, settings: { mode: "external" } } },
    { snapshot: { ...lab.snapshot, model_id: "local/other" } }, { address: "https://10.0.0.8:1234" },
    { binding: null }, { error: "offline" }, { binding: "c".repeat(64) }]) {
    ui.devices = [peer("den"), { ...lab, ...changes }];
    await ui.tick();
    assert.equal(ui.picker.value, "");
    assert.match(ui.picker.options[0].textContent, /lab.*unavailable/);
    assert.equal(ui.find(".send-btn").getAttribute("aria-disabled"), "true");
    await ui.send("still private");
    assert.equal(ui.turns.length, 1);
  }
  ui.choose("lab");
  ui.devices = [];
  await ui.tick();
  confirm();
  assert.equal(ui.input.value, "still private", "a stale dialog cannot commit a changed device");
  ui.devices = [peer("den"), lab];
  await ui.tick();
  assert.equal(ui.picker.value, ui.option("lab").value);
  assert.equal(ui.turns.length, 1);
  ui.find(".send-btn").click();
  await idle();
  assertRemote(ui.turns[1], lab);
  assert.deepEqual(ui.turns[1].body.messages.map((m) => m.content), ["private", "hello", "still private"]);
});

test("invalid, reserved and ambiguous devices are not offered; discovery failure also blocks Retry", async (t) => {
  const ui = await open(t);
  ui.choose("lab");
  ui.replies.push(Response.json({ error: { code: "local_peer", message: "unavailable" } }, { status: 503 }));
  await ui.send("try");
  const retry = ui.find(".msg-error button");
  for (const rows of [[peer("here")], [peer("auto")], [peer("bad id")], [peer(), peer()],
    [{ ...peer(), binding: "bad" }], [{ ...peer(), snapshot: { ...peer().snapshot, model_id: "local/test@project" } }]]) {
    ui.devices = rows;
    await ui.tick();
    assert.deepEqual(ui.picker.options.map((opt) => opt.value), ["", model]);
    retry.click();
    assert.equal(ui.turns.length, 1);
  }
  ui.devices = [peer()];
  await ui.tick();
  ui.peerRead = Response.json({}, { status: 503 });
  await ui.tick();
  retry.click();
  assert.equal(ui.turns.length, 1);
  ui.peerRead = null;
  await ui.tick();
  retry.click();
  await idle();
  assertRemote(ui.turns[1], peer());
  assert.deepEqual(ui.turns[1].body.messages, [{ role: "user", content: "try" }]);
});

test("vision rechecks the peer, not a host card with the same model ID, including earlier images", async (t) => {
  const ui = await open(t);
  ui.choose("lab");
  const files = ui.find("input[type=file]");
  files.files = [new FakeFile("photo.png", "image", "image/png")];
  files.dispatchEvent(new Event("change"));
  t.mock.timers.tick(1);
  await idle();
  await ui.send("see");
  assert.equal(ui.turns[0].body.messages[0].content[1].image_url.url, "data:image/png;base64,aW1hZ2U=");
  ui.devices[0].snapshot.settings.vision = false;
  await ui.tick();
  assert.equal(ui.find(".composer-attach").disabled, true);
  await ui.send("more");
  assert.match(ui.find(".att-note").textContent, /start a new chat/);
  assert.equal(ui.turns.length, 1);
});

test("Stop aborts the actual remote stream; refresh during a reply never changes its source", async (t) => {
  const ui = await open(t);
  ui.choose("lab");
  ui.replies.push((signal) => stream(new ReadableStream({ start(controller) {
    controller.enqueue(new TextEncoder().encode(sse("partial")));
    signal.addEventListener("abort", () => controller.error(signal.reason));
  } })));
  await ui.send("stream");
  assert.ok(ui.chat.busy());
  assert.ok(ui.picker.disabled);
  ui.devices = [peer("den")];
  await ui.tick();
  assert.match(ui.find(".msg-md").textContent, /partial/);
  ui.find(".is-stop").click();
  await idle();
  assert.equal(ui.turns[0].signal.aborted, true);
  assert.equal(ui.chat.busy(), false);
  assert.match(ui.find(".msg-model").textContent, /Desk lab/);
  assert.match(ui.find(".msg-meta").textContent, /stopped/);
  await ui.send("unavailable");
  assert.equal(ui.turns.length, 1);
});

test("a server-side revocation refreshes the active tab without retrying or restarting a hidden poller", async (t) => {
  const ui = await open(t);
  ui.choose("lab");
  ui.devices[0].allow_inference = false;
  const refusal = () => Response.json({ error: { code: "forbidden", message: "Not permitted" } }, { status: 403 });
  ui.replies.push(refusal());
  await ui.send("first");
  assert.equal(ui.picker.value, "");
  assert.match(ui.find(".chat-catalog").textContent, /Desk lab.*unavailable/);
  ui.find(".msg-error button").click();
  assert.equal(ui.turns.length, 1);
  ui.devices[0].allow_inference = true;
  await ui.tick();
  let finish;
  ui.replies.push(() => new Promise((resolve) => { finish = resolve; }));
  ui.find(".msg-error button").click();
  assert.equal(ui.turns.length, 2);
  ui.chat.hide();
  const count = fetch.mock.callCount();
  finish(refusal());
  await idle();
  await ui.tick();
  assert.equal(fetch.mock.callCount(), count);
});
