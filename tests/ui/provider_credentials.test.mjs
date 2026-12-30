import { test } from "node:test";
import assert from "node:assert/strict";
import { Event, FakeFile } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { createChat } = await load("chat.js");
const idle = () => new Promise((resolve) => setImmediate(resolve));

async function open(t) {
  localStorage.removeItem("qwen-proxy.chat.model");
  const panel = document.createElement("section");
  document.body.append(panel);
  t.after(() => panel.remove());
  const list = (...ids) => Response.json({ data: ids.map((id) => ({ id })) });
  const queue = [];
  const catalogs = [];
  const turns = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    const auth = options.headers.Authorization;
    if (url === "/v1/models") {
      catalogs.push(auth);
      return queue.shift() ?? list("qwen3-max", "qwen3-coder-plus");
    }
    turns.push({ auth, ...JSON.parse(options.body) });
    return Response.json({ choices: [{ message: { content: "result" } }], usage: { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 } });
  });
  const chat = createChat(panel);
  chat.show();
  await idle();
  const find = (selector) => panel.querySelector(selector);
  const key = (value, change = true) => {
    const input = find("#chat-key");
    input.value = value;
    input.dispatchEvent(new Event("input"));
    if (change) input.dispatchEvent(new Event("change"));
  };
  async function send(text) {
    find("#chat-input").value = text;
    find(".send-btn").click();
    await idle();
  }
  return { chat, find, key, send, list, queue, catalogs, turns };
}

test("changing or clearing the Qwen key drops messages, results, drafts, pending files and the agent", async (t) => {
  const { find, key, send, turns } = await open(t);
  key("fake-a", false);
  await send("private A");
  const files = find("input[type=file]");
  files.files = [new FakeFile("private.md", "A")];
  files.dispatchEvent(new Event("change"));
  find("#chat-input").value = "draft A";
  key("fake-b", false);
  assert.equal(find(".chat-log").textContent, "");
  assert.equal(find("#chat-input").value, "");
  assert.equal(find(".att-tray").childElementCount, 0);
  await send("hello B");
  find("#chat-key-row button").click();
  await idle();
  await send("without key");
  assert.deepEqual(turns.map((turn) => turn.auth), ["Bearer fake-a", "Bearer fake-b", undefined]);
  assert.deepEqual(turns.map((turn) => turn.messages.map((m) => m.content)), [["private A"], ["hello B"], ["without key"]]);
  assert.equal(new Set(turns.map((turn) => turn.agent_id)).size, 3);
});

test("Qwen catalogs refresh with the current key, ignore stale loads and preserve a valid model", async (t) => {
  const { find, key, list, queue, catalogs, chat, send, turns } = await open(t);
  const picker = find("#chat-model");
  picker.value = "qwen3-coder-plus";
  picker.dispatchEvent(new Event("change"));
  let release;
  queue.push(new Promise((resolve) => { release = resolve; }), list("qwen3-coder-plus", "new"));
  key("a");
  key("b");
  await idle();
  release(list("stale"));
  await idle();
  assert.deepEqual(catalogs, [undefined, "Bearer a", "Bearer b"]);
  assert.equal(picker.value, "qwen3-coder-plus");
  assert.deepEqual(picker.options.map((o) => o.value), ["qwen3-coder-plus", "new"]);
  chat.hide();
  queue.push(list("newer"));
  chat.show();
  await idle();
  assert.equal(catalogs.length, 4);
  assert.equal(catalogs.at(-1), "Bearer b");
  assert.ok(picker.options.some((opt) => opt.value === "newer"));
  assert.match(picker.options.find((opt) => opt.disabled).textContent, /qwen3-coder-plus.*unavailable/i);
  await send("do not reroute me");
  assert.equal(turns.length, 0);
});

test("a stale key check cannot hold a newer key's Send or post a cleared draft", async (t) => {
  const { key, queue, list, send, turns } = await open(t);
  let release;
  queue.push(new Promise((resolve) => { release = resolve; }));
  key("old");
  await send("old message");
  key("new");
  await send("new message");
  release(list("old-catalog"));
  await idle();
  assert.deepEqual(turns.map((turn) => [turn.auth, turn.messages[0].content]), [["Bearer new", "new message"]]);
});

test("missing Qwen token usage is unavailable, not a measured zero", async (t) => {
  const { find, send } = await open(t);
  await send("hello");
  assert.match(find(".msg-meta").textContent, /unavailable/i);
  assert.doesNotMatch(find(".msg-meta").textContent, /measured|0 in/);
});
