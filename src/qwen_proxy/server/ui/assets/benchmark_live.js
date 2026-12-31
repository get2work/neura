import { benchmarkGraphs } from "./device_graphs.js";
import { el, fill, fmtInt, fmtTime, plural, setText } from "./dom.js";
import { contextUsage } from "./model_comparison.js";
import { optionSummary } from "./trial_options.js";

const STAGES = {
  __proto__: null,
  preparing: ["Prepare", "Preparing the benchmark"],
  loading: ["Load", "Loading the model"],
  calibrating: ["Calibrate", "Calibrating the prompt"],
  context: ["Long prompt", "Testing long-prompt retention"],
  checks: ["Checks", "Running answer checks"],
  speed: ["Generate", "Measuring generation"],
  saving: ["Save", "Saving results"],
  unloading: ["Unload", "Unloading the model"],
  restoring: ["Restore", "Restoring the original server"],
  cancelling: ["Cancel", "Cancelling the benchmark"],
};
const join = (...parts) => parts.filter(Boolean).join(" · ");
const count = (n) => Number.isSafeInteger(n) && n >= 0;
const positive = (n) => count(n) && n > 0;
const sequence = (index, total) => positive(index) && positive(total) && index <= total;
const tokens = (n) => `${fmtInt(n)} tokens`;
const line = (className) => el("div", { class: className });

function duration(ms) {
  if (!count(ms)) return "Not reported";
  const seconds = Math.floor(ms / 1000);
  const minutes = Math.floor(seconds / 60);
  return [minutes >= 60 && `${Math.floor(minutes / 60)} h`, minutes > 0 && `${minutes % 60} min`, `${seconds % 60} s`].filter(Boolean).join(" ");
}

// This is a map of possible work, not a checklist. A cached or skipped trial may bypass stages.
function stageMap(objective, phase, stage) {
  if (!STAGES[stage]) return [];
  const optimize = objective === "optimize";
  const search = optimize && phase === "search";
  const possible = new Set(["preparing", stage]);
  if (objective !== "mcp") {
    for (const key of ["loading", "unloading", "restoring"]) possible.add(key);
    if (optimize || objective === "context") {
      possible.add("calibrating");
      possible.add("context");
    }
    if (objective !== "context" && !search) possible.add("speed");
  }
  if (objective === "mcp" || optimize && !search) possible.add("checks");
  if (!search) possible.add("saving");
  return Object.keys(STAGES).filter((name) => possible.has(name));
}

function createTiming() {
  const elapsed = el("dd");
  const stage = el("dd");
  const remaining = el("dd");
  const finish = el("dd");
  const scope = el("dt");
  const finishLabel = el("dt");
  const basis = line("bench-caption");
  const node = el("div", { class: "bench-timing num" }, el("dl", {},
    el("div", {}, el("dt", { text: "Run elapsed" }), elapsed), el("div", {}, el("dt", { text: "In this stage" }), stage),
    el("div", {}, scope, remaining), el("div", {}, finishLabel, finish)), basis);
  let snapshot, received;
  function update(p, stopping) {
    // Edits can redraw the last snapshot between polls. Keep its original estimated finish.
    if (snapshot !== p) {
      received = Date.now();
      snapshot = p;
    }
    const { eta_scope, eta_ms, eta_samples, eta_basis } = p;
    const phase = eta_scope === "phase";
    const source = eta_basis === "current" ? "this run" : eta_basis === "history" ? "past runs" : "";
    const known = !stopping && (phase || eta_scope === "run") && count(eta_ms) && source && positive(eta_samples)
      && Number.isFinite(new Date(received + eta_ms).getTime());
    setText(elapsed, duration(p.elapsed_ms));
    setText(stage, duration(p.stage_elapsed_ms));
    const estimate = known ? `Est. ${phase ? "phase" : "run"}` : "Est.";
    setText(scope, `${estimate} remaining`);
    setText(finishLabel, `${estimate} finish · local`);
    setText(remaining, known ? duration(Math.ceil(eta_ms / 1000) * 1000) : "Not available");
    setText(finish, known ? fmtTime(received + eta_ms) : "Not available");
    setText(basis, known ? `${phase ? "This phase only" : "Whole run"} · Based on ${plural(eta_samples, "timing sample")} from ${source}.`
      : stopping ? "" : p.elapsed_ms == null ? "This host hasn’t reported timing yet." : "No reliable estimate yet. Trial times can vary with context and settings.");
  }
  return { node, update };
}

function createPhaseBar() {
  const caption = line("bench-phase");
  const amount = el("strong");
  const bar = el("progress", { max: 100 });
  const node = el("div", { class: "bench-progress num" }, el("div", { class: "toolbar" }, caption, amount), bar);
  function update(p) {
    const { completed, total, percent } = p;
    const limit = p.total_is_limit === true || p.phase === "search";
    const phase = p.phase === "search" ? "Fit probes" : p.phase === "screen" ? "Preliminary screens" : "Trials";
    const units = positive(total) && count(completed) && completed <= total;
    const measured = units && !limit && Number.isFinite(percent) && percent >= 0 && percent <= 100
      && Math.abs(percent - completed * 100 / total) < 0.51 && (percent < 100 || completed === total);
    const label = `${phase} · This phase`;
    bar.title = "Counts finished units, including skipped or reused trials. Not a token count or a measure of time remaining.";
    setText(caption, join(label, units ? `${completed} of ${limit ? "up to " : ""}${total} finished` : "Progress not reported"));
    setText(amount, measured ? `${fmtInt(+percent.toFixed(1))}%` : limit ? "Variable length" : "");
    bar.setAttribute("aria-label", label);
    bar.setAttribute("aria-valuetext", join(caption.textContent, amount.textContent));
    if (measured) bar.setAttribute("value", percent);
    else bar.removeAttribute("value");
  }
  return { node, update };
}

function trialDevice(data, settings, restoring, runtime) {
  const { hardware, engine, accelerator } = data;
  const worker = restoring ? { engine: engine || data.settings.engine, accelerator: accelerator || data.settings.accelerator }
    : settings ?? data;
  const cpu = worker.accelerator === "cpu";
  const gpu = ["cuda", "metal", "rocm", "vulkan"].includes(worker.accelerator);
  const devices = hardware?.gpu_devices;
  // The host's first GPU may belong to a different runtime.
  const card = Array.isArray(devices) && devices.length
    ? devices.find((device) => Array.isArray(device?.runtimes) && device.runtimes.includes(worker.accelerator))?.name : hardware?.gpu;
  return join(runtime({ engine: worker.engine, accelerator: cpu || gpu ? worker.accelerator : null }),
    cpu ? hardware?.cpu : gpu ? card : "Accelerator not reported");
}

export function createBenchmarkLive({ cancel, remote, withTarget, goal, runtime, settingsText, tuningText }) {
  const title = line("bench-title");
  const model = el("strong", { class: "bench-model" });
  const variant = line("bench-variant");
  const task = line("bench-task");
  const message = line("panel-sub");
  const stages = el("ol", { class: "bench-stages", "aria-label": "Possible benchmark stages" });
  const progress = createPhaseBar();
  const timing = createTiming();
  const readings = benchmarkGraphs();
  const means = line("bench-caption");
  const dashboard = el("div", { class: "bench-dashboard", "aria-live": "off" }, progress.node, timing.node,
    el("div", { class: "bench-sensors" }, el("span", { class: "bench-caption", text: "Host now · Recent refreshes, newest on the right" }), readings.node, means));
  const setup = line("bench-caption");
  const node = el("section", { role: "status", "aria-atomic": "false", class: "bench-live" },
    el("div", { class: "toolbar" }, title, cancel), model, variant, task, message, stages, dashboard, setup);
  let lastStage;
  function update(data) {
    const bench = data?.benchmark || {};
    const { objective, state } = bench;
    const p = bench.progress || {};
    const active = state === "running" || state === "cancelling";
    const optimize = objective === "optimize";
    const stopping = state === "cancelling" || p.stage === "cancelling";
    const restoring = p.stage === "restoring";
    const stage = stopping && !restoring && p.stage !== "unloading" ? "cancelling" : p.stage;
    const showTrial = active && !restoring && !stopping;
    const { index, total, model_index, model_total, phase, settings } = p;
    const unit = phase === "search" ? "Fit probe" : phase === "screen" ? "Preliminary screen" : "Trial";
    const limit = p.total_is_limit === true || phase === "search";
    const trial = sequence(index, total) && `${unit} ${index} of ${limit ? "up to " : ""}${total}`;
    const queue = sequence(model_index, model_total) && `Model ${model_index} of ${model_total}`;
    const device = active && join(!remote && "This proxy", trialDevice(data, settings, restoring, runtime));
    const records = !active && Array.isArray(bench.run_ids) && bench.run_ids.length > 0 && plural(bench.run_ids.length, "result");
    const name = join(goal(objective) || "Benchmark", device, records, !active && count(p.elapsed_ms) && `Elapsed: ${duration(p.elapsed_ms)}`);
    node.hidden = !data || !state || state === "idle" || state === "unavailable";
    node.classList.toggle("is-active", active);
    setText(title, node.hidden ? "" : withTarget(name));
    const reports = Array.isArray(bench.models) ? bench.models : [];
    const savedModel = data?.settings.model || reports[0]?.model || data?.model_id;
    const report = positive(model_index) && reports[model_index - 1];
    const trialModel = p.model || report?.model || (model_index > 1 ? "" : savedModel);
    setText(model, !active ? "" : restoring ? savedModel : showTrial ? join(queue, trialModel) : "");
    const { kv_k, kv_v, ...other } = settings?.tuning ?? {};
    const kv = (kv_k || kv_v || settings?.engine === "llama" && settings.tuning) && `Requested KV (K/V): ${kv_k || "Auto"}/${kv_v || "Auto"}`;
    setText(variant, showTrial ? join(trial, positive(p.context) && tokens(p.context), kv, settingsText(settings), tuningText({ tuning: other })) : "");
    const step = p.stage_total > 1 && sequence(p.stage_index, p.stage_total) && `${p.stage_index} of ${p.stage_total}`;
    const current = objective === "mcp" && stage === "checks" ? "Checking MCP readiness" : STAGES[stage]?.[1];
    setText(task, active ? join(current || "Benchmark running", showTrial && step) : "");
    const diagnostic = state === "error" && (remote || !bench.message) ? "Benchmark failed. Check Neura on the host device for details."
      : remote ? "" : active ? !stopping && (!current || stage === "checks") && p.message : bench.message;
    message.className = state === "error" ? "inline-error" : "panel-sub";
    setText(message, !node.hidden && diagnostic || "");
    const key = active && JSON.stringify([stage, objective, phase]);
    if (lastStage !== key) {
      lastStage = key;
      fill(stages, active && stageMap(objective, phase, stage).map((item) =>
        el("li", { "aria-current": item === stage ? "step" : null, text: STAGES[item][0] })));
    }
    dashboard.hidden = !active;
    readings.update(active ? data : null);
    setText(means, showTrial && (optimize || objective === "context") ? contextUsage(p) : "");
    timing.update(active ? p : {}, stopping || restoring || !active);
    progress.update(showTrial ? p : {});
    progress.node.hidden = restoring || stopping;
    // Top-level estimates belong only to the primary model, not the last trial in progress.
    const fit = !active ? bench : showTrial && (report || model_index === 1 && bench);
    setText(setup, optimize && !node.hidden ? join(positive(bench.target_context) && `Requested: ${tokens(bench.target_context)}`,
      count(fit?.estimated_safe) && `Estimated safe: ${tokens(fit.estimated_safe)}`,
      positive(fit?.fit_context) && `Largest tested fit: ${tokens(fit.fit_context)}`,
      (bench.quick_context || bench.resume || bench.tune_kv) && optionSummary(bench),
      count(bench.reused) && (bench.resume || bench.reused > 0) && `Reused: ${plural(bench.reused, "trial")}`) : "");
  }
  return { node, update };
}
