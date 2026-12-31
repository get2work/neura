import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { createLocalLab } = await load("local_lab.js");
const { fmtInt } = await load("dom.js");
const idle = () => new Promise((resolve) => setImmediate(resolve));
const dialog = () => document.querySelector("dialog");
const find = (node, text) => node.querySelectorAll("button").find((button) => button.textContent === text);
const answer = async (text) => { find(dialog(), text).click(); await idle(); };
const speed = "Find Maximum Performance";
const context = "Find Maximum Context";
const apply = "Apply recommendation";
const run = "Run benchmark";

function result(id, metrics) {
  return { id, objective: "generation", engine: "llama", accelerator: "cuda", version: "b123", context: 8192, quant: "Q4_K_M",
    repo: "owner/test", settings: { concurrency: 2, gpu_layers: -1 }, stale: false, validated: true, metrics };
}

function setup(t, remote = false) {
  const data = { device_id: "studio", settings: { mode: "managed", model: "owner/test", context: 4096, engine: "auto", accelerator: "auto" },
    hardware: { gpu: "Example GPU", vram_available_gb: 8 }, state: "ready", engine: "llama", accelerator: "cuda", version: "b123", verified: true,
    active: 0, queued: 0, can_restore: true, inventory: [], benchmark: { state: "idle", results: [] } };
  const calls = [];
  const owner = { dirty: false, reads: 0, send: async () => {}, drafts: [] };
  const { node, update } = createLocalLab({ refresh: () => owner.reads++, dirty: () => owner.dirty,
    remote, onUse: (item) => owner.drafts.push(item),
    post: async (path, body, options) => { calls.push([path, body]); return owner.send(path, options); } });
  document.body.append(node);
  t.after(() => { dialog()?.close(); document.body.focus(); node.remove(); });
  assert.ok(node.hidden);
  const show = () => update(structuredClone(data));
  show();
  return { node, show, update, data, owner, calls, button: (text) => find(node, text) };
}

test("host readings distinguish absent from zero, queued from active, configured from running and verified", (t) => {
  const { node, data, show, calls } = setup(t);
  assert.match(node.textContent, /RAM usedUnavailable/);
  assert.match(node.textContent, /No benchmarks recorded/);
  assert.match(node.textContent, /No downloaded models/);
  assert.match(node.textContent, /Verified contextNot measured/);
  data.telemetry = { ram_used_gb: 6, vram_used_gb: null, power_w: 37, temperature_c: 81, pressure: "warning", thermal: "critical",
    swap_used_gb: 0, cpu_percent: 0, gpu_percent: 67, battery_percent: 85 };
  data.active = 1;
  data.queued = 3;
  data.benchmark.verified_context = 3892;
  data.inventory = [{ engine: "llama", repo: "a/<img>", revision: "abcd", files: ["part1.gguf", "part2.gguf"], bytes: 2048,
    complete: false, quant: "Q4_K_M", projector: "f16" }];
  show();
  assert.match(node.textContent, /1 active · 3 queued/);
  assert.match(node.textContent, /Memory pressure: warningThermal: critical/);
  assert.deepEqual(node.querySelectorAll(".lab-readings dd").map((cell) => cell.textContent),
    ["6 GiB", "Unavailable", "0 GiB", "0%", "67%", "81 °C", "37 W", "85%"]);
  const settings = node.querySelectorAll(".kv dd");
  assert.equal(settings[0].textContent, `owner/test · Auto · Automatic accelerator · ${fmtInt(4096)} tokens`);
  assert.match(settings[1].textContent, /llama.cpp · b123 · CUDA · Inference verified/);
  assert.equal(settings[2].textContent, `${fmtInt(3892)} tokens`);
  assert.match(node.textContent, /a\/<img>Incomplete.*Q4_K_M.*abcd.*2 files.*2 KB.*Projector: f16/);
  assert.equal(node.querySelector("img"), null);
  data.state = "stopped";
  data.telemetry = data.inventory = data.benchmark = null;
  show();
  assert.doesNotMatch(node.textContent, /Inference verified|85%|abcd|undefined|NaN/);
  assert.deepEqual(calls, []);
});

test("comparison uses a shared scale, missing values stay missing, telemetry polls preserve focus and open details", (t) => {
  const { data, show, node } = setup(t);
  const first = result("one", { generation_tps: 40, prompt_tps: 89, throughput_tps: 30, cache_hit_rate: 0.25, ttft_ms: 12,
    prompt_tokens: 30, completion_tokens: 90, total_ms: 800, retained: true, peak_power_w: 112, tokens_per_watt: 0.34 });
  data.benchmark = { state: "complete", best_id: "one", results: [first, { ...result("old", { generation_tps: 80, cache_hit_rate: 0 }), stale: true }, result("gap", {})] };
  show();
  const history = node.querySelector(".lab-history");
  const scores = () => history.querySelectorAll(".lab-score strong").map((cell) => cell.textContent);
  assert.deepEqual(scores(), ["40 tok/s", "80 tok/s", "Unavailable"]);
  assert.deepEqual(history.querySelectorAll("meter").map((meter) => [meter.value, meter.getAttribute("max")]), [[40, "80"], [80, "80"]]);
  const details = node.querySelector(".lab-trial details");
  assert.match(details.textContent, /Prompt: 89 tok\/s.*Throughput: 30 tok\/s.*First token: 12 ms.*Cache hit rate: 25%.*Peak power: 112 W.*Retained: Yes/);
  assert.match(history.textContent, /Recommended.*Stale.*Compare only/);
  assert.equal(node.querySelector("[style]"), null);
  details.open = true;
  details.querySelector("summary").focus();
  data.telemetry = { cpu_percent: 14 };
  show();
  assert.equal(document.activeElement, details.querySelector("summary"));
  first.metrics.peak_cpu_percent = 0;
  show();
  const updated = history.querySelector('details[data-id="one"]');
  assert.equal(document.activeElement, updated.querySelector("summary"));
  assert.ok(updated.open);
  assert.match(updated.textContent, /Peak CPU: 0%/);
  const compare = node.querySelectorAll("select").find((item) => item.getAttribute("aria-label") === "Compare benchmark results by");
  compare.value = "cache_hit_rate";
  compare.dispatchEvent(new Event("change"));
  assert.deepEqual(scores(), ["25%", "0%", "Unavailable"]);
  assert.equal(node.querySelector(".lab-trial details").open, true);
  data.device_id = "other";
  data.benchmark.results = [result("two", { generation_tps: 9 })];
  show();
  assert.equal(compare.value, "generation_tps");
  assert.deepEqual(scores(), ["9 tok/s"]);
  assert.doesNotMatch(node.textContent, /25%|Recommended for/);
});

test("explicit hardware detection and separately confirmed restart, restore and download use the parent transport", async (t) => {
  const { data, show, button, calls, owner } = setup(t);
  button("Detect hardware").click();
  await idle();
  assert.deepEqual(calls, [["/local/detect", {}]]);
  for (const [control, action, yes, notice] of [["Restart server", "restart", "Restart server", /Stop.*start.*download/],
    ["Restore last setup", "restore", "Restore setup", /last working setup/], ["Download weights", "download", "Download files", /stay stopped.*tens of GB/]]) {
    show();
    button(control).click();
    assert.match(dialog().textContent, notice);
    assert.equal(document.activeElement.textContent, "Cancel");
    const before = calls.length;
    await answer("Cancel");
    assert.equal(calls.length, before);
    button(control).click();
    await answer(yes);
    assert.deepEqual(calls.at(-1), [`/local/${action}`, { confirm: true }]);
    assert.equal(owner.reads, calls.length);
  }
  data.can_restore = false;
  show();
  assert.ok(button("Restore last setup").disabled);
});

test("only reviewed lab actions carry the saved setup stamp, including extended trials", async (t) => {
  const { data, show, button, calls } = setup(t);
  data.benchmark = { state: "complete", best_id: "first", results: [result("first", {})] };
  const stamp = data.config_stamp = "a".repeat(64);
  show();
  button("Detect hardware").click();
  await idle();
  assert.deepEqual(calls, [["/local/detect", {}]]);
  for (const [control, action, yes, extra] of [["Restart server", "restart", "Restart server"],
    ["Restore last setup", "restore", "Restore setup"], ["Download weights", "download", "Download files"],
    [context, "benchmark", run, { objective: "context", extended: true }], [apply, "benchmark/apply", "Apply settings", { id: "first" }]]) {
    show();
    button(control).click();
    await answer(yes);
    if (control === context) await answer("Run extended trial");
    assert.deepEqual(calls.at(-1), [`/local/${action}`, { confirm: true, config_stamp: stamp, ...extra }]);
  }
  data.benchmark.state = "running";
  show();
  button("Cancel benchmark").click();
  await idle();
  assert.deepEqual(calls.at(-1), ["/local/benchmark/cancel", {}]);
});

test("a new stamp alone revokes pending consent and conflicts request fresh status without replay", async (t) => {
  const { data, show, button, calls, owner, node } = setup(t);
  data.config_stamp = "a".repeat(64);
  show();
  button(context).click();
  await answer(run);
  data.config_stamp = "b".repeat(64);
  show();
  await answer("Run extended trial");
  assert.deepEqual(calls, []);
  owner.send = async () => { throw Object.assign(Error("Setup changed. Review again."), { status: 409 }); };
  button("Restart server").click();
  await answer("Restart server");
  assert.deepEqual(calls, [["/local/restart", { confirm: true, config_stamp: data.config_stamp }]]);
  assert.match(node.textContent, /Setup changed/);
  assert.equal(owner.reads, 1);
});

test("all objectives send only after consent; context and sustained require a second confirmation", async (t) => {
  const { node, show, button, calls } = setup(t);
  const select = node.querySelectorAll("select").find((item) => item.getAttribute("aria-label") === "Benchmark objective");
  assert.deepEqual(select.options.map((option) => option.value), ["generation", "prompt", "throughput", "quality", "model", "context", "sustained", "power", "mcp"]);
  for (const { value } of select.options.filter((option) => option.value !== "mcp")) {
    show();
    select.value = value;
    const extended = ["context", "sustained"].includes(value);
    const before = calls.length;
    button(run).click();
    assert.match(dialog().textContent, /Synthetic prompts.*restart.*not applied automatically/);
    await answer(run);
    if (extended) {
      assert.match(dialog().textContent, /extended trial.*memory and power/);
      await answer("Cancel");
      assert.equal(calls.length, before);
      button(run).click();
      await answer(run);
      assert.equal(calls.length, before);
      await answer("Run extended trial");
    }
    assert.deepEqual(calls.at(-1), ["/local/benchmark", { confirm: true, objective: value, extended }]);
  }
  show();
  button(speed).click();
  await answer(run);
  assert.equal(calls.at(-1)[1].objective, "generation");
  show();
  button(context).click();
  await answer(run);
  await answer("Run extended trial");
  assert.deepEqual(calls.at(-1)[1], { confirm: true, objective: "context", extended: true });
});

test("only verified, idle managed servers can benchmark; running trials stay cancellable during worker changes", async (t) => {
  const { data, button, show, calls, node, owner } = setup(t);
  for (const state of ["external", "off", "starting", "stopping", "stopped", "error"]) {
    data.state = state;
    show();
    assert.ok(button(speed).disabled);
  }
  data.state = "ready";
  for (const [object, field, value] of [[data.settings, "mode", "external"], [data, "verified", false], [data, "active", 1],
    [data, "queued", 2], [owner, "dirty", true], [data.benchmark, "state", "unavailable"]]) {
    const saved = object[field];
    object[field] = value;
    show();
    assert.ok([speed, context, run].every((name) => button(name).disabled));
    object[field] = saved;
  }
  data.state = "stopped";
  data.benchmark = { state: "running", busy: true, objective: "context", progress: { index: 2, total: 4, context: 8192, message: "Checking retention" } };
  show();
  assert.match(node.textContent, /Trial 2 of 4.*Checking retention/);
  assert.ok(button("Restore last setup").disabled);
  button("Cancel benchmark").click();
  await idle();
  assert.deepEqual(calls, [["/local/benchmark/cancel", {}]]);
  data.benchmark.state = "cancelling";
  show();
  assert.ok(button("Cancel benchmark").disabled);
  data.benchmark = { state: "error", message: "Memory pressure too high." };
  show();
  assert.match(node.querySelector(".inline-error").textContent, /Memory pressure too high/);
});

test("Preinstalled remote setups block changes and trials, not cancellation or local control", async (t) => {
  const { data, show, button, calls } = setup(t, true);
  data.benchmark = { state: "complete", best_id: "one", results: [result("one", {})] };
  for (const key of ["weights_id", "runtime_id"]) {
    data.settings[key] = "a".repeat(32);
    show();
    for (const text of ["Restart server", "Restore last setup", "Download weights", speed, context, run, apply]) {
      assert.ok(button(text).disabled, text);
      button(text).dispatchEvent(new Event("click"));
      assert.equal(dialog(), null);
    }
    delete data.settings[key];
    show();
    assert.equal(button(run).disabled, false);
  }
  data.settings.runtime_id = "b".repeat(32);
  data.benchmark = { state: "running", busy: true };
  show();
  button("Cancel benchmark").click();
  await idle();
  assert.deepEqual(calls, [["/local/benchmark/cancel", {}]]);
  const local = setup(t);
  local.data.settings.weights_id = "a".repeat(32);
  local.show();
  assert.equal(local.button(run).disabled, false);
  assert.equal(local.button("Restart server").disabled, false);
});

test("apply uses exactly the fresh recommended ID and rejects a replaced, stale or unvalidated trial", async (t) => {
  const { data, show, button, calls } = setup(t);
  const first = result("first", { generation_tps: 17 });
  const second = result("second", { generation_tps: 25 });
  data.benchmark = { state: "complete", best_id: first.id, results: [first, second] };
  show();
  button(apply).click();
  assert.match(dialog().textContent, /restart offline.*Q4_K_M.*Concurrency: 2.*startup checks/);
  data.benchmark.best_id = second.id;
  show();
  await answer("Apply settings");
  assert.deepEqual(calls, []);
  second.stale = true;
  show();
  assert.ok(button(apply).disabled);
  second.stale = second.validated = false;
  show();
  assert.ok(button(apply).disabled);
  second.validated = true;
  show();
  button(apply).click();
  data.hardware.vram_available_gb -= 1;
  show();
  await answer("Apply settings");
  assert.deepEqual(calls, [["/local/benchmark/apply", { confirm: true, id: "second" }]]);
});

test("settings, device and worker changes revoke consent, including between extended confirmation steps", async (t) => {
  const { data, show, update, button, owner, calls } = setup(t);
  for (const change of [() => { data.settings.context *= 2; }, () => { data.hardware.gpu = "Another GPU"; },
    () => { data.revision = "revision-2"; }, () => { data.device_id = "alternate"; }, () => update(null)]) {
    button(context).click();
    await answer(run);
    change();
    show();
    await answer("Run extended trial");
    assert.deepEqual(calls, []);
  }
  button("Restart server").click();
  owner.dirty = true;
  await answer("Restart server");
  button("Detect hardware").click();
  assert.deepEqual(calls, []);
  assert.equal(dialog(), null);
});

test("failed posts report errors, suppress duplicates, refresh once and never overwrite a new host", async (t) => {
  const { data, show, node, button, calls, owner } = setup(t);
  let reject;
  owner.send = () => new Promise((_, fail) => { reject = fail; });
  button("Detect hardware").click();
  button("Detect hardware").click();
  assert.ok(button(speed).disabled);
  assert.equal(calls.length, 1);
  reject(new Error("Host not reachable"));
  await idle();
  assert.match(node.textContent, /Host not reachable/);
  assert.equal(owner.reads, 1);
  button("Detect hardware").click();
  data.device_id = "another";
  show();
  reject(new Error("Late error"));
  await idle();
  assert.doesNotMatch(node.textContent, /Host not reachable|Late error|Sending request/);
  assert.equal(button(speed).disabled, false);
});

test("Local tab rechecks an approved restore after waiting for a session and refreshes host readings after detection", async (t) => {
  const { createLocalInference } = await load("local_inference.js");
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  const panel = document.createElement("section");
  document.body.append(panel);
  const tab = createLocalInference(panel);
  t.after(() => { tab.hide(); panel.remove(); dialog()?.close(); });
  const data = { settings: { mode: "off", preset: "custom", profile: "auto", tuning: {} }, state: "off", can_restore: true,
    hardware: {}, presets: [{ id: "custom", name: "Custom" }], telemetry: { battery_percent: 51 } };
  const posts = [];
  let release;
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (url === "/ui/api/session") return new Promise((resolve) => { release = () => resolve(Response.json({ token: "test" })); });
    if (url === "/ui/api/local/devices") return Response.json({ devices: [] });
    if (options.method === "POST") {
      posts.push([url, JSON.parse(options.body), options.headers["X-QP-Token"]]);
      data.telemetry.battery_percent = 49;
    }
    return Response.json(data);
  });
  tab.show();
  await idle();
  const lab = panel.querySelector(".local-lab");
  assert.match(lab.textContent, /Battery51%/);
  find(lab, "Restore last setup").click();
  await answer("Restore setup");
  data.can_restore = false;
  panel.querySelector("#local-refresh").click();
  await idle();
  assert.ok(find(lab, "Restore last setup").hidden);
  release();
  await idle();
  assert.deepEqual(posts, [], "the restore offer expired while the dashboard was getting its session");
  find(lab, "Detect hardware").click();
  await idle();
  assert.deepEqual(posts, [["/ui/api/local/detect", {}, "test"]]);
  assert.match(lab.textContent, /Battery49%/);
});

test("whole Mac and server memory are distinct, optional counters and idle controls are folded", (t) => {
  const { node, data, show, button } = setup(t);
  data.settings.mode = data.state = "off";
  data.hardware = { platform: "Darwin", unified: true, ram_gb: 64, ram_available_gb: 11 };
  data.telemetry = { ram_used_gb: 18.94, ram_available_gb: 45.06, neura_rss_mb: 101, swap_used_gb: 0, pressure: "normal" };
  data.assistant = { state: "ready", version: "v4.1", model: "owner/repair" };
  show();
  const summary = node.querySelector(".lab-memory");
  assert.match(summary.textContent, /Whole Mac.*18.94 GiB.*64 GiB.*45.06 GiB available.*Neura server.*101 MiB/);
  assert.doesNotMatch(summary.textContent, /11 GiB|VRAM|Unavailable/);
  assert.match(node.textContent, /unified memory/i);
  assert.match(node.textContent, /Repair helper.*ready.*v4.1.*owner\/repair/);
  assert.doesNotMatch(node.textContent, /ConfiguredOff/);
  const sensors = node.querySelector(".lab-readings").closest("details");
  assert.equal(sensors.open, false);
  assert.match(sensors.textContent, /Swap used0 GiB/);
  assert.match(sensors.querySelector("[title]").title, /memory|RAM/);
  const bench = button(run).closest("details");
  assert.equal(bench.open, false);
  sensors.open = true;
  data.telemetry.neura_rss_mb = data.telemetry.ram_available_gb = null;
  data.assistant = null;
  data.benchmark.state = "running";
  show();
  assert.ok(sensors.open && bench.open);
  assert.doesNotMatch(summary.textContent, /101 MiB|GiB available/);
  assert.doesNotMatch(node.textContent, /owner\/repair/);
});

function cachedModel() {
  const item = { id: "a".repeat(32), source: "huggingface", repo: "owner/example", revision: "abc123", engine: "mlx",
    files: ["model.safetensors"], bytes: 4096, complete: true, usable: true, removable: true, settings: { model: "owner/example" } };
  const preview = { id: item.id, source: item.source, repo: item.repo, revision: item.revision,
    scope: "Entire Hugging Face repository, including all revisions shared with other apps. Move to Neura-Recovery-example in Trash. Space is not freed until you permanently delete the recovery folder.",
    files: 12, bytes: 8192, offer: "b".repeat(32) };
  return { item, preview };
}

function downloaded(t, remote) {
  const view = setup(t, remote);
  const { item, preview } = cachedModel();
  Object.assign(view.data, { inventory: [item], can_remove: true, state: "stopped" });
  view.show();
  view.owner.send = async () => preview;
  return { ...view, item, preview };
}

test("Use model fills a draft only and refuses a changed or busy selection", (t) => {
  const { node, data, owner, calls, item, button, show } = downloaded(t);
  const inventory = node.querySelector("#local-inventory");
  assert.match(inventory.textContent, /Hugging Face.*draft|draft.*Hugging Face/);
  const use = button("Use model");
  assert.equal(use.closest("details"), null);
  use.click();
  assert.deepEqual(owner.drafts, [item]);
  for (const [object, key, value] of [[owner, "dirty", true], [data, "queued", 1], [data, "active", 1],
    [data, "state", "starting"], [data.benchmark, "busy", true]]) {
    const before = object[key];
    object[key] = value;
    show();
    assert.ok(button("Use model").disabled && button("Remove model").disabled);
    object[key] = before;
  }
  item.usable = false;
  item.source = "folder";
  item.reason = "Unsupported format";
  show();
  assert.match(inventory.textContent, /Unsupported format/);
  use.dispatchEvent(new Event("click"));
  assert.ok(!button("Use model") || button("Use model").disabled);
  assert.ok(!button("Remove model") || button("Remove model").disabled);
  assert.equal(owner.drafts.length, 1);
  assert.deepEqual(calls, []);
});

test("the same repository in different caches has distinct rows, actions and removal review", async (t) => {
  const { data, item, show, node, calls, preview } = downloaded(t);
  item.location = "HF_HOME";
  data.inventory.push({ ...item, id: "c".repeat(32), location: "Default Hub cache" });
  data.config_stamp = "d".repeat(64);
  show();
  const rows = node.querySelectorAll(".lab-model");
  for (const [index, row] of rows.entries()) {
    const { location } = data.inventory[index];
    assert.ok(row.textContent.includes(location));
    for (const control of row.querySelectorAll("button")) assert.ok(control.getAttribute("aria-label").includes(location));
  }
  find(rows[0], "Remove model").click();
  await idle();
  assert.match(dialog().textContent, /HF_HOME/);
  assert.doesNotMatch(dialog().textContent, /Default Hub cache/);
  await answer("Confirm removal");
  assert.deepEqual(calls, [["/local/remove/preview", { id: item.id }], ["/local/remove", { id: item.id, offer: preview.offer, confirm: true }]]);
});

test("removal reviews the whole cache, defaults to cancel and posts a single confirmed offer", async (t) => {
  const { data, button, owner, calls, item, preview, show, node } = downloaded(t);
  const { id } = item;
  owner.send = async (path, options) => {
    assert.equal(options.retryToken, false);
    assert.equal(options.shouldSend(), true);
    return preview;
  };
  button("Remove model").click();
  button("Remove model").click();
  await idle();
  assert.deepEqual(calls, [["/local/remove/preview", { id }]]);
  assert.equal(document.activeElement.textContent, "Cancel");
  assert.match(dialog().textContent, /owner\/example.*abc123/);
  assert.match(dialog().textContent, /12 files.*8 KB/);
  assert.match(dialog().textContent, /all (cached )?(versions|revisions).*other apps/i);
  assert.ok(dialog().textContent.includes(preview.scope));
  assert.ok(!dialog().textContent.includes(preview.offer));
  await answer("Cancel");
  assert.equal(calls.length, 1);
  button("Remove model").click();
  await idle();
  data.telemetry = { cpu_percent: 37 };
  show();
  const yes = find(dialog(), "Confirm removal");
  yes.click();
  yes.click();
  await idle();
  assert.deepEqual(calls.slice(1), [["/local/remove/preview", { id }], ["/local/remove", { id, offer: preview.offer, confirm: true }]]);
  assert.equal(owner.reads, 1);
  assert.ok(button("Remove model").disabled);
  data.inventory = [];
  show();
  assert.doesNotMatch(node.textContent, /owner\/example/);
});

test("removal requires local authorization and stopped workers, including the repair helper", (t) => {
  for (const remote of [false, true]) {
    const { data, show, button, calls } = downloaded(t, remote);
    for (const [can_remove, state, helper] of [[undefined, "off", "off"], [false, "stopped", "off"], [true, "ready", "off"], [true, "off", "ready"],
      [true, "off", "starting"], [true, "stopped", "busy"], [remote, "off", "off"]]) {
      Object.assign(data, { can_remove, state, assistant: { state: helper } });
      show();
      assert.ok(button("Remove model").disabled);
      button("Remove model").dispatchEvent(new Event("click"));
    }
    assert.deepEqual(calls, []);
  }
});

test("only a known helper's own repository is protected; unknown or external assistance protects all", async (t) => {
  const { data, item, calls, show, button, node } = downloaded(t);
  data.assistant = { state: "ready", model: "helper/Repair" };
  data.inventory.push({ ...item, id: "c".repeat(32), repo: "Helper/repair" });
  show();
  const [other, helper] = node.querySelectorAll("button").filter((b) => b.textContent === "Remove model");
  assert.ok(helper.disabled);
  assert.match(helper.title, /Settings → Models & answers → Local assistance/);
  assert.equal(other.disabled, false);
  helper.dispatchEvent(new Event("click"));
  button("Remove model").click();
  await idle();
  assert.deepEqual(calls, [["/local/remove/preview", { id: item.id }]]);
  data.assistant.model = item.repo.toUpperCase();
  show();
  await answer("Confirm removal");
  assert.ok(other.disabled && !helper.disabled);
  for (const assistant of [{ state: "ready", model: "External model" }, { state: "busy", model: "" },
    { state: "ready", mode: "external", model: "other/name" }]) {
    data.assistant = assistant;
    show();
    assert.ok(other.disabled && helper.disabled);
  }
  assert.equal(calls.length, 1);
});

test("removing the selected chat model requires choosing other weights or saving Off first", (t) => {
  const { data, item, show, button } = downloaded(t);
  const remove = () => button("Remove model");
  data.settings.model = item.repo.toUpperCase();
  show();
  assert.ok(remove().disabled);
  assert.match(remove().title, /Off/);
  data.settings.model = "";
  data.settings.preset = "example";
  data.presets = [{ id: "example", models: { mlx: item.repo, llama: "other/gguf" } }];
  show();
  assert.ok(remove().disabled);
  data.settings.engine = "llama";
  show();
  assert.equal(remove().disabled, false);
  data.settings.weights_id = item.id;
  show();
  assert.ok(remove().disabled);
});

test("server-side helper conflicts preserve the reason and point to the setting", async (t) => {
  const { owner, button, node, calls } = downloaded(t);
  owner.send = async () => { throw Object.assign(new Error("Turn off the assistant first."), { code: "local_busy" }); };
  button("Remove model").click();
  await idle();
  assert.match(node.textContent, /Turn off the assistant first.*Settings → Models & answers → Local assistance/);
  assert.equal(dialog(), null);
  assert.equal(calls.length, 1);
});

test("removal rejects stale previews, selection changes and revoked consent during the session wait", async (t) => {
  const { item, button, owner, data, preview, calls, show, node } = downloaded(t);
  const remove = async () => { button("Remove model").click(); await idle(); };
  owner.send = async () => ({ ...preview, repo: "different/model" });
  await remove();
  assert.equal(dialog(), null);
  owner.send = async () => preview;
  for (const change of [() => { data.can_remove = false; }, () => { data.assistant = { state: "ready" }; },
    () => { data.device_id = "replacement"; }, () => { item.bytes++; }]) {
    await remove();
    change();
    show();
    await answer("Confirm removal");
    data.can_remove = true;
    data.assistant = null;
    show();
  }
  assert.ok(calls.every(([path]) => path === "/local/remove/preview"));
  let check;
  owner.send = async (path, options) => {
    if (path.endsWith("/preview")) return preview;
    check = options.shouldSend;
    owner.dirty = true;
    if (check()) throw Error("Sent after edit");
  };
  await remove();
  await answer("Confirm removal");
  assert.equal(check(), false);
  assert.doesNotMatch(node.textContent, /Sent after edit|Model removed/);
});

test("peer inventory points to the host dashboard instead of offering unsupported selection or removal", (t) => {
  const { item, show, button, node, calls, owner } = downloaded(t, true);
  delete item.removable;
  for (const source of ["huggingface", "folder", "managed"]) {
    item.source = source;
    show();
    button("Use model").click();
    assert.match(node.querySelector("#local-inventory").textContent, /dashboard on the host/);
  }
  assert.deepEqual(owner.drafts, []);
  assert.deepEqual(calls, []);
});

test("chat disabled allows local removal; recovery location and errors come from the server without retries", async (t) => {
  const { data, item, preview, show, button, node, owner, calls } = downloaded(t);
  data.state = data.settings.mode = "off";
  data.assistant = { state: "off" };
  preview.source = item.source = "managed";
  preview.scope = "Selected model and download record. Move to Neura-Recovery-test in the mlx weights cache. To undo, restore from the recovery folder.";
  show();
  owner.send = async (path) => {
    if (path.endsWith("/preview")) return preview;
    throw Error("Cache changed. Review again.");
  };
  button("Remove model").click();
  await idle();
  assert.ok(dialog().textContent.includes(preview.scope));
  assert.doesNotMatch(dialog().textContent, /Trash|all revisions/);
  await answer("Confirm removal");
  assert.match(node.textContent, /Cache changed/);
  assert.equal(owner.reads, 1);
  assert.equal(calls.length, 2);
});

test("Local tab from Off: jump, draft, discard and authenticated removal without an expired token retry", async (t) => {
  const { createLocalInference } = await load("local_inference.js");
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  const { item, preview } = cachedModel();
  Object.assign(item.settings, { mode: "managed", engine: "mlx", alias: "example", weights_id: item.id, preset: "custom",
    revision: item.revision, model_file: "", quant: "", vision: false, projector: "auto" });
  const data = { settings: { mode: "off", preset: "custom", profile: "auto", tuning: {}, engine: "auto", weights_id: "" },
    state: "off", can_remove: true, hardware: {}, inventory: [item],
    presets: [{ id: "custom", name: "Custom", quants: [], models: {}, memory_gb: {} }] };
  const panel = document.createElement("section");
  document.body.append(panel);
  const tab = createLocalInference(panel);
  t.after(() => { tab.hide(); panel.remove(); dialog()?.close(); });
  const posts = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (url === "/ui/api/session") return Response.json({ token: "test" });
    if (url === "/ui/api/local/devices") return Response.json({ devices: [] });
    if (options.method === "GET") return Response.json(data);
    posts.push([url, JSON.parse(options.body), options.headers["X-QP-Token"]]);
    if (url.endsWith("/preview")) return Response.json(preview);
    return Response.json({ error: { code: "bad_ui_token", message: "Session expired" } }, { status: 403 });
  });
  tab.show();
  await idle();
  const lab = panel.querySelector(".local-lab");
  panel.querySelector("#local-inventory-jump").click();
  assert.equal(document.activeElement, lab.querySelector("#local-inventory"));
  find(lab, "Use model").click();
  assert.ok(tab.unsaved());
  assert.equal(panel.querySelector("#local-engine").value, "mlx");
  assert.ok(find(lab, "Remove model").disabled);
  assert.deepEqual(posts, []);
  panel.querySelector("#local-discard").click();
  assert.equal(tab.unsaved(), false);
  find(lab, "Remove model").click();
  await idle();
  await answer("Confirm removal");
  assert.deepEqual(posts, [["/ui/api/local/remove/preview", { id: item.id }, "test"],
    ["/ui/api/local/remove", { id: item.id, offer: preview.offer, confirm: true }, "test"]]);
  assert.match(lab.textContent, /Session expired/);
});
