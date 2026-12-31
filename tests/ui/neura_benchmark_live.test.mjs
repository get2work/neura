import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { createLocalLab } = await load("local_lab.js");
const { createLocalInference } = await load("local_inference.js");
const { fmtTime, fmtInt } = await load("dom.js");
const idle = () => new Promise((resolve) => setImmediate(resolve));

function snapshot() {
  return {
    settings: { mode: "managed", model: "org/test", preset: "custom", profile: "auto", tuning: {}, context: 32768 },
    presets: [{ id: "custom", name: "Custom", models: {}, memory_gb: {}, quants: [] }], device_id: "studio",
    hardware: { gpu: "Example GPU" }, telemetry: { cpu_percent: 0, gpu_percent: 90 }, state: "stopped", model_id: "local/example",
    benchmark: { state: "running", busy: true, objective: "optimize", run_id: "a".repeat(32), progress: {
      model: "org/extra", model_index: 2, model_total: 3, phase: "optimize", context: 32768,
      settings: { engine: "llama", accelerator: "vulkan", tuning: { kv_k: "q8_0", kv_v: "q4_0" } },
      stage: "context", elapsed_ms: 4600000, stage_elapsed_ms: 2405000,
      index: 3, total: 4, completed: 2, percent: 50, eta_ms: 2500000, eta_basis: "current", eta_scope: "phase", eta_samples: 2,
    } },
  };
}

function setup(t, remote = false) {
  const data = snapshot();
  const lab = createLocalLab({ dirty: () => false, remote, withTarget: (text) => remote ? `Target: Studio. ${text}` : text });
  const show = () => lab.update(structuredClone(data));
  document.body.append(lab.node);
  t.after(() => lab.node.remove());
  show();
  const live = lab.node.querySelector(".bench-live");
  return { lab, data, bench: data.benchmark, p: data.benchmark.progress, live, show,
    bar: live.querySelector("progress"), clock: live.querySelector(".bench-timing") };
}

test("Live phase counts use completed units, a local clock, separate stage time and a real sample basis", (t) => {
  const now = new Date(2026, 11, 1, 23, 47).valueOf();
  t.mock.method(Date, "now", () => now);
  const { live, bar, clock, p, show } = setup(t);
  assert.match(live.textContent, /Example GPU.*Model 2 of 3.*org\/extra.*Trial 3 of 4.*Requested KV \(K\/V\): q8_0\/q4_0/);
  assert.ok(live.textContent.includes(fmtInt(32768)));
  assert.equal(bar.getAttribute("value"), "50");
  assert.match(bar.getAttribute("aria-valuetext"), /Trials.*This phase.*2 of 4 finished.*50%/);
  assert.equal(live.querySelector('[aria-current="step"]').textContent, "Long prompt");
  assert.deepEqual(clock.querySelectorAll("dd").map((node) => node.textContent), ["1 h 16 min 40 s", "40 min 5 s", "41 min 40 s", fmtTime(now + p.eta_ms)]);
  assert.equal(clock.querySelectorAll("dt")[3].textContent, "Est. phase finish · local");
  assert.match(clock.textContent, /This phase only.*2 timing samples from this run/);
  assert.equal(live.querySelector("[style]"), null);
  Object.assign(p, { stage: "checks", stage_index: 2, stage_total: 4, eta_basis: "history", eta_scope: "run", eta_samples: 1 });
  show();
  assert.match(live.textContent, /Running answer checks · 2 of 4/);
  assert.equal(clock.querySelectorAll("dt")[3].textContent, "Est. run finish · local");
  assert.match(clock.textContent, /Whole run.*1 timing sample from past runs/);
});

test("Live optimizer fit follows the queued model, not the primary or the last trial during restoration", (t) => {
  const { live, bench, p, show } = setup(t);
  const primary = { model: "org/test", estimated_safe: 131072, fit_context: 131072 };
  const extra = { model: p.model, estimated_safe: 32768, fit_context: 32768 };
  Object.assign(bench, { estimated_safe: primary.estimated_safe, fit_context: primary.fit_context, models: [primary, extra] });
  show();
  const fit = (n) => `Estimated safe: ${fmtInt(n)} tokens · Largest tested fit: ${fmtInt(n)} tokens`;
  assert.ok(live.textContent.includes(fit(32768)));
  assert.ok(!live.textContent.includes(fmtInt(131072)));
  delete p.model;
  show();
  assert.match(live.querySelector(".bench-model").textContent, /Model 2 of 3.*org\/extra/);
  Object.assign(extra, { estimated_safe: 0, fit_context: null });
  show();
  assert.match(live.textContent, /Estimated safe: 0 tokens/);
  assert.doesNotMatch(live.textContent, /Largest tested fit/);
  bench.models.pop();
  show();
  assert.doesNotMatch(live.textContent, /Estimated safe|Largest tested fit|org\/test/);
  bench.models.push(extra);
  p.stage = "restoring";
  show();
  assert.match(live.textContent, /org\/test.*Restoring/);
  assert.doesNotMatch(live.textContent, /Estimated safe|Largest tested fit|org\/extra/);
  bench.state = "complete";
  show();
  assert.ok(live.textContent.includes(fit(131072)));
});

test("Single-objective trials use their own runtime after unload and restore the primary hardware", (t) => {
  const { live, data, bench, show } = setup(t);
  data.hardware.cpu = "Example processor";
  data.hardware.gpu_devices = [{ name: "Example GPU", runtimes: ["cuda"] }, { name: "Second card", runtimes: ["vulkan"] }];
  Object.assign(data.settings, { engine: "llama", accelerator: "cuda" });
  data.accelerator = "";
  bench.objective = "generation";
  const settings = { engine: "llama", accelerator: "cpu", concurrency: 2, gpu_layers: 0, tuning: { threads: 6 } };
  bench.progress = { stage: "loading", index: 3, total: 3, context: 8192, settings };
  show();
  const title = live.querySelector(".bench-title");
  assert.match(title.textContent, /llama\.cpp.*CPU.*Example processor/);
  assert.doesNotMatch(title.textContent, /Example GPU|CUDA/);
  assert.match(live.querySelector(".bench-variant").textContent, /Trial 3 of 3.*Concurrency: 2.*GPU layers: 0.*threads: 6/);
  data.accelerator = "cuda";
  settings.accelerator = "vulkan";
  show();
  assert.match(title.textContent, /VULKAN.*Second card/);
  assert.doesNotMatch(title.textContent, /Example GPU|CUDA/);
  bench.progress.stage = "restoring";
  show();
  assert.match(title.textContent, /CUDA.*Example GPU/);
  assert.doesNotMatch(live.textContent, /Second card|threads: 6/);
  bench.progress.stage = "loading";
  data.accelerator = "";
  for (const accelerator of [undefined, "auto", "unrecognized"]) {
    settings.accelerator = accelerator;
    show();
    assert.match(title.textContent, /Accelerator not reported/);
    assert.doesNotMatch(title.textContent, /Example GPU|Second card|Example processor|CUDA/);
  }
});

test("Search, screening, MCP, cancellation and restore never claim a full run or mark skipped stages as done", (t) => {
  const { live, p, bar, bench, show, clock } = setup(t);
  Object.assign(p, { phase: "search", index: 2, completed: 1, total: 6, total_is_limit: true, percent: null, eta_ms: null });
  show();
  const stages = live.querySelector(".bench-stages");
  assert.match(live.textContent, /Fit probe 2 of up to 6/);
  assert.doesNotMatch(stages.textContent, /Generate|Checks|Done/);
  assert.ok(!bar.hasAttribute("value"));
  assert.match(clock.textContent, /No reliable estimate/);
  Object.assign(p, { phase: "screen", total_is_limit: false, stage: "loading", percent: 100 / 6 });
  show();
  assert.match(live.textContent, /Preliminary screen 2 of 6/);
  assert.equal(stages.querySelector('[aria-current="step"]').textContent, "Load");
  assert.match(stages.textContent, /Calibrate.*Long prompt.*Checks.*Generate.*Restore/);
  assert.equal(Number(bar.getAttribute("value")), 100 / 6);
  assert.ok(bar.getAttribute("aria-valuetext").includes(`${fmtInt(16.7)}%`));
  bench.objective = "mcp";
  Object.assign(p, { phase: null, stage: "checks", stage_index: 3, stage_total: 5, eta_ms: 5000 });
  show();
  assert.match(live.textContent, /Checking MCP readiness · 3 of 5/);
  assert.doesNotMatch(stages.textContent, /Long prompt|Generate/);
  bench.state = "cancelling";
  show();
  assert.match(live.textContent, /Cancelling/);
  assert.doesNotMatch(clock.textContent, /timing samples/);
  p.stage = "restoring";
  show();
  assert.match(live.textContent, /org\/test.*Restoring/);
  assert.doesNotMatch(live.textContent, /org\/extra|q8_0/);
  bench.state = "cancelled";
  show();
  assert.ok(live.querySelector(".bench-dashboard").hidden);
  assert.equal(live.querySelector("[aria-current]"), null);
  assert.match(live.textContent, /Elapsed: 1 h 16 min 40 s/);
});

test("Older and malformed remote snapshots don't leak diagnostics or make up estimates", (t) => {
  const { live, bench, lab, p, clock, bar, show } = setup(t, true);
  bench.message = p.message = "private diagnostic";
  bench.models = [{ model: "org/test", reason: "private host reason" }];
  for (const [field, value] of [["eta_ms", -1], ["eta_scope", "private"], ["eta_basis", "private"], ["eta_samples", 0]]) {
    const previous = p[field];
    p[field] = value;
    show();
    assert.doesNotMatch(clock.textContent, /timing samples/);
    p[field] = previous;
  }
  bench.progress = { index: 1, total: 3, stage: "private", message: "private", percent: 75 };
  show();
  assert.doesNotMatch(lab.node.textContent, /private|NaN|undefined/);
  assert.match(live.textContent, /Target: Studio.*Trial 1 of 3.*Benchmark running/);
  assert.ok(!bar.hasAttribute("value"));
  assert.equal(live.querySelector("[aria-current]"), null);
  bench.state = "error";
  show();
  assert.match(live.textContent, /Benchmark failed/);
  assert.doesNotMatch(lab.node.textContent, /private/);
});

test("CPU and GPU sparklines break on gaps, ignore redraws and reset for each host or execution", (t) => {
  const { data, bench, lab, live, p } = setup(t);
  const cpu = () => live.querySelector(".device-metric");
  assert.equal(cpu().textContent, "CPU0%");
  data.telemetry = { gpu_percent: 101 };
  lab.update(data);
  assert.equal(cpu().textContent, "CPUN/A");
  assert.match(live.textContent, /GPUN\/A/);
  data.telemetry = { cpu_percent: 10 };
  lab.update({ ...data });
  assert.equal(cpu().querySelector(".spark-line").getAttribute("d").match(/M/g).length, 2);
  for (const change of [() => data.device_id = "other", () => bench.run_id = "next", () => p.execution_id = "second", () => p.elapsed_ms = 100]) {
    change();
    const next = structuredClone(data);
    lab.update(next);
    lab.update(next);
    assert.match(cpu().getAttribute("aria-label"), /1 of 1 measured/);
  }
  lab.update(null);
  assert.ok(live.hidden);
  assert.equal(cpu(), null);
});

test("The recommendation opens the winning trial and its own same-window baseline, never a stale baseline", (t) => {
  const { data, lab, bench, show } = setup(t);
  const trial = { objective: "optimize", run_id: bench.run_id, model_index: 1, repo: data.settings.model, engine: "llama", accelerator: "vulkan",
    validated: true, stale: false, target_context: 32768, find_fit: false, context: 32768, settings: { context: 32768 } };
  const scores = { retained: true, verified_context: 32500, quality_passed: 4, quality_total: 4, quality_version: 1,
    quality_checks: { a: true, b: true, c: true, d: true } };
  Object.assign(data, { state: "ready", verified: true, engine: trial.engine, accelerator: trial.accelerator });
  const baseline = { ...trial, id: "base", baseline: true, metrics: { ...scores, generation_tps: 25 } };
  Object.assign(bench, { state: "complete", busy: false, best_id: "win", baseline_id: "base", run_ids: ["base", "win"],
    target_context: 32768, fit_context: 32768, find_fit: false, results: [baseline, { ...trial, id: "win", metrics: { ...scores, generation_tps: 50 } }] });
  show();
  const offer = lab.node.querySelector(".lab-offer");
  assert.ok(!offer.hidden);
  assert.match(offer.querySelector(".bench-stats").textContent, /50 tok\/sBaseline: 25 tok\/s/);
  const compare = offer.querySelectorAll("button").find((button) => button.textContent === "Compare with baseline");
  compare.click();
  assert.deepEqual(lab.node.querySelectorAll(".model-comparison thead th[data-id]").map((cell) => cell.dataset.id), ["win", "base"]);
  baseline.stale = true;
  show();
  assert.ok(compare.hidden);
  assert.doesNotMatch(offer.textContent, /25 tok\/s/);
});

test("A manual comparison survives the first result of this run but not the next run", (t) => {
  const { lab, bench, show } = setup(t);
  const old = { objective: "optimize", run_id: "previous", id: "old", metrics: { generation_tps: 23 } };
  bench.results = [old];
  bench.run_ids = [];
  show();
  const comparison = lab.node.querySelector(".model-comparison");
  const selected = () => comparison.querySelectorAll("thead th[data-id]").map((cell) => cell.dataset.id);
  const input = comparison.querySelector("input");
  input.checked = true;
  input.dispatchEvent(new Event("change"));
  assert.deepEqual(selected(), ["old"]);
  bench.results.unshift({ ...old, run_id: bench.run_id, id: "first" });
  bench.run_ids.push("first");
  show();
  assert.deepEqual(selected(), ["old"]);
  bench.run_id = "next";
  bench.run_ids = [];
  show();
  assert.deepEqual(selected(), []);
});

test("A worker transition keeps the trial filter and selection until the host changes", (t) => {
  const { data, lab, bench, live, show } = setup(t);
  bench.results = [{ objective: "optimize", run_id: bench.run_id, id: "measured", metrics: { generation_tps: 23 } }];
  bench.run_ids = ["measured"];
  show();
  const filter = lab.node.querySelectorAll("select").find((item) => item.getAttribute("aria-label") === "Filter benchmark results");
  filter.value = "run";
  filter.dispatchEvent(new Event("change"));
  const selected = () => lab.node.querySelector(".lab-trial input");
  selected().checked = true;
  selected().dispatchEvent(new Event("change"));
  Object.assign(data, { version: "v1", effective: { context: 12345 }, state: "ready" });
  show();
  assert.equal(filter.value, "run");
  assert.ok(selected().checked);
  Object.assign(data, { version: null, effective: {}, state: "stopped" });
  show();
  assert.ok(!live.hidden && selected().checked);
  data.device_id = "other";
  show();
  assert.equal(filter.value, "all");
  assert.ok(!selected().checked);
});

test("The Local models jump opens and focuses Benchmarks; polling clears stale ETA and stops when hidden", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  const data = snapshot();
  const panel = document.createElement("section");
  document.body.append(panel);
  const tab = createLocalInference(panel);
  t.after(() => { tab.hide(); panel.remove(); });
  let calls = 0, offline = false;
  t.mock.method(globalThis, "fetch", async (url) => {
    if (url.endsWith("/devices")) return Response.json({ devices: [] });
    calls++;
    return offline ? Response.json({}, { status: 503 }) : Response.json(data);
  });
  tab.show();
  await idle();
  const jump = panel.querySelector("#local-benchmark-jump");
  const area = panel.querySelector("#local-benchmarks");
  area.open = false;
  assert.match(jump.textContent, /Benchmarks · Running/);
  jump.click();
  assert.equal(document.activeElement, area.firstElementChild);
  assert.ok(area.open);
  const clock = area.querySelector(".bench-timing");
  assert.match(clock.textContent, /timing samples/);
  offline = true;
  t.mock.timers.tick(1500);
  await idle();
  assert.ok(jump.hidden);
  assert.doesNotMatch(clock.textContent, /timing samples/);
  offline = false;
  panel.querySelector("#local-refresh").click();
  await idle();
  assert.ok(!jump.hidden);
  assert.match(clock.textContent, /timing samples/);
  tab.hide();
  const before = calls;
  t.mock.timers.tick(30000);
  await idle();
  assert.equal(calls, before);
});
