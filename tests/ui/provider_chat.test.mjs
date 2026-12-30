import { test } from "node:test";
import assert from "node:assert/strict";
import { Event, FakeFile } from "./dom_stub.mjs";
import { loadDashboard } from "./assets.mjs";

const idle = () => new Promise((resolve) => setImmediate(resolve));
const byId = (id) => document.getElementById(id);
const choose = (value) => {
  byId("chat-model").value = value;
  byId("chat-model").dispatchEvent(new Event("change"));
};
const confirm = () => document.querySelector("dialog .btn-primary").click();

test("Chat never forwards a draft from a missing model and separates Qwen models and projects", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval", "Date"], now: Date.now() });
  globalThis.history = { replaceState(_state, _title, hash) { location.hash = hash; } };
  t.after(() => { delete globalThis.history; });
  localStorage.setItem("qwen-proxy.chat.model", "gemini/auto");
  const local = { id: "local/qwen4-35b-uncensored", owned_by: "local", capabilities: { vision: false, stream: true } };
  const responses = { session: { token: "test" }, usage: { updated_at: new Date().toISOString() },
    models: { data: ["qwen3-max", "qwen/qwen3-max", "qwen3-max@docs", "code/coder"].map((id) => ({ id })).concat(local) },
    "models?provider=local": { data: [local] },
    devices: { devices: [{ id: "studio", name: "Studio", address: "https://10.0.0.2:8443", binding: "a".repeat(64), online: true,
      allow_inference: true, snapshot: { model_id: local.id, state: "ready", verified: true, settings: { mode: "managed" } } }] },
    completions: { choices: [{ message: { content: "answer" } }] } };
  await loadDashboard(t, responses, "#chat");
  const turns = () => fetch.mock.calls.filter(({ arguments: [url] }) => url === "/v1/chat/completions").map(({ arguments: [, opts] }) => ({ ...JSON.parse(opts.body), authorization: opts.headers.Authorization }));
  const send = async (text) => {
    byId("chat-input").value = text;
    document.querySelector(".send-btn").click();
    await idle();
    return turns().at(-1);
  };
  const model = byId("chat-model");
  assert.deepEqual(model.options.map((opt) => opt.value), ["", "qwen3-max", "qwen3-max@docs", "code/coder"]);
  assert.equal(model.value, "");
  assert.match(model.options[0].textContent, /unavailable/);
  const picker = document.querySelector("input[type=file]");
  picker.files = [new FakeFile("private.md", "file")];
  picker.dispatchEvent(new Event("change"));
  await send("draft");
  byId("tab-logs").click();
  byId("tab-chat").click();
  await idle();
  byId("chat-input").dispatchEvent(new Event("keydown", { key: "Enter" }));
  choose("qwen3-max");
  document.querySelector("dialog").close();
  assert.equal(model.value, "");
  assert.equal(byId("chat-input").value, "draft");
  assert.equal(document.querySelector(".att-tray").childElementCount, 1);
  choose("qwen3-max");
  confirm();
  assert.equal(byId("chat-input").value, "");
  assert.equal(document.querySelector(".att-tray").childElementCount, 0);
  assert.equal(turns().length, 0);
  byId("chat-key").value = "test-key";
  byId("chat-key").dispatchEvent(new Event("input"));
  const first = await send("private");
  assert.ok(first.agent_id);
  assert.equal(first.authorization, "Bearer test-key");
  assert.equal(first.model, "qwen3-max");
  choose("qwen3-max@docs");
  confirm();
  const project = await send("notes");
  assert.notEqual(first.agent_id, project.agent_id);
  assert.equal(project.model, "qwen3-max@docs");
  assert.deepEqual(project.messages, [{ role: "user", content: "notes" }]);
  choose("code/coder");
  confirm();
  assert.match(document.querySelector(".chat-notice").textContent, /Qwen Code/);
  const code = await send("code");
  assert.equal(code.model, "code/coder");
  assert.notEqual(code.agent_id, project.agent_id);
  assert.deepEqual(code.messages, [{ role: "user", content: "code" }]);

  const discovery = () => fetch.mock.calls.filter(({ arguments: [url] }) => url === "/ui/api/local/devices");
  assert.equal(discovery().length, 0);
  const provider = byId("chat-provider");
  const switchTo = (value) => {
    provider.value = value;
    provider.dispatchEvent(new Event("change"));
  };
  picker.files = [new FakeFile("from-code.txt", "private")];
  picker.dispatchEvent(new Event("change"));
  byId("chat-input").value = "private draft";
  switchTo("local");
  document.querySelector("dialog").close();
  assert.equal(provider.value, "qwen");
  assert.equal(byId("chat-input").value, "private draft");
  assert.equal(document.querySelector(".att-tray").childElementCount, 1);
  switchTo("local");
  confirm();
  await idle();
  assert.equal(model.value, local.id);
  assert.equal(byId("chat-input").value, "");
  assert.equal(document.querySelector(".att-tray").childElementCount, 0);
  assert.equal(document.querySelector(".key-btn").hidden, true);
  assert.equal(byId("chat-key-row").hidden, true);
  const catalog = () => fetch.mock.calls.filter(({ arguments: [url] }) => url.startsWith("/v1/models")).at(-1).arguments;
  assert.equal(catalog()[0], "/v1/models?provider=local");
  assert.deepEqual(catalog()[1].headers, { Accept: "application/json" });
  assert.equal(catalog()[1].credentials, "omit");
  assert.equal(catalog()[1].referrerPolicy, "no-referrer");
  const turn = await send("on device");
  assert.deepEqual(turn, { model: local.id, stream: true, messages: [{ role: "user", content: "on device" }], authorization: undefined });
  assert.equal(turns().length, 4);
  const posted = fetch.mock.calls.filter(({ arguments: [url] }) => url === "/v1/chat/completions").at(-1).arguments[1];
  assert.deepEqual(posted.headers, { "Content-Type": "application/json", Accept: "text/event-stream" });
  assert.equal(posted.credentials, "omit");
  assert.equal(discovery().length, 1, "Local also checks connected devices");
  const options = discovery()[0].arguments[1];
  assert.deepEqual(options.headers, { Accept: "application/json" });
  assert.equal(options.credentials, "omit");
  choose(model.options.find((opt) => opt.textContent.includes("studio")).value);
  assert.match(document.querySelector("dialog").textContent, /Studio.*clears this conversation/);
  confirm();
  const peer = await send("on studio");
  assert.deepEqual(peer, { model: local.id, stream: true, messages: [{ role: "user", content: "on studio" }], authorization: undefined });
  const last = fetch.mock.calls.filter(({ arguments: [url] }) => url === "/v1/chat/completions").at(-1).arguments[1];
  assert.deepEqual(last.headers, { "Content-Type": "application/json", Accept: "text/event-stream",
    "X-Local-Device": "studio", "X-Local-Bindings": `studio:${"a".repeat(64)}` });
  assert.equal(last.credentials, "omit");
  switchTo("qwen");
  confirm();
  await idle();
  assert.equal(catalog()[1].headers.Authorization, "Bearer test-key");
  assert.equal(model.value, "code/coder");
  const again = await send("back");
  assert.deepEqual(again.messages, [{ role: "user", content: "back" }]);
  assert.notEqual(again.agent_id, code.agent_id);
  assert.equal(again.authorization, "Bearer test-key");
  assert.equal(discovery().length, 1);
  switchTo("local");
  confirm();
  await idle();
  assert.equal(model.value, "", "choosing Local again does not opt back in to the remote device");
});
