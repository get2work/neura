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
const optimize = "Optimize for context";
const run = "Run benchmark";
const confirm = "Run extended trial";
const stamp = "a".repeat(64);

function snapshot() {
  return { settings: { mode: "managed", model: "owner/test", preset: "custom", context: 8192, max_tokens: 1024,
    engine: "llama", accelerator: "cuda", tuning: {}, concurrency: 1, gpu_layers: -1, memory_override: false },
    device_id: "studio", state: "ready", verified: true, engine: "llama", accelerator: "cuda", active: 0, queued: 0,
    hardware: { gpu: "Example GPU" }, config_stamp: stamp, version: "v1", inventory: [], plan: { context: { native: 131072 } },
    benchmark: { state: "idle", results: [] } };
}

function change(input, value) {
  if (input.type === "checkbox") input.checked = value;
  else input.value = String(value);
  input.dispatchEvent(new Event(input.type === "checkbox" ? "change" : "input", { bubbles: true }));
}

function setup(t, remote = false, data = snapshot()) {
  const posts = [];
  const owner = { dirty: false, refreshes: 0 };
  const { node, update } = createLocalLab({ dirty: () => owner.dirty, refresh: () => owner.refreshes++, remote,
    withTarget: (text) => remote ? `Target: Studio. ${text}` : text,
    post: async (path, body, options) => {
      assert.equal(options.retryToken, false);
      if (owner.pending) await owner.pending;
      if (options.shouldSend()) posts.push([path, body]);
    } });
  document.body.append(node);
  t.after(() => { dialog()?.close(); document.body.focus(); node.remove(); });
  const show = () => update(structuredClone(data));
  show();
  return { data, owner, posts, show, node, start: find(node, optimize), apply: find(node, "Apply recommendation"),
    input: node.querySelector("#local-target_context"), slider: node.querySelector("#local-target_context-slider"),
    fit: node.querySelector("#local-find_fit") };
}

test("Target context pairs exact values with a slider without snapping numbers or rewriting setup", async (t) => {
  const { node, input, slider, start, data, show, posts } = setup(t);
  assert.equal(input.value, "8192");
  assert.equal(input.type, "number");
  assert.equal(slider.type, "range");
  assert.match(node.querySelector("#local-target_context-tip").textContent, /Recommended:.*Auto/);
  change(slider, 1);
  assert.equal(input.value, "1024");
  change(input, 17385);
  data.telemetry = { cpu_percent: 25 };
  show();
  assert.equal(slider.getAttribute("aria-valuetext"), "17385");
  start.click();
  assert.equal(document.activeElement.textContent, "Cancel");
  assert.ok(dialog().textContent.includes(fmtInt(17385)));
  assert.match(dialog().textContent, /owner\/test.*Example GPU.*exact window.*1 to 6.*offline.*retention.*correctness.*median.*3 short.*restores/);
  await answer(run);
  assert.match(dialog().textContent, /memory and power.*Keep Neura running/);
  await answer("Cancel");
  assert.deepEqual(posts, []);
  start.click();
  await answer(run);
  await answer(confirm);
  assert.deepEqual(posts, [["/local/benchmark", { objective: "optimize", target_context: 17385, extended: true, confirm: true, config_stamp: stamp }]]);
  assert.equal(data.settings.context, 8192);
  Object.assign(data, { state: "stopped", verified: false, version: null, effective: {} });
  data.benchmark = { state: "running", busy: true, objective: "optimize", target_context: 17385,
    progress: { phase: "optimize", index: 2, total: 4, context: 17385, model: "owner/test", model_index: 1, model_total: 2,
      settings: { tuning: { threads: 8 } }, message: "Checking retention" } };
  show();
  assert.match(node.textContent, /Model 1 of 2.*owner\/test.*Trial 2 of 4.*threads: 8.*Checking retention/);
  assert.ok(input.disabled && slider.disabled && start.disabled);
  assert.equal(input.value, "17385");
  find(node, "Cancel benchmark").click();
  await idle();
  assert.deepEqual(posts.at(-1), ["/local/benchmark/cancel", {}]);
  Object.assign(data, { state: "ready", verified: true, version: "v1", benchmark: { state: "cancelled" } });
  show();
  assert.equal(input.value, "17385");
  data.device_id = "other";
  show();
  assert.equal(input.value, "8192");
});

test("Reject invalid targets and opt in explicitly to searching below a model limit", async (t) => {
  const { data, input, fit, show, start, posts, node } = setup(t);
  for (const value of ["", -1, 511, 1023, 1050.5, 131073, 1048577]) {
    change(input, value);
    assert.equal(input.value, String(value));
    assert.equal(input.getAttribute("aria-invalid"), "true");
    assert.ok(start.disabled);
    start.dispatchEvent(new Event("click"));
    assert.equal(dialog(), null);
  }
  change(input, 1000000);
  assert.match(node.textContent, /model maximum.*Find a fit/);
  change(fit, true);
  assert.equal(start.disabled, false);
  change(input, 1048577);
  assert.ok(start.disabled);
  change(input, 1048576);
  start.click();
  assert.match(dialog().textContent, /limited search.*smaller windows.*not a guaranteed maximum/);
  await answer(run);
  await answer(confirm);
  assert.deepEqual(posts, [["/local/benchmark", { objective: "optimize", target_context: 1048576, find_fit: true, extended: true, confirm: true, config_stamp: stamp }]]);
  data.settings.max_tokens = 512;
  data.plan.context.native = null;
  show();
  assert.equal(fit.checked, false);
  for (const n of [512, 1048576]) {
    change(input, n);
    assert.equal(start.disabled, false);
  }
});

test("Optimization needs a stamped, clean, verified, idle setup without an override or pinned remote", (t) => {
  const { data, owner, start, show, node } = setup(t, true);
  for (const [object, key, value] of [[data, "config_stamp", undefined], [data, "verified", false], [data, "active", 1], [data, "queued", 2],
    [owner, "dirty", true], [data.benchmark, "busy", true], [data.benchmark, "state", "unavailable"], [data.settings, "mode", "external"],
    [data.settings, "runtime_id", "a".repeat(32)], [data.settings, "weights_id", "b".repeat(32)], [data.settings, "memory_override", true]]) {
    const before = object[key];
    object[key] = value;
    show();
    assert.ok(start.disabled, key);
    start.dispatchEvent(new Event("click"));
    assert.equal(dialog(), null);
    if (key === "memory_override") assert.match(node.textContent, /Turn off memory override/);
    object[key] = before;
  }
  show();
  assert.equal(start.disabled, false);
});

test("Changing target, fit or setup invalidates consent, including during a session wait", async (t) => {
  const { data, owner, start, input, fit, show, posts } = setup(t);
  for (const edit of [() => { change(input, 5120); change(input, 8192); }, () => change(fit, true),
    () => { data.config_stamp = "d".repeat(64); show(); }]) {
    start.click();
    await answer(run);
    edit();
    await answer(confirm);
  }
  let release;
  owner.pending = new Promise((resolve) => { release = resolve; });
  start.click();
  await answer(run);
  await answer(confirm);
  input.value = "4096";
  release();
  await idle();
  assert.deepEqual(posts, []);
  assert.equal(owner.refreshes, 1);
});

function completedSearch() {
  const winner = { id: "win", objective: "optimize", repo: "owner/test", validated: true, stale: false, engine: "llama", accelerator: "cuda",
    run_id: "e".repeat(32), model_index: 1, find_fit: true, target_context: 1000000, context: 65536,
    settings: { context: 65536, gpu_layers: 18, concurrency: 1, tuning: { batch: 512, ubatch: 128, flash_attention: "on" } },
    metrics: { retained: true, verified_context: 65408, generation_tps: 32.5, quality_version: 1, quality_passed: 4, quality_total: 4,
      quality_checks: { math: true, order: true, json: true, recall: true } } };
  const baseline = { ...winner, id: "base", baseline: true, settings: { context: 65536, gpu_layers: -1, tuning: {} },
    metrics: { ...winner.metrics, generation_tps: 64, quality_passed: 3, quality_checks: { ...winner.metrics.quality_checks, order: false } } };
  return { state: "complete", objective: "optimize", run_id: winner.run_id, run_ids: ["base", "win"],
    target_context: 1000000, fit_context: 65536, estimated_safe: 73728, find_fit: true, baseline_id: "base", best_id: "win",
    results: [baseline, winner], models: [{ model: "owner/test", fit_context: 65536 }, { model: "owner/other", reason: "Out of memory" }] };
}

for (const running of [true, false]) {
  test(`Reopen ${running ? "during" : "after"} a search: restore the request once, not the saved or fitted window`, async (t) => {
    const data = snapshot();
    data.settings.context = 32768;
    const bench = completedSearch();
    data.benchmark = running ? { state: "running", busy: true, objective: "optimize", run_id: bench.run_id,
      target_context: bench.target_context, find_fit: true } : bench;
    const { input, fit, slider, apply, show, posts, node } = setup(t, false, data);
    assert.equal(input.value, "1000000");
    assert.equal(slider.getAttribute("aria-valuetext"), input.value);
    assert.equal(fit.checked, true);
    assert.equal(apply.disabled, running);
    data.benchmark = bench;
    show();
    assert.equal(apply.disabled, false);
    assert.deepEqual(posts, []);
    change(input, 8192);
    change(fit, false);
    show();
    assert.equal(input.value, "8192");
    assert.equal(fit.checked, false);
    assert.ok(apply.disabled);
    assert.match(node.querySelector(".lab-offer").textContent, /Set the target to .*Find a fit on/);
    change(input, 1000000);
    change(fit, true);
    apply.click();
    bench.results[1].stale = true;
    show();
    await answer("Apply settings");
    assert.ok(apply.disabled);
    assert.deepEqual(posts, []);
    assert.equal(data.settings.context, 32768);
    data.settings.model = "owner/another";
    bench.best_id = null;
    show();
    assert.equal(input.value, "32768", "the previous model’s completed run is no longer current");
    assert.equal(fit.checked, false);
  });
}

test("Only hydrate from a valid active optimizer request", (t) => {
  const { data, input, fit, show } = setup(t);
  for (const change of [{ state: "cancelled" }, { objective: "generation" }, { run_id: null }, { run_id: "bad" },
    { target_context: 1048577 }, { target_context: null }, { find_fit: "true" }]) {
    data.device_id += "x";
    data.benchmark = { state: "running", objective: "optimize", run_id: "c".repeat(32), target_context: 1000000, find_fit: true, ...change };
    show();
    assert.equal(input.value, "8192");
    assert.equal(fit.checked, false);
  }
});

test("A shortened revision is for display only, not the consent recheck", async (t) => {
  const { data, node, show, posts, start } = setup(t);
  const item = { id: "b".repeat(32), engine: "llama", repo: "owner/second", source: "managed", complete: true,
    usable: true, revision: "d".repeat(40) };
  data.inventory = [item];
  show();
  change(node.querySelector(".model-queue input"), true);
  start.click();
  assert.match(dialog().textContent, /owner\/second/);
  await answer(run);
  item.revision = "d".repeat(39) + "0";
  show();
  await answer(confirm);
  assert.deepEqual(posts, []);
});

test("Review measured settings at the fitted window, not the target or the fastest incorrect trial", async (t) => {
  const { data, input, fit, apply, show, node, posts } = setup(t);
  change(input, 1000000);
  change(fit, true);
  const bench = data.benchmark = completedSearch();
  const winner = bench.results[1];
  show();
  assert.match(node.textContent, /Requested: .*Estimated safe: .*Largest tested fit: /);
  assert.match(node.textContent, /owner\/other.*No fit verified.*Out of memory/);
  assert.match(node.querySelector(".lab-offer").textContent, /GPU layers: 18\nbatch: 512.*ubatch: 128.*flash attention: on\nChecks: 4\/4.*\nBaseline.*3\/4.*64 tok\/s/);
  assert.match(node.querySelector(".lab-trial").textContent, /order: Fail/);
  assert.equal(node.querySelector(".model-comparison th[data-id]").dataset.id, "win");
  assert.equal(apply.disabled, false);
  apply.click();
  const review = dialog().textContent;
  assert.ok(dialog().querySelectorAll(".setup-question").length >= 3);
  assert.ok(dialog().querySelectorAll("br").length >= 4);
  for (const value of [65536, 65408, 1000000, 32.5]) assert.ok(review.includes(fmtInt(value)));
  assert.match(review, /GPU layers: 18.*batch: 512.*Median generation.*Retained prompt.*startup checks/);
  change(input, 1000001);
  await answer("Apply settings");
  assert.ok(apply.disabled);
  change(input, 1000000);
  for (const [object, key, value] of [[bench, "run_id", "second"], [bench, "run_ids", ["base"]], [winner, "model_index", 2],
    [bench, "fit_context", 8192], [winner, "repo", "owner/other"],
    [winner, "stale", true], [winner, "validated", false], [winner.metrics, "retained", false], [winner.metrics, "quality_passed", 0]]) {
    const saved = object[key];
    object[key] = value;
    show();
    assert.ok(apply.disabled, key);
    object[key] = saved;
  }
  assert.deepEqual(posts, []);
  show();
  apply.click();
  await answer("Apply settings");
  assert.deepEqual(posts, [["/local/benchmark/apply", { confirm: true, id: "win", config_stamp: stamp }]]);
});

test("Optimizer consent follows the verified worker when Auto falls back from Vulkan to CPU", async (t) => {
  const data = snapshot();
  data.settings.accelerator = "auto";
  data.hardware.gpu = "Radeon 8060S";
  data.plan.tuning_target = "strix_halo_395";
  data.accelerator = "cpu";
  const { input, start, node, show } = setup(t, false, data);
  const help = node.querySelector(".lab-optimizer");
  change(input, 32768);
  start.click();
  for (const text of [dialog().textContent, help.textContent]) {
    assert.match(text, /llama\.cpp · v1 · CPU/);
    assert.doesNotMatch(text, /Vulkan|shared.memory trials|long.prompt input/i);
    assert.match(text, /correctness checks, then median/);
  }
  await answer("Cancel");
  data.accelerator = "vulkan";
  show();
  assert.match(help.textContent, /Vulkan shared-memory trials/);
  assert.match(help.textContent, /long-prompt input rate/);
  for (const worker of [{ engine: "vllm" }, { verified: false }, { state: "starting" }]) {
    Object.assign(data, { engine: "llama", verified: true, state: "ready" }, worker);
    show();
    assert.doesNotMatch(help.textContent, /shared.memory trials|long.prompt input/i);
  }
});

test("Optimizer explains Vulkan tuning and the timing rule at the tested window before consent", async (t) => {
  const { data, input, fit, start, show, node, posts } = setup(t);
  const help = node.querySelector(".lab-optimizer");
  data.hardware.gpu = "Radeon 8060S";
  data.accelerator = data.settings.accelerator = "vulkan";
  show();
  change(input, 32768);
  assert.doesNotMatch(help.textContent, /Ryzen|long.prompt input/i, "a GPU name alone does not enable the profile");
  data.plan.tuning_target = "strix_halo_395";
  show();
  const host = /Ryzen AI Max\+ 395 · Radeon 8060S.*Vulkan.*shared.memory.*same weight precision/i;
  const rule = /correctness checks.*long.prompt input.*verified prompt tokens.*time to first token.*median/i;
  assert.match(help.textContent, host);
  assert.match(help.textContent, rule);
  change(input, 32767);
  assert.doesNotMatch(help.textContent, /long.prompt input/i);
  start.click();
  assert.match(dialog().textContent, /correctness checks, then median/);
  await answer("Cancel");
  change(input, 32768);
  change(fit, true);
  start.click();
  const body = dialog().textContent;
  assert.match(body, host);
  assert.match(body, rule);
  assert.ok(body.includes(fmtInt(32768)));
  assert.match(body, /smaller.*timing/i);
  await answer(run);
  delete data.plan.tuning_target;
  show();
  await answer(confirm);
  assert.deepEqual(posts, [], "changing tuning profile invalidates consent");
});

test("Long prompt and measured GPU layers accompany the recommendation, baseline, Apply and trial details", async (t) => {
  const data = snapshot();
  data.benchmark = completedSearch();
  const [base, best] = data.benchmark.results;
  Object.assign(base.metrics, { context_ttft_ms: 80000, context_input_tps: 817.6, observed_gpu_layers: 0, context_priority: true });
  Object.assign(best.metrics, { context_ttft_ms: 64000, context_input_tps: 1022, context_prompt_tps: 1040, observed_gpu_layers: 17, context_priority: true });
  const { node, apply, show } = setup(t, false, data);
  const offer = node.querySelector(".lab-offer").textContent;
  apply.click();
  for (const text of [offer, dialog().textContent]) {
    assert.ok(text.includes(`Long input: ${fmtInt(1022)} tok/s`));
    assert.ok(text.includes("First token (long): 1 min 4 s"));
    assert.match(text, /Actual GPU layers: 17.*Baseline.*Actual GPU layers: 0/s);
    assert.ok(text.includes(`Long input: ${fmtInt(817.6)} tok/s`));
    assert.ok(text.includes("First token (long): 1 min 20 s"));
  }
  assert.match(dialog().textContent, /Ranked by checks passed, then long input rate, then median/);
  const trial = node.querySelectorAll(".lab-trial")[1].textContent;
  assert.match(trial, /Long input: .*First token \(long\): 1 min 4 s.*Long prompt \(engine\): .*Actual GPU layers: 17/s);
  await answer("Cancel");
  base.metrics.context_priority = false;
  show();
  apply.click();
  assert.match(dialog().textContent, /Ranked by checks passed, then median/);
  await answer("Cancel");
});

test("trial history distinguishes skipped prompts from unsuccessful retrieval", (t) => {
  const { data, show, node } = setup(t);
  const bench = data.benchmark = completedSearch();
  const [skipped, failed] = bench.results;
  for (const row of bench.results) Object.assign(row, { validated: false, metrics: { retained: false, verified_context: null } });
  skipped.reason = "The runtime did not support or confirm these settings.";
  failed.metrics.context_prompt_tokens = 65408;
  show();
  const [first, second] = node.querySelectorAll(".lab-trial");
  assert.match(first.textContent, /Retained: Not tested/);
  assert.ok(first.textContent.includes(skipped.reason));
  assert.match(second.textContent, /Retained: No/);
});

test("Paired benchmark errors direct the user to the host without exposing diagnostic messages", (t) => {
  const { data, show, node } = setup(t, true);
  for (const objective of ["optimize", "context"]) {
    const bench = data.benchmark = { state: "error", objective, progress: { index: 1, total: 3 } };
    show();
    const status = node.querySelector('.lab-bench [role="status"]');
    assert.match(status.textContent, /Target: Studio.*Benchmark failed\. Check .*host.*details/s);
    bench.message = "private diagnostic";
    bench.progress.message = "private path";
    show();
    assert.doesNotMatch(node.textContent, /private diagnostic|private path/);
    bench.state = "running";
    show();
    assert.match(status.textContent, /Trial 1 of 3/);
    assert.doesNotMatch(node.textContent, /private diagnostic|private path|Benchmark failed/);
  }
});

test("Returning to a completed search shows the reason even without a measured trial", (t) => {
  const { data, show, node, start, apply } = setup(t);
  data.device_id = "new";
  data.benchmark = { objective: "optimize", state: "complete", target_context: 1000000, find_fit: true, results: [],
    models: [{ model: "owner/test", estimated_safe: 0, reason: "Not enough free memory." }] };
  show();
  assert.ok(start.closest("details").open);
  assert.match(node.textContent, /owner\/test.*Estimated safe: 0 tokens.*No fit verified.*Not enough free memory/);
  assert.ok(apply.disabled);
});

test("Local tab relays only the reviewed queue to the named management device", async (t) => {
  const { createLocalInference } = await load("local_inference.js");
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  const data = snapshot();
  Object.assign(data.settings, { tools: true, structured: false, download_timeout: 21600, install_timeout: 1800, startup_timeout: 120,
    load_timeout: 900, upgrade_timeout: 1800, alias: "example", quant: "", temperature: 0.7, top_p: 0.95, timeout: 14400,
    auto_update: false, autostart: false, vision: false, queue_timeout: 0, prompt_timeout: 3600, first_token_timeout: 3600,
    idle_timeout: 300, profile: "auto", projector: "auto", revision: "", model_file: "" });
  data.presets = [{ id: "custom", name: "Custom", models: {}, quants: [], memory_gb: {} }];
  Object.assign(data.plan, { candidates: [], suggested: {}, warnings: [], breakdown: {} });
  data.model_id = "local/example";
  data.samples = [];
  const id = "b".repeat(32);
  const revision = "abcde01234".repeat(4);
  const item = { id, engine: "llama", repo: "owner/second", source: "managed", complete: true, usable: true, revision };
  data.inventory = [item];
  const row = { id: "studio", binding: "e".repeat(64), name: "Studio", address: "https://192.168.0.2:1234", online: true, allow_management: true, snapshot: data };
  const writes = [];
  let stopSignal, release;
  globalThis.sessionStorage = { getItem: () => row.id };
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (url === "/ui/api/session") return Response.json({ token: "test" });
    if (url === "/ui/api/local/devices") return Response.json({ devices: [row] });
    if (options.method === "POST") {
      const request = JSON.parse(options.body);
      if (request.method !== "GET") writes.push([url, request]);
      if (request.path === "/local/stop") {
        stopSignal = options.signal;
        await new Promise((resolve) => { release = resolve; });
      }
    }
    return Response.json(data);
  });
  const panel = document.createElement("section");
  document.body.append(panel);
  const tab = createLocalInference(panel);
  t.after(() => { tab.hide(); panel.remove(); dialog()?.close(); delete globalThis.sessionStorage; });
  tab.show();
  await idle();
  const pick = () => panel.querySelector(".model-queue input");
  const start = find(panel, optimize);
  assert.equal(tab.unsaved(), false);
  assert.equal(start.disabled, false, panel.textContent.slice(0, 450));
  change(pick(), true);
  start.click();
  assert.match(dialog().textContent, /Target: Studio.*owner\/test.*1 model.*owner\/second.*abcde012/);
  assert.ok(!dialog().textContent.includes(revision));
  assert.ok(dialog().querySelectorAll("[title]").some((item) => item.title === revision));
  assert.ok(dialog().querySelectorAll(".setup-question").length >= 3);
  await answer(run);
  change(pick(), false);
  await answer(confirm);
  assert.deepEqual(writes, []);
  change(pick(), true);
  start.click();
  await answer(run);
  assert.match(dialog().textContent, /Target: Studio.*6 variants per model/);
  await answer(confirm);
  assert.equal(tab.unsaved(), false);
  assert.deepEqual(writes, [["/ui/api/local/device", { device: "studio", binding: row.binding, method: "POST", path: "/local/benchmark",
    body: { confirm: true, config_stamp: stamp, objective: "optimize", extended: true, target_context: 8192, model_ids: [id] } }]]);
  data.benchmark.quick_context = null;
  panel.querySelector("#local-refresh").click();
  await idle();
  change(panel.querySelector("#local-target_context"), 131072);
  const quick = panel.querySelector("#local-quick_context");
  assert.ok(!quick.disabled);
  quick.value = "65536";
  quick.dispatchEvent(new Event("change", { bubbles: true }));
  change(panel.querySelector("#local-tune_kv"), true);
  change(panel.querySelector("#local-resume"), true);
  start.click();
  assert.match(dialog().textContent, /Target: Studio.*owner\/second.*Screen up to 6.*KV cache.*Resume/);
  await answer(run);
  await answer(confirm);
  assert.deepEqual(writes[1], ["/ui/api/local/device", { device: "studio", binding: row.binding, method: "POST", path: "/local/benchmark",
    body: { confirm: true, config_stamp: stamp, objective: "optimize", extended: true, target_context: 131072, model_ids: [id],
      quick_context: 65536, tune_kv: true, resume: true } }]);
  panel.querySelector("#local-stop").click();
  await idle();
  t.mock.timers.tick(120000);
  assert.equal(stopSignal.aborted, false, "wait out the device control timeout including Windows worker cleanup");
  release();
  await idle();
});
