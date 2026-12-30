import { test } from "node:test";
import assert from "node:assert/strict";
import { Event, FakeFile } from "./dom_stub.mjs";
import { load, loadDashboard } from "./assets.mjs";

const { createChat } = await load("chat.js");
const { fmtInt } = await load("dom.js");
const idle = () => new Promise((resolve) => setImmediate(resolve));
const modelKey = "qwen-proxy.chat.model";
const catalog = "/v1/models?provider=local";
const devices = "/ui/api/local/devices";
const muse = { id: "local/muse-glimmer-1.5-30b", owned_by: "local", context_length: 8192, max_output_tokens: 1024,
  capabilities: { stream: true, tools: true, vision: true } };
const text = { ...muse, id: "local/custom-fast", capabilities: { stream: true, vision: false } };
const change = (field, value) => {
  field.value = value;
  field.dispatchEvent(new Event("change"));
};
const confirm = () => document.querySelector("dialog .btn-primary").click();
const stream = (...frames) => new Response(frames.map((frame) => `data: ${JSON.stringify(frame)}\n\n`).join("") + "data: [DONE]\n\n",
  { headers: { "Content-Type": "text/event-stream", "X-Qwen-Model": "wrong", "X-Local-Max-Tokens": "12" } });

async function open(t, model = muse) {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  const panel = document.createElement("section");
  document.body.append(panel);
  localStorage.setItem(modelKey, model.id);
  t.after(() => { panel.remove(); localStorage.removeItem(modelKey); });
  const replies = [];
  const catalogs = [];
  const turns = [];
  t.mock.method(globalThis, "fetch", async (url, opts) => {
    if (url === devices) return Response.json({ devices: [] });
    if (url === catalog) return catalogs.shift() ?? Response.json({ data: [model] });
    if (url !== "/v1/chat/completions") throw new Error(`unexpected request ${url}`);
    turns.push({ ...opts, body: JSON.parse(opts.body) });
    return replies.shift() ?? Response.json({ choices: [{ message: { content: "answer" } }] });
  });
  const onLimit = t.mock.fn();
  const chat = createChat(panel, { onLimit, onCaptcha: (notify) => notify({ blocked: true }),
    usage: { limits: () => [{ model: model.id }], onChange() {} } });
  await chat.show();
  const find = (selector) => panel.querySelector(selector);
  const send = async (value) => {
    find("#chat-input").value = value;
    find(".send-btn").click();
    await idle();
  };
  return { panel, chat, replies, catalogs, turns, onLimit, find, send };
}

test("local vision sends only inline data, streams usage and resends the history without credentials", async (t) => {
  const { chat, replies, catalogs, turns, find, send } = await open(t);
  assert.deepEqual(fetch.mock.calls.map((call) => call.arguments[0]), [catalog, devices]);
  for (const { arguments: [, options] } of fetch.mock.calls) {
    assert.deepEqual(options.headers, { Accept: "application/json" });
    assert.equal(options.credentials, "omit");
    assert.equal(options.referrerPolicy, "no-referrer");
    assert.equal(options.redirect, "error");
  }
  assert.equal(find("#chat-provider").value, "local");
  assert.equal(find("#chat-model").value, muse.id);
  assert.equal(find("#chat-limit").hidden, true);
  assert.match(find(".chat-model .badge").textContent, /vision/);
  const notice = find(".chat-notice").textContent;
  assert.ok(notice.includes(fmtInt(8192)) && notice.includes(fmtInt(1024)));
  assert.doesNotMatch(notice, /Qwen/);
  const files = find("input[type=file]");
  files.files = [new FakeFile("private.png", "image", "image/png")];
  files.dispatchEvent(new Event("change"));
  t.mock.timers.tick(1);
  await idle();
  replies.push(stream({ choices: [{ delta: { reasoning_content: "thinking" } }] }, { choices: [{ delta: { content: "seen" }, finish_reason: "length" }] },
    { choices: [], usage: { prompt_tokens: 70, completion_tokens: 12 } }));
  await send("describe");
  const user = { role: "user", content: [{ type: "text", text: "describe" }, { type: "image_url", image_url: { url: "data:image/png;base64,aW1hZ2U=" } }] };
  assert.deepEqual(turns[0].body, { model: muse.id, messages: [user], stream: true });
  assert.deepEqual(turns[0].headers, { "Content-Type": "application/json", Accept: "text/event-stream" });
  assert.equal(turns[0].credentials, "omit");
  assert.equal(turns[0].referrerPolicy, "no-referrer");
  assert.equal(turns[0].redirect, "error");
  assert.match(find(".msg-meta").textContent, /70 in.*12 out.*output cap 12 tokens.*output limit reached/);
  assert.doesNotMatch(find(".msg-assistant").textContent, /Qwen|verification|wrong/);
  await send("next");
  assert.deepEqual(turns[1].body.messages, [user, { role: "assistant", content: "seen" }, { role: "user", content: "next" }]);
  catalogs.push(Response.json({ data: [{ ...muse, capabilities: { vision: false } }] }));
  await chat.show();
  await send("do not resend the image");
  assert.match(find(".att-note").textContent, /start a new chat/);
  assert.equal(turns.length, 2);
});

test("a local model without streaming shows an estimated input count rather than measured usage", async (t) => {
  const { replies, turns, find, send } = await open(t, { ...text, capabilities: { stream: false } });
  replies.push(Response.json({ choices: [{ message: { content: "done" } }] }, { headers: { "X-Local-Estimated-Prompt-Tokens": "400" } }));
  await send("non-streaming");
  assert.equal(turns[0].body.stream, false);
  assert.equal(turns[0].headers.Accept, "application/json");
  assert.match(find(".msg-meta").textContent, /400 in \(estimated\)/);
  assert.doesNotMatch(find(".msg-meta").textContent, /measured|0 out/);
});

test("local chat blocks files and text-only images even on a repeated Send", async (t) => {
  const { panel, chat, catalogs, turns, find, send } = await open(t, text);
  assert.equal(find(".composer-attach").disabled, true);
  panel.dispatchEvent(new Event("drop", { dataTransfer: { types: ["Files"], files: [new FakeFile("x.png", "image")] } }));
  await send("try");
  await send("try again");
  assert.match(find(".att-note").textContent, /text only/);
  find(".att-remove").click();
  catalogs.push(Response.json({ data: [muse] }));
  await chat.show();
  change(find("#chat-model"), muse.id);
  confirm();
  assert.equal(find("#chat-input").value, "");
  find("#chat-input").dispatchEvent(new Event("paste", { clipboardData: { types: ["Files"], files: [new FakeFile("secret.md", "data")] } }));
  await send("text");
  await send("text");
  assert.equal(turns.length, 0);
  assert.match(find(".att-note").textContent, /Remove unsupported/);
  find(".att-remove").click();
  await send("text");
  assert.deepEqual(turns[0].body.messages, [{ role: "user", content: "text" }]);
});

test("local rate limits, context, auth and late errors do not offer Qwen recovery actions", async (t) => {
  const { chat, replies, turns, onLimit, find, send } = await open(t, text);
  for (const [status, code, title] of [[429, "model_quota_exhausted", /busy/], [400, "local_context", /context limit/], [401, "invalid_api_key", /Local request failed/]]) {
    replies.push(Response.json({ error: { code, message: "Refused" } }, { status, headers: { "Retry-After": "2" } }));
    await send("try");
    const card = find(".msg-error");
    assert.match(card.textContent, title);
    assert.match(card.textContent, /Retry-After 2/);
    assert.doesNotMatch(card.textContent, /Qwen|Set an API key|Send to/);
    chat.reset();
  }
  replies.push(stream({ choices: [{ delta: { content: "start" } }] }, { error: { status: 503, code: "local_unavailable", message: "offline" } }));
  await send("late");
  assert.match(find(".msg-error").textContent, /Local model unavailable.*offline/);
  find(".msg-error button").click();
  await idle();
  assert.equal(turns.length, 5);
  assert.deepEqual(turns.at(-1).body.messages, [{ role: "user", content: "late" }]);
  assert.ok(turns.every((turn) => turn.body.model === text.id));
  assert.equal(onLimit.mock.callCount(), 0);
});

test("switching providers cancels a queued key check even when switching straight back", async (t) => {
  const panel = document.createElement("section");
  document.body.append(panel);
  t.after(() => { panel.remove(); localStorage.removeItem(modelKey); });
  const qwen = () => Response.json({ data: [{ id: "qwen3-max" }] });
  let release;
  const reads = [qwen(), new Promise((resolve) => { release = resolve; }), qwen()];
  const posted = [];
  t.mock.method(globalThis, "fetch", async (url, opts) => {
    if (url === "/v1/models") return reads.shift();
    if (url === catalog) return Response.json({ data: [text] });
    if (url === devices) return Response.json({ devices: [] });
    posted.push(JSON.parse(opts.body));
    return Response.json({ choices: [{ message: { content: "reply" } }] });
  });
  const chat = createChat(panel);
  await chat.show();
  const find = (selector) => panel.querySelector(selector);
  change(find("#chat-key"), "key");
  find("#chat-input").value = "unsent";
  find(".send-btn").click();
  change(find("#chat-provider"), "local");
  confirm();
  await idle();
  change(find("#chat-provider"), "qwen");
  await idle();
  find("#chat-input").value = "fresh";
  find(".send-btn").click();
  await idle();
  assert.deepEqual(posted.map((turn) => turn.messages[0].content), ["fresh"]);
  release(qwen());
  await idle();
  assert.equal(posted.length, 1);
});

test("a late catalog and an in-flight reply cannot undo a Local settings refresh", async (t) => {
  const { chat, catalogs, replies, turns, find, send } = await open(t);
  let finish;
  replies.push(new Promise((resolve) => { finish = resolve; }));
  await send("waiting");
  assert.match(find(".msg-status").textContent, /local model/);
  assert.equal(find("#chat-provider").disabled, true);
  chat.hide();
  catalogs.push(Response.json({ data: [text] }));
  await chat.show();
  finish(Response.json({ choices: [{ message: { content: "done" } }] }));
  await idle();
  assert.equal(find("#chat-model").value, "");
  assert.match(find("#chat-model").options[0].textContent, /unavailable/);
  let release;
  catalogs.push(new Promise((resolve) => { release = resolve; }), Response.json({ data: [] }));
  const older = chat.show();
  await chat.show();
  release(Response.json({ data: [muse] }));
  await older;
  await send("not sent");
  assert.equal(turns.length, 1);
  assert.equal(find("#chat-model").disabled, true);
  assert.ok(find(".chat-catalog [href='#local']"));
});

test("opening Chat with a missing local model never checks Qwen; returning from Local requires an explicit new choice", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval", "Date"], now: Date.now() });
  globalThis.history = { replaceState(_state, _title, hash) { location.hash = hash; } };
  localStorage.setItem(modelKey, muse.id);
  t.after(() => { delete globalThis.history; localStorage.removeItem(modelKey); });
  const responses = { session: { token: "test" }, usage: { updated_at: new Date().toISOString() },
    local: Response.json({ error: { message: "still starting" } }, { status: 503 }),
    "models?provider=local": { data: [] }, completions: { choices: [{ message: { content: "ok" } }] } };
  const calls = await loadDashboard(t, responses, "#chat");
  const byId = (id) => document.getElementById(id);
  const picker = byId("chat-model");
  assert.equal(picker.value, "");
  byId("chat-input").value = "old draft";
  byId("tab-local").click();
  await idle();
  responses["models?provider=local"].data = [{ id: "qwen3-max" }, { ...muse, id: "local/muse@work" }, { ...muse, id: "qwen/local/muse" }, text];
  byId("tab-chat").click();
  await idle();
  assert.deepEqual(picker.options.map((item) => item.value), ["", text.id]);
  assert.equal(localStorage.getItem(modelKey), muse.id);
  document.querySelector(".send-btn").click();
  assert.deepEqual(calls.filter(([, url]) => url.startsWith("/v1/")), [["GET", catalog], ["GET", catalog]]);
  change(picker, text.id);
  document.querySelector("dialog").close();
  assert.equal(picker.value, "");
  assert.equal(byId("chat-input").value, "old draft");
  change(picker, text.id);
  confirm();
  assert.equal(byId("chat-input").value, "");
  assert.equal(localStorage.getItem(modelKey), text.id);
  byId("chat-input").value = "new";
  byId("chat-input").dispatchEvent(new Event("keydown", { key: "Enter" }));
  await idle();
  const turns = fetch.mock.calls.filter(({ arguments: [url] }) => url === "/v1/chat/completions");
  assert.deepEqual(turns.map((call) => JSON.parse(call.arguments[1].body)), [
    { model: text.id, messages: [{ role: "user", content: "new" }], stream: true },
  ]);
});
