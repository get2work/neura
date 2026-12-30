import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { createChat } = await load("chat.js");
const { openDeviceChat } = await load("device_qwen_chat.js");
const idle = () => new Promise((resolve) => setImmediate(resolve));
const PATH = "/ui/api/paired-qwen";
const peer = (hex = "a") => ({ id: `d-${hex.repeat(32)}`, name: "Z13", online: true,
  binding: "c".repeat(64), grant: "d".repeat(32), model: "qwen4-max" });
const dialog = () => document.querySelector("dialog[open]");
const button = (text, root = dialog()) => root.querySelectorAll("button").find((b) => b.textContent === text);
const input = () => dialog().querySelector("textarea");
const enter = (text, options = {}) => {
  input().value = text;
  input().dispatchEvent(new Event("keydown", { key: "Enter", ...options }));
};

function setup(t) {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  const ui = { rows: [peer()], reads: [], posts: [], replies: [], other: [] };
  t.mock.method(globalThis, "fetch", async (url, init) => {
    if (url === "/ui/api/session") return ui.session ?? Response.json({ token: "dashboard" });
    if (url === PATH && init.method === "GET") {
      ui.reads.push(init);
      return ui.read ?? Response.json({ outbound: ui.rows });
    }
    if (url === `${PATH}/chat` && init.method === "POST") {
      ui.posts.push({ ...init, body: JSON.parse(init.body) });
      return ui.replies.shift() ?? Response.json({ text: "hello" });
    }
    ui.other.push(url);
    throw new Error(`Unexpected ${url}`);
  });
  const panel = document.createElement("section");
  document.body.append(panel);
  const chat = createChat(panel);
  const launch = button("Qwen on device", panel);
  assert.ok(launch && !launch.hidden);
  t.after(() => {
    dialog()?.close();
    chat.hide();
    panel.remove();
    assert.deepEqual(ui.other, [], "no legacy chat, account, model or local inference calls");
  });
  return Object.assign(ui, { panel, launch });
}

async function fromAccounts(row = peer()) {
  openDeviceChat(row);
  await idle();
  button("Start chat").click();
}

test("Chat toolbar chooses a specific host, confirms it and sends only this dialog’s text history", async (t) => {
  const ui = setup(t);
  const save = t.mock.method(localStorage, "setItem");
  const draft = ui.panel.querySelector("#chat-input");
  draft.value = "not for the host";
  ui.panel.querySelector("#chat-key").value = "local key";
  ui.rows.push(peer("b"), { ...peer("c"), online: false }, { ...peer("d"), grant: null });
  ui.launch.click();
  await idle();
  const choices = dialog().querySelectorAll(".suggestion");
  assert.equal(choices.length, 2);
  const target = ui.rows[1];
  assert.ok(choices[1].textContent.includes(target.id));
  choices[1].click();
  assert.ok(dialog().textContent.includes(target.id));
  assert.match(dialog().textContent, /Z13.*qwen4-max.*full text history.*device and Qwen.*quota.*memory.*No files, API keys or tools/);
  assert.equal(dialog().querySelector("textarea, input, select"), null);
  button("Start chat").click();
  choices[0].click();
  assert.equal(dialog().querySelector("input, select"), null);
  enter("line", { shiftKey: true });
  enter("composing", { isComposing: true });
  assert.equal(ui.reads.length, 1);
  const raw = "<img src='x'>[link](https://example.invalid)";
  ui.replies.push(Response.json({ text: raw }));
  input().value = "one";
  button("Send").click();
  enter("one");
  await idle();
  assert.equal(dialog().querySelector(".msg-assistant .msg-text").textContent, raw);
  assert.equal(dialog().querySelector("img, a"), null);
  enter("two");
  await idle();
  assert.equal(ui.reads.length, 3);
  assert.equal(ui.posts.length, 2);
  assert.equal(ui.posts[0].headers.Authorization, undefined);
  assert.equal(ui.posts[0].headers["X-QP-Token"], "dashboard");
  assert.deepEqual(ui.posts[1].body, { device: target.id, binding: target.binding, grant: target.grant,
    model: target.model, confirm: true, messages: [
      { role: "user", content: "one" }, { role: "assistant", content: raw }, { role: "user", content: "two" },
    ] });
  assert.equal(draft.value, "not for the host");
  assert.equal(ui.panel.querySelector(".chat-log").textContent, "");
  button("Close").click();
  await fromAccounts();
  assert.equal(input().value, "");
  assert.equal(dialog().querySelector(".chat-log").textContent, "");
  assert.equal(save.mock.callCount(), 0);
});

test("offline, unshared, malformed or ambiguous rows cannot be chosen; stale Accounts buttons never fall back", async (t) => {
  const ui = setup(t);
  for (const change of [{ online: 1 }, { id: "here" }, { binding: "bad" }, { grant: "bad" }, { model: "local/model" }]) {
    ui.rows = [{ ...peer(), ...change }];
    ui.launch.click();
    await idle();
    assert.match(dialog().textContent, /Accounts/);
    assert.equal(dialog().querySelector(".suggestion, textarea, .btn-primary"), null);
    dialog().close();
  }
  ui.rows = [peer(), peer()];
  ui.launch.click();
  await idle();
  assert.match(dialog().textContent, /Could not check/);
  ui.rows = [peer("b")];
  button("Try again").click();
  await idle();
  assert.ok(dialog().querySelector(".suggestion"));
  dialog().close();
  openDeviceChat(peer());
  await idle();
  assert.match(dialog().textContent, /unavailable/);
  assert.equal(dialog().querySelector(".suggestion, textarea, .btn-primary"), null);
});

test("a failed host check offers a retry, not setup, and keeps an unsent draft", async (t) => {
  const ui = setup(t);
  ui.read = Response.json({ outbound: [], roster_error: true });
  ui.launch.click();
  await idle();
  assert.match(dialog().textContent, /Could not check paired hosts/);
  assert.doesNotMatch(dialog().textContent, /No shared|ask the host/);
  ui.read = null;
  button("Try again").click();
  await idle();
  dialog().querySelector(".suggestion").click();
  button("Start chat").click();
  ui.read = Response.json({ outbound: [], roster_error: true });
  enter("draft");
  await idle();
  assert.match(dialog().textContent, /Could not check.*Nothing sent/);
  assert.equal(input().value, "draft");
  assert.equal(ui.posts.length, 0);
  ui.read = null;
  button("Send").click();
  await idle();
  assert.equal(ui.posts.length, 1);
});

test("a dashboard without access gets local setup help and no sender", async (t) => {
  const ui = setup(t);
  ui.read = Response.json({}, { status: 403 });
  ui.launch.click();
  await idle();
  assert.match(dialog().textContent, /Open Neura directly/);
  assert.equal(dialog().querySelector(".suggestion, textarea, .btn-primary"), null);
  assert.equal(ui.posts.length, 0);
});

test("recheck at Send pins pairing, name, grant and model; changes require starting over", async (t) => {
  const ui = setup(t);
  for (const change of [{ online: false }, { name: "renamed" }, { binding: "e".repeat(64) }, { grant: null },
    { grant: "e".repeat(32) }, { model: "qwen3-max" }]) {
    ui.rows = [peer()];
    await fromAccounts();
    ui.rows = [peer("b"), { ...peer(), ...change }];
    enter("private");
    await idle();
    assert.match(dialog().textContent, /changed/);
    assert.ok(button("Send").disabled);
    dialog().close();
  }
  assert.equal(ui.posts.length, 0);
});

test("bad dashboard token never repeats a POST; an edit while waiting for a new token cancels that send", async (t) => {
  const ui = setup(t);
  await fromAccounts();
  ui.replies.push(Response.json({ error: { code: "bad_ui_token" } }, { status: 403 }));
  enter("once");
  await idle();
  assert.equal(ui.posts.length, 1);
  assert.match(dialog().textContent, /Nothing sent.*Refresh the page/);
  assert.doesNotMatch(dialog().textContent, /may have received/);
  assert.equal(input().value, "once");
  const session = Promise.withResolvers();
  ui.session = session.promise;
  enter("before");
  await idle();
  input().value = "after";
  session.resolve(Response.json({ token: "new" }));
  await idle();
  assert.equal(ui.posts.length, 1);
  assert.equal(input().value, "after");
  assert.match(dialog().textContent, /changed/);
});

test("Stop and close abort actual requests; late responses cannot alter the active chat", async (t) => {
  const ui = setup(t);
  await fromAccounts();
  const pending = Promise.withResolvers();
  ui.read = pending.promise;
  enter("cancel");
  button("Stop").click();
  assert.ok(ui.reads.at(-1).signal.aborted);
  assert.equal(input().disabled, false);
  ui.read = null;
  const reply = Promise.withResolvers();
  ui.replies.push(reply.promise);
  enter("send");
  await idle();
  pending.resolve(Response.json({ outbound: [] }));
  await idle();
  assert.equal(ui.posts.length, 1);
  assert.match(dialog().textContent, /Waiting for Qwen/);
  dialog().close();
  assert.ok(ui.posts[0].signal.aborted);
  await fromAccounts();
  reply.resolve(Response.json({ text: "late" }));
  await idle();
  assert.doesNotMatch(dialog().textContent, /late/);
});

test("limits count UTF-8 and whole turns; invalid replies are never added to history", async (t) => {
  const ui = setup(t);
  await fromAccounts();
  enter("  ");
  enter("é".repeat(32769));
  await idle();
  assert.equal(ui.posts.length, 0);
  assert.match(dialog().textContent, /64 KiB/);
  ui.replies.push(Response.json({ text: ["no"] }));
  enter("bad");
  await idle();
  assert.match(dialog().textContent, /No reply/);
  enter("é".repeat(32768));
  await idle();
  assert.equal(ui.posts[1].body.messages.length, 1);
  assert.ok(button("Send").disabled);
  dialog().close();
  await fromAccounts();
  enter("é".repeat(32765)); // 65530 bytes + 5-byte reply
  await idle();
  enter("é");
  await idle();
  assert.match(dialog().textContent, /Shorten/);
  assert.equal(ui.posts.length, 3);
  dialog().close();
  await fromAccounts();
  for (let i = 0; i < 17; i++) {
    enter(String(i));
    await idle();
  }
  assert.equal(ui.posts.length, 19);
  assert.equal(ui.posts.at(-1).body.messages.length, 31);
  assert.match(dialog().textContent, /32 messages/);
});
