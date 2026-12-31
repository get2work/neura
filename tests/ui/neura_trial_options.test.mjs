import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { createLocalLab } = await load("local_lab.js");
const { deviceGraphs } = await load("device_graphs.js");
const { fmtInt, fmtFull } = await load("dom.js");
const dialog = () => document.querySelector("dialog");
const button = (node, label) => node.querySelectorAll("button").find((item) => item.textContent === label);
const answer = async (label) => { button(dialog(), label).click(); await new Promise((resolve) => setImmediate(resolve)); };
const stamp = "f".repeat(64);
const target = 1048576;
const options = { quick_context: 32768, resume: true, tune_kv: true };
const run = "Run benchmark";
const confirm = "Run extended trial";

function change(input, value) {
  if (input.type === "checkbox") input.checked = value;
  else input.value = String(value);
  input.dispatchEvent(new Event("change", { bubbles: true }));
}

function setup(t, remote = false, benchmark = { state: "idle", quick_context: null }) {
  const posts = [], timeouts = [];
  const data = { settings: { mode: "managed", model: "owner/model", tools: true, context: target, max_tokens: 1024,
    engine: "llama", accelerator: "vulkan", tuning: { kv_k: "q8_0", kv_v: "q8_0" } },
    hardware: { unified: true, platform: "Windows", ram_gb: 128 }, plan: { tuning_target: "strix_halo_395" },
    engine: "llama", accelerator: "vulkan", active: 0, queued: 0, verified: true, state: "ready", config_stamp: stamp, benchmark };
  const { node, update } = createLocalLab({ remote, dirty: () => false, refresh() {},
    withTarget: (text) => remote ? `Target: Z13. ${text}` : text,
    post: async (path, body, options) => { if (options.shouldSend()) { posts.push([path, body]); timeouts.push(options.timeout); } } });
  document.body.append(node);
  t.after(() => { dialog()?.close(); node.remove(); });
  const show = () => update(structuredClone(data));
  show();
  const field = (id) => node.querySelector(`#local-${id}`);
  return { node, data, posts, timeouts, show, quick: field("quick_context"), tune: field("tune_kv"), resume: field("resume"),
    input: field("target_context"), fit: field("find_fit"), objective: node.querySelectorAll("select").find((item) => item.getAttribute("aria-label") === "Benchmark objective"),
    start: button(node, "Optimize for context"), apply: button(node, "Apply recommendation"), run: button(node, run) };
}

for (const remote of [false, true]) {
  test(`Review quick, KV and resume before an extended trial (${remote ? "paired" : "local"})`, async (t) => {
    const { node, quick, tune, resume, fit, start, posts, show } = setup(t, remote);
    assert.deepEqual(quick.options.map((item) => item.textContent), ["Off", "32K", "64K"]);
    assert.ok(!quick.value && !tune.checked && !resume.checked);
    change(quick, options.quick_context);
    change(tune, true);
    change(fit, true);
    change(resume, true);
    show();
    assert.doesNotMatch(node.querySelector(".lab-optimizer").textContent, /same precision/);
    start.click();
    if (remote) assert.match(dialog().textContent, /Target: Z13/);
    assert.match(dialog().textContent, /Screen up to 6.*baseline and best challenger.*preliminary.*6 regular trials/);
    assert.match(dialog().textContent, /f16\/f16.*q8_0\/q8_0.*q8_0\/q4_0.*q4_0\/q4_0.*override pinned KV.*match exactly/);
    await answer(run);
    assert.match(dialog().textContent, /6 screens and 2 final trials.*6 fit probes/);
    change(resume, false);
    change(resume, true);
    await answer(confirm);
    assert.deepEqual(posts, []);
    start.click();
    await answer(run);
    await answer(confirm);
    assert.deepEqual(posts, [["/local/benchmark", { confirm: true, extended: true, config_stamp: stamp, objective: "optimize",
      target_context: target, find_fit: true, ...options }]]);
  });
}

test("Quick must be smaller; flash off and non-llama prohibit KV, not normal trials", async (t) => {
  const { data, show, input, quick, tune, start, posts } = setup(t);
  change(quick, 65536);
  for (const n of [32768, 65536]) {
    change(input, n);
    assert.equal(quick.getAttribute("aria-invalid"), "true");
    assert.ok(start.disabled);
  }
  change(input, 65537);
  assert.ok(!start.disabled);
  data.settings.max_tokens = 49152;
  show();
  change(quick, 32768);
  assert.ok(start.disabled);
  data.settings.tuning.flash_attention = "off";
  show();
  assert.ok(tune.disabled && !start.disabled);
  delete data.settings.tuning.flash_attention;
  data.engine = "mlx";
  show();
  assert.ok(tune.disabled);
  assert.equal(quick.value, "", "a setup change clears prior options");
  change(input, 65537);
  change(quick, 65536);
  start.click();
  await answer(run);
  await answer(confirm);
  assert.deepEqual(posts[0][1], { objective: "optimize", extended: true, confirm: true, config_stamp: stamp, target_context: 65537, quick_context: 65536 });
});

test("Older paired hosts still offer ordinary optimization but not new objectives or options", (t) => {
  const { quick, resume, tune, start, run, objective } = setup(t, true, { state: "idle" });
  change(objective, "mcp");
  assert.ok(quick.disabled && resume.disabled && tune.disabled && run.disabled);
  assert.ok(!start.disabled);
});

function finished() {
  const trial = { objective: "optimize", repo: "owner/model", run_id: "a".repeat(32), model_index: 1,
    id: "final", validated: true, stale: false, target_context: target, context: target, find_fit: false,
    engine: "llama", accelerator: "vulkan", settings: { context: target, tuning: { kv_k: "q8_0", kv_v: "q4_0" } },
    metrics: { quick_context: 32768, tune_kv: true, reused_at: 1777712345, retained: true, verified_context: 1037959,
      observed_kv_k: "q8_0", observed_kv_v: "q4_0", observed_flash_attention: "on", quality_version: 1, quality_total: 4,
      quality_passed: 3, quality_checks: { order: true, json: false, math: true, recall: true }, generation_tps: 18,
      peak_gpu_shared_gb: 23.5, peak_vram_gb: null, peak_ram_gb: 45 } };
  const screen = { ...trial, id: "screen", metrics: { ...trial.metrics, generation_tps: 500, screening: true } };
  return { ...options, reused: 1, run_id: trial.run_id, objective: "optimize", state: "complete", best_id: trial.id,
    run_ids: [screen.id, trial.id], target_context: target, fit_context: target, find_fit: false, results: [screen, trial] };
}

test("Screening is always comparison-only even at the same window; options must match to Apply", async (t) => {
  const bench = finished();
  const { quick, tune, resume, apply, node, show, posts } = setup(t, false, bench);
  assert.ok(tune.checked && resume.checked && quick.value === "32768");
  const comparison = node.querySelector(".model-comparison");
  assert.equal(comparison.querySelector("thead th[data-id]").dataset.id, "final");
  assert.match(comparison.querySelector("table").textContent, /Peak RAM45 GiBPeak VRAM \(dedicated\)UnavailablePeak shared GPU memory.*23.5 GiB/);
  assert.match(node.querySelector(".lab-trial").textContent, /Preliminary screen.*Compare only/);
  change(comparison.querySelector("input"), true);
  assert.match(comparison.querySelector("table").textContent, /Preliminary screen.*Compare only/);
  assert.doesNotMatch(comparison.textContent, /Ranked by/);
  assert.match(node.textContent, /Reused: 1 trial/);
  assert.ok(!apply.disabled);
  for (const [control, value, reset] of [[quick, 65536, 32768], [resume, false, true], [tune, false, true]]) {
    change(control, value);
    assert.ok(apply.disabled);
    change(control, reset);
  }
  apply.click();
  assert.ok(dialog().textContent.includes(`Reused from ${fmtFull(1777712345)}`));
  assert.match(dialog().textContent, /Actual KV \(K\/V\): q8_0\/q4_0.*Actual flash attention: on/);
  assert.ok(dialog().textContent.includes(fmtInt(1037959)));
  change(tune, false);
  await answer("Apply settings");
  assert.deepEqual(posts, []);
  change(tune, true);
  bench.best_id = "screen";
  show();
  assert.ok(apply.disabled);
  bench.best_id = "final";
  bench.results[1].metrics.quick_context = 65536;
  show();
  assert.ok(apply.disabled);
  bench.results[1].metrics.quick_context = 32768;
  show();
  apply.click();
  await answer("Apply settings");
  assert.deepEqual(posts, [["/local/benchmark/apply", { confirm: true, config_stamp: stamp, id: "final" }]]);
});

test("Only stale current finalists prompt recovery when the saved baseline wins", (t) => {
  const bench = finished();
  const [screen, baseline] = bench.results;
  Object.assign(screen, { stale: true, context: bench.quick_context });
  baseline.baseline = true;
  Object.assign(bench, { best_id: null, baseline_id: baseline.id, message: "The saved settings already ranked first." });
  const { node, show } = setup(t, false, bench);
  const trials = node.querySelector(".lab-bench");
  assert.match(trials.textContent, /The saved settings already ranked first/);
  assert.doesNotMatch(trials.textContent, /Stale trials|select Resume saved trials/);
  const queued = { ...baseline, id: "queued", model_index: 2, repo: "owner/other", stale: true };
  bench.run_ids.push(queued.id);
  bench.results.push(queued);
  show();
  assert.doesNotMatch(trials.textContent, /Stale trials|select Resume saved trials/);
  for (const row of [screen, baseline]) {
    bench.results.push({ ...row, id: `old-${row.id}`, run_id: "b".repeat(32), stale: true });
    show();
    assert.doesNotMatch(trials.textContent, /Stale trials|select Resume saved trials/);
  }
  baseline.stale = true;
  show();
  assert.match(trials.textContent, /Stale trials.*select Resume saved trials/);
});

test("Management actions wait for extended worker shutdown, detection keeps its shorter timeout", async (t) => {
  const bench = finished();
  const { node, apply, timeouts, show } = setup(t, true, bench);
  apply.click();
  await answer("Apply settings");
  bench.state = "running";
  show();
  button(node, "Cancel benchmark").click();
  await new Promise((resolve) => setImmediate(resolve));
  bench.state = "cancelled";
  show();
  button(node, "Detect hardware").click();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(timeouts.length, 3);
  assert.ok(timeouts[0] > 120000 && timeouts[1] > 120000 && timeouts[2] <= 60000);
});

test("Screen progress, interrupted setup and saved trial recovery survive a restart", (t) => {
  const bench = finished();
  Object.assign(bench, { state: "running", busy: true, progress: { phase: "screen", index: 2, total: 6, context: 32768 } });
  const { data, show, node, resume } = setup(t, false, bench);
  assert.match(node.textContent, /Preliminary screen 2 of 6/);
  assert.ok(resume.checked && resume.disabled);
  Object.assign(bench, { state: "error", busy: false, message: "Could not stop the managed server. Try Stop again." });
  show();
  assert.match(node.textContent, /Try Stop again.*Optimization interrupted.*Resume saved trials/s);
  const trials = node.querySelector(".lab-bench");
  trials.open = false;
  data.benchmark = { state: "idle", objective: "optimize", results: [{ ...bench.results[0], stale: true }] };
  show();
  assert.ok(trials.open);
  assert.match(node.textContent, /Stale trials.*Last target.*Quick screen.*KV tuning was on.*target, options and queue.*Resume saved trials/);
});

const usage = { context_cpu_avg_percent: 0, context_cpu_samples: 1, context_gpu_avg_percent: 27.5, context_gpu_samples: 3 };
const scope = /Whole-host samples during context inference, including prefill\. Not peaks or model-only usage/;

for (const objective of ["context", "optimize"]) {
  test(`${objective} progress shows running host means only while sampling`, (t) => {
    const bench = { state: "running", busy: true, objective, progress: { index: 1, total: 2 } };
    const { node, data, show } = setup(t, objective === "optimize", bench);
    const progress = node.querySelector('.lab-bench [role="status"]');
    assert.doesNotMatch(progress.textContent, scope);
    data.telemetry = { cpu_percent: 70, gpu_percent: 75 };
    Object.assign(bench.progress, usage);
    show();
    assert.match(progress.textContent, scope);
    assert.ok(progress.textContent.includes(`Host CPU mean: 0% (1 sample) · Host GPU mean: ${fmtInt(27.5)}% (3 samples)`));
    Object.assign(bench.progress, { context_cpu_avg_percent: 16, context_cpu_samples: 5, context_gpu_avg_percent: null, context_gpu_samples: 0 });
    show();
    assert.match(progress.textContent, /Host CPU mean: 16% \(5 samples\) · Host GPU mean: Unavailable \(0 samples\)/);
    bench.progress = { index: 2, total: 2 };
    show();
    assert.doesNotMatch(progress.textContent, /Host CPU mean|Host GPU mean/);
    Object.assign(bench.progress, usage);
    for (const state of ["cancelling", "error", "complete"]) {
      bench.state = state;
      show();
      assert.doesNotMatch(progress.textContent, scope);
    }
  });
}

test("Trial details and comparisons distinguish sampled zero from absent or invalid host means", (t) => {
  const bench = finished();
  const { node, show } = setup(t, false, bench);
  const comparison = node.querySelector(".model-comparison");
  const table = () => comparison.querySelector("table").textContent;
  assert.doesNotMatch(table(), /Host CPU mean|Host GPU mean/);
  const [, final] = bench.results;
  Object.assign(final.metrics, usage);
  show();
  const details = () => node.querySelector('.lab-trial details[data-id="final"]').textContent;
  assert.match(details(), scope);
  assert.ok(details().includes(`Host CPU mean: 0% (1 sample) · Host GPU mean: ${fmtInt(27.5)}% (3 samples)`));
  change(comparison.querySelector("input"), true);
  assert.match(comparison.textContent, scope);
  assert.match(table(), /Host CPU mean0% \(1 sample\)Unavailable/);
  assert.ok(table().includes(`Host GPU mean${fmtInt(27.5)}% (3 samples)Unavailable`));
  for (const [mean, count] of [[null, 1], [101, 1], ["0", 2], [25, 0], [15, 1.5]]) {
    Object.assign(final.metrics, { context_cpu_avg_percent: mean, context_cpu_samples: count });
    show();
    assert.match(table(), /Host CPU meanUnavailable/);
    assert.match(details(), /Host CPU mean: Unavailable/);
  }
  final.objective = "context";
  Object.assign(final.metrics, usage);
  show();
  assert.match(details(), /Host CPU mean: 0% \(1 sample\)/);
  assert.doesNotMatch(comparison.textContent, scope);
});

test("MCP readiness requires tool consent, verification and a stamp; no optimizer fields or Apply", async (t) => {
  const { data, show, run: start, objective, quick, resume, node, posts, apply } = setup(t, true);
  change(quick, 32768);
  change(resume, true);
  for (const [obj, key, value] of [[data.settings, "tools", false], [data, "verified", false], [data.settings, "mode", "external"],
    [data, "config_stamp", undefined], [data, "config_stamp", "bad"]]) {
    const before = obj[key];
    obj[key] = value;
    show();
    change(objective, "mcp");
    assert.ok(start.disabled);
    start.dispatchEvent(new Event("click"));
    assert.equal(dialog(), null);
    obj[key] = before;
  }
  show();
  change(objective, "mcp");
  start.click();
  assert.match(dialog().textContent, /Target: Z13.*five synthetic checks.*No real tools/);
  await answer(run);
  assert.deepEqual(posts, [["/local/benchmark", { objective: "mcp", confirm: true, config_stamp: stamp, extended: false }]]);
  data.benchmark = { state: "complete", objective: "mcp", best_id: "mcp", results: [{ id: "mcp", objective: "mcp", validated: true,
    metrics: { mcp_checks: { Simple: true, JSON: false, Parallel: true, Nested: true, "Tool result": true }, mcp_total: 5, mcp_passed: 4, mcp_version: 1 } }] };
  show();
  assert.match(node.querySelector(".lab-trial").textContent, /MCP readiness.*4\/5.*version: 1.*Simple: Pass.*JSON: Fail.*Tool result: Pass/s);
  assert.ok(apply.disabled && node.querySelector(".lab-offer").hidden);
});

test("Unified GPU memory is not extra VRAM; graph and host respect zero and unavailable", (t) => {
  const { data, show, node } = setup(t);
  const graphs = deviceGraphs();
  for (const value of [18.5, 0, null]) {
    data.telemetry = { gpu_shared_used_gb: value, ram_used_gb: 35, vram_used_gb: 10 };
    show();
    graphs.update({ online: true, id: "z13", snapshot: data });
    const used = node.querySelector(".lab-readings").textContent;
    assert.ok(used.includes(`RAM used35 GiBShared GPU memory${value == null ? "Unavailable" : value + " GiB"}`));
    assert.ok(graphs.node.textContent.includes(`RAM used35 GiBGPU shared${value == null ? "N/A" : value + " GiB"}`));
  }
  data.hardware.unified = false;
  show();
  assert.match(node.querySelector(".lab-readings").textContent, /VRAM used10 GiB/);
});

test("Managed llama selections identify the projector and warn only about matching shared base weights", (t) => {
  const { data, show, node } = setup(t);
  const files = ["AD-Q4_K_M-00001.gguf", "AD-Q4_K_M-00002.gguf"];
  const text = { id: "1".repeat(32), source: "managed", engine: "llama", repo: "owner/model", quant: "AD-Q4_K_M", revision: "same", files,
    projector: "", complete: true, bytes: 35900000000, removable: false, reason: "Another selection shares these weights, projector or download record." };
  const vision = { ...text, id: "2".repeat(32), files: [...files, "mmproj-bf16.gguf"], bytes: 36800000000, projector: "bf16" };
  data.inventory = [text, vision];
  show();
  const inventory = node.querySelector("#local-inventory");
  assert.match(inventory.textContent, /selections.*include shared weights.*add them together.*Text only.*Vision \+ BF16 projector/s);
  assert.ok(inventory.querySelectorAll("button").filter((item) => item.textContent === "Remove model").every((item) => item.hidden));
  vision.files[0] = "different.gguf";
  show();
  assert.doesNotMatch(inventory.textContent, /add them together/);
});
