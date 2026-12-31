import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { createLocalInference } = await load("local_inference.js");
const idle = () => new Promise((resolve) => setImmediate(resolve));
const byId = (key) => document.getElementById(`local-${key}`);
const click = async (key) => { byId(key).click(); await idle(); };
const stamp = "a".repeat(64);
const revision = "e".repeat(40);
const tuning = { kv_k: "q8_0", kv_v: "q8_0", batch: 2048, ubatch: 512, threads: 4, threads_batch: 8 };
const settings = { mode: "managed", preset: "first", model: "", alias: "custom", engine: "llama", accelerator: "vulkan",
  context: 8192, max_tokens: 1024, temperature: 0.7, top_p: 0.95, concurrency: 1, profile: "auto", tuning: {},
  gpu_layers: -1, quant: "", vision: false, projector: "auto", model_file: "", revision: "", weights_id: "", runtime_id: "",
  tools: true, structured: false, autostart: false, auto_update: false, memory_override: false, timeout: 14400,
  prompt_timeout: 3600, first_token_timeout: 3600, queue_timeout: 0, idle_timeout: 300, download_timeout: 21600,
  install_timeout: 1800, load_timeout: 900, startup_timeout: 120, upgrade_timeout: 1800 };
const measured = { ...settings, tuning, context: 1048576, revision };
const url = "http://127.0.0.1:5678/v1";

function change(key, value) {
  const input = byId(key);
  const check = typeof value === "boolean";
  if (check) input.checked = value;
  else input.value = String(value);
  input.dispatchEvent(new Event(check || input.tagName === "SELECT" ? "change" : "input"));
}

function snapshot() {
  const presets = ["first", "second", "new", "custom"].map((id) => ({ id, name: id, description: id,
    models: { llama: `owner/${id}` }, quants: ["Q4_K_M"], quant: "Q4_K_M", memory_gb: {} }));
  const row = { id: "b".repeat(64), at: 1700000000, run_id: "f".repeat(32), objective: "optimize", model_index: 1,
    engine: "llama", accelerator: "vulkan", repo: "owner/first", revision, quant: "Q4_K_M", validated: true,
    baseline: true, stale: true, context: measured.context, settings: { ...measured, revision: "" },
    metrics: { quality_version: 1, quality_total: 4, quality_passed: 4, quality_checks: { math: true, json: true, order: true, recall: true },
      generation_tps: 22, verified_context: 1048000, context_prompt_tokens: 1048000, retained: true } };
  const tuning_schema = Object.fromEntries(Object.entries(tuning).map(([key, value]) => [key, { label: key, min: 1, max: 4096,
    type: typeof value === "number" ? "int" : "select", choices: typeof value === "number" ? [] : [value] }]));
  return { state: "stopped", active: 0, queued: 0, hardware: { available: ["llama"], runtimes: [] }, inventory: [],
    model_id: "local/first", engine: "llama", settings: { ...settings, url }, presets, model_configs: [settings], config_stamp: stamp,
    benchmark: { state: "idle", results: [row] }, samples: [], plan: { candidates: [{ engine: "llama", accelerator: "vulkan", eligible: true }],
      breakdown: {}, warnings: [], tuning_schema } };
}

async function setupTab(t, data = snapshot(), remote = false) {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  const panel = document.createElement("section");
  const peer = { id: "studio", name: "Studio", address: "https://192.168.0.2:1234", binding: "e".repeat(64),
    online: true, allow_management: true, snapshot: data };
  if (remote) {
    delete data.settings.url;
    globalThis.sessionStorage = { getItem: () => peer.id };
    t.after(() => { delete globalThis.sessionStorage; });
  }
  document.body.append(panel);
  const tab = createLocalInference(panel);
  const posts = [], replies = [];
  const result = { id: data.benchmark.results[0].id, config_stamp: stamp, settings: measured };
  t.mock.method(globalThis, "fetch", async (url, options) => {
    const path = url.slice("/ui/api".length);
    if (path === "/session") return Response.json({ token: "test" });
    if (path === "/local/devices") return Response.json({ devices: remote ? [peer] : [] });
    if (options.method === "POST") {
      const body = JSON.parse(options.body);
      if (path === "/local/device" && body.method === "GET") return Response.json(data);
      posts.push([path, body]);
      if (path === "/local/benchmark/draft") return replies.shift() ?? Response.json(result);
    }
    return Response.json(data);
  });
  t.after(() => { tab.hide(); panel.remove(); document.querySelector("dialog")?.close(); });
  tab.show();
  await idle();
  assert.equal(tab.unsaved(), false);
  const history = () => panel.querySelector(".lab-history").querySelector(".trial-load")?.querySelector("button");
  const setup = panel.querySelector(".local-setup");
  return { data, posts, tab, replies, result, setup, history };
}

test("a stale benchmark loads requested settings into Quick setup while stopped, separate from Preview and Save", async (t) => {
  const { posts, tab, setup, history, result, data } = await setupTab(t);
  history().click();
  await idle();
  assert.deepEqual(posts, [["/local/benchmark/draft", { id: result.id, config_stamp: stamp }]]);
  assert.ok(setup.contains(document.activeElement));
  assert.match(setup.textContent, /Stale benchmark.*requested settings.*not verified.*Validate.*q8_0.*Save changes separately/);
  assert.equal(byId("context").value, "1048576");
  assert.equal(byId("revision").value, revision);
  assert.equal(byId("autostart").checked, false);
  assert.ok(tab.unsaved() && history().disabled);
  await click("refresh");
  assert.equal(byId("size").value, "1048576");
  await click("plan");
  assert.deepEqual(posts[1], ["/local/plan", { settings: { ...measured, url } }]);
  for (const [key, value] of Object.entries(tuning)) assert.equal(byId(`tuning-${key}`).value, String(value));
  await click("save");
  assert.equal(posts.length, 2);
  data.settings = { ...measured, url };
  data.model_configs = [measured, settings];
  document.querySelector("dialog").querySelectorAll("button").find((node) => node.textContent === "Save setup").click();
  await idle();
  assert.deepEqual(posts[2], ["/local", { settings: data.settings, confirm: true, config_stamp: stamp }]);
  assert.equal(tab.unsaved(), false);
  change("preset-new", true);
  assert.equal(byId("context").value, "8192");
  change("preset-first", true);
  assert.match(setup.textContent, /Several configurations match/);
  assert.equal(byId("context").value, "8192");
  const pinned = byId("model-config").options.find((entry) => entry.textContent.includes(revision));
  change("model-config", pinned.value);
  await click("load-settings");
  assert.equal(byId("context").value, "1048576");
  assert.equal(tab.unsaved(), false);
  assert.equal(posts.length, 3);
});

test("model choices restore only unique presets; fresh models start clean; polls and other choices cannot overwrite edits", async (t) => {
  const data = snapshot();
  data.settings = { ...measured, url, memory_override: true, auto_update: true, autostart: true };
  const second = { ...settings, preset: "second", context: 32768, max_tokens: 2048, profile: "quality", tuning: { threads: 7 } };
  data.model_configs = [measured, second, { ...second, context: 2048 }, { ...second, model: "other/override" }];
  const { posts, setup } = await setupTab(t, data);
  assert.equal(byId("model-config").options.length, 4);
  change("preset-second", true);
  assert.equal(byId("context").value, "32768");
  await click("plan");
  assert.deepEqual(posts[0][1].settings, { ...second, url });
  change("preset-new", true);
  await click("plan");
  assert.deepEqual(posts[1][1].settings, { ...settings, url, preset: "new", engine: "auto", accelerator: "auto" });
  change("context", "23456");
  data.model_configs.unshift({ ...settings, preset: "new", context: 16384 });
  await click("refresh");
  change("preset-first", true);
  assert.ok(byId("preset-new").checked);
  assert.ok(byId("model-config").disabled && byId("load-settings").disabled);
  assert.match(setup.textContent, /Save or discard edits/);
  assert.equal(byId("context").value, "23456");
  await click("discard");
  assert.equal(byId("context").value, "1048576");
});

test("custom configurations distinguish alias and accelerator; reordering never retargets a pending choice", async (t) => {
  const data = snapshot();
  const custom = { ...settings, preset: "custom", model: "owner/special", alias: "solo", context: 4096 };
  data.model_configs = [custom, { ...custom, accelerator: "cpu" }, { ...custom, alias: "studio" }];
  const { posts } = await setupTab(t, data);
  const picker = byId("model-config");
  assert.equal(new Set(picker.options.map((option) => option.textContent)).size, 4);
  change("model-config", "0");
  data.model_configs.reverse();
  await click("refresh");
  assert.equal(picker.value, "2");
  await click("load-settings");
  await click("plan");
  assert.deepEqual(posts[0][1].settings, { ...custom, url });
  data.model_configs.pop();
  await click("refresh");
  assert.equal(picker.value, "");
  assert.ok(byId("load-settings").disabled);
  assert.equal(byId("alias").value, "solo");
});

test("Use model matches exact installed weights and runtime; missing pins block rather than silently falling back", async (t) => {
  const data = snapshot();
  const id = "c".repeat(32), runtime_id = "d".repeat(32);
  const files = { mode: "managed", preset: "custom", alias: "my-chat", engine: "llama", model: "owner/chat", revision,
    model_file: "chat.gguf", quant: "Q4_K_M", vision: false, projector: "auto", weights_id: id };
  const stored = { ...settings, ...files, context: 65536, runtime_id, install_timeout: 7200, download_timeout: 600, tuning: { batch: 512 } };
  data.model_configs = [{ ...stored, weights_id: "", context: 4096 }, stored];
  data.hardware.runtimes = [{ id: runtime_id, name: "llama.cpp", engine: "llama", source: "system", usable: true }];
  data.inventory = [{ id, complete: true, usable: true, source: "folder", engine: "llama", repo: files.model, settings: files }];
  const { posts, setup } = await setupTab(t, data);
  byId("inventory").querySelectorAll("button").find((node) => node.textContent === "Use model").click();
  assert.match(setup.textContent, /Local folder.*No model download/);
  assert.equal(byId("runtime_id").value, runtime_id);
  await click("plan");
  assert.deepEqual(posts[0][1].settings, { ...stored, url });
  data.inventory[0].settings = { ...files, revision: "a".repeat(40) };
  data.hardware.runtimes = [];
  await click("refresh");
  assert.ok(byId("save").disabled && byId("plan").disabled);
  assert.match(setup.textContent, /Selected files unavailable/);
  assert.equal(byId("runtime_id").value, runtime_id);
  assert.equal(byId("revision").value, revision);
});

test("a late draft response cannot replace an edit, a changed result or stamp, a busy server or a reopened tab", async (t) => {
  const { data, tab, history, replies, result } = await setupTab(t);
  for (const action of ["edit", "stamp", "row", "busy", "hide", "id", "response stamp", "wrong model", "wrong pin", "host"]) {
    const pending = Promise.withResolvers();
    replies.push(pending.promise);
    history().click();
    await idle();
    assert.equal(replies.length, 0, action);
    const response = { ...result };
    if (action === "edit") change("context", 4096);
    if (action === "stamp") data.config_stamp = "c".repeat(64);
    if (action === "row") data.benchmark.results[0].at++;
    if (action === "busy") data.active = 1;
    if (action === "hide") { tab.hide(); tab.show(); await idle(); }
    if (action === "id") response.id = "f".repeat(64);
    if (action === "response stamp") response.config_stamp = "e".repeat(64);
    if (action === "wrong model") response.settings = { ...measured, preset: "second" };
    if (action === "wrong pin") response.settings = { ...measured, revision: "" };
    if (action === "host") data.host_id = "replacement";
    await click("refresh");
    pending.resolve(Response.json(response));
    await idle();
    assert.equal(byId("context").value, action === "edit" ? "4096" : "8192", action);
    if (action === "edit") await click("discard");
    data.active = 0;
    data.config_stamp = stamp;
    await click("refresh");
  }
});

test("draft errors stay by the clicked trial and do not alter the draft", async (t) => {
  const { tab, history, replies } = await setupTab(t);
  replies.push(Response.json({ error: { message: "private error" } }, { status: 409 }));
  history().click();
  await idle();
  assert.match(history().parentNode.textContent, /Could not load settings/);
  assert.equal(tab.unsaved(), false);
  assert.ok(!history().disabled);
});

test("a peer cannot offer saved configurations or trial draft actions even if present in status", async (t) => {
  const { posts, history } = await setupTab(t, snapshot(), true);
  assert.ok(byId("model-config").closest(".local-configs").hidden);
  assert.ok(byId("external").hidden);
  assert.equal(history(), undefined);
  assert.deepEqual(posts, []);
});
