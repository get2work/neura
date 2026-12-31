// The Local tab owns polling and device selection. This view never probes a host on its own.
import { ask } from "./asking.js";
import { field, openDialog } from "./dialog.js";
import { badge, el, fill, fmtBytes, fmtFull, fmtInt, plural, setBadge, setText } from "./dom.js";
import { stopOnly } from "./local_devices.js";
import { addGuide } from "./local_options.js";
import { contextUsage, createComparison, measure, promptTested, rankingSummary, trialNotes, TRIAL_METRICS, trialMetric } from "./model_comparison.js";
import { createTrialOptions, optionSummary, sameTrials, supportsOptions, trialPlan } from "./trial_options.js";
import { button, outcome } from "./setup_parts.js";

// Leave room for the 120 s device relay and Windows worker cleanup on server changes.
export const CONTROL_TIMEOUT = 150000;
export const ASSISTANCE = "Settings → Models & answers → Local assistance";
const GOALS = {
  generation: "Generation speed", prompt: "Prompt processing", throughput: "Throughput", quality: "Quality (weight bits)",
  model: "Model size", context: "Context retention", sustained: "Sustained performance", power: "Power efficiency",
  mcp: "MCP readiness",
};
const ENGINES = { auto: "Auto", llama: "llama.cpp", mlx: "MLX", vllm: "vLLM" };
const READINGS = [
  ["ram_used_gb", "RAM used", " GiB", "Estimated memory in use across the whole host, not just Neura."],
  ["vram_used_gb", "VRAM used", " GiB", "Dedicated GPU memory. A unified GPU shares RAM instead."],
  ["swap_used_gb", "Swap used", " GiB", "Memory backed by disk. If swap keeps growing, reduce context or choose a smaller model."],
  ["cpu_percent", "CPU", "%", "Host CPU utilization. It may take two samples to measure."],
  ["gpu_percent", "GPU", "%", "Utilization reported by the GPU driver. Not all drivers expose it."],
  ["temperature_c", "Temperature", " °C", "GPU temperature where supported. Check thermal status before long trials."],
  ["power_w", "Power", " W", "Power reported by the GPU, not total system draw."],
  ["battery_percent", "Battery", "%", "Charge remaining. Connect power before long benchmarks."],
];
const METRICS = {
  generation_tps: ["Generation", " tok/s"], prompt_tps: ["Prompt", " tok/s"], throughput_tps: ["Throughput", " tok/s"],
  ttft_ms: ["First token", " ms"], total_ms: ["Total time", " ms"], verified_context: ["Verified context", " tokens"],
  prompt_tokens: ["Input tokens"], completion_tokens: ["Output tokens"], cache_hit_rate: ["Cache hit rate", "%"],
  sustained_tps: ["Sustained speed", " tok/s"], weight_bits: ["Weight precision", " bits"], weights_gb: ["Estimated weight size", " GiB"],
  parallel: ["Parallel requests"], repetitions: ["Repetitions"], mean_power_w: ["Mean power", " W"],
  tokens_per_watt: ["Tokens per watt"], peak_ram_gb: ["Peak RAM", " GiB"], peak_vram_gb: ["Peak VRAM", " GiB"],
  peak_gpu_shared_gb: ["Peak shared GPU memory", " GiB"],
  peak_swap_gb: ["Peak swap", " GiB"], peak_power_w: ["Peak power", " W"], peak_temperature_c: ["Peak temperature", " °C"],
  peak_cpu_percent: ["Peak CPU", "%"], peak_gpu_percent: ["Peak GPU", "%"],
  ...TRIAL_METRICS,
};
const known = (value) => Number.isFinite(value) && value >= 0;
const note = (text) => el("p", { class: "panel-sub", text });
const toolbar = (...items) => el("div", { class: "toolbar" }, items);
const context = (value) => known(value) ? `${fmtInt(value)} tokens` : "";
const runtime = ({ engine, accelerator, version }) => [ENGINES[engine] || engine, version,
  accelerator === "auto" ? "Automatic accelerator" : accelerator?.toUpperCase()].filter(Boolean).join(" · ");
const describe = (row) => [runtime(row), row.quant, context(row.context)].filter(Boolean).join(" · ");
const OPTIMIZE = "Optimize for context";
const goal = (name) => name === "optimize" ? OPTIMIZE : GOALS[name] || name;

function picker(label, options, onchange) {
  const select = el("select", { class: "select", "aria-label": label, onchange },
    options.map(([value, text]) => el("option", { value, text })));
  select.value = options[0][0];
  return select;
}

const SOURCES = { __proto__: null, managed: "Managed by Neura", huggingface: "Hugging Face cache", folder: "Local folder" };

const validId = (value) => typeof value === "string" && /^[a-f0-9]{32}$/.test(value);
const shortRevision = (value) => /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/i.test(value) ? value.slice(0, 10) + "…" : value;

function selectionLabel(item) {
  if (item.source !== "managed" || item.engine !== "llama" || item.projector == null) return "";
  return item.projector ? `Vision + ${String(item.projector).toUpperCase()} projector` : "Text only";
}

function sharedWeights(items) {
  const seen = new Set();
  return items.some((item) => {
    if (!selectionLabel(item) || !item.repo || !item.revision || !Array.isArray(item.files)) return false;
    const base = item.projector ? item.files.slice(0, -1) : item.files;
    if (!base.length) return false;
    const key = JSON.stringify([item.repo.toLowerCase(), item.revision, item.quant, base]);
    if (seen.has(key)) return true;
    seen.add(key);
    return false;
  });
}

function inventoryRow(item, select) {
  const selection = selectionLabel(item);
  const files = Array.isArray(item.files) ? item.files.length : item.files;
  const state = item.complete == null ? "Unknown" : item.complete ? "Complete" : "Incomplete";
  const details = [item.location, runtime(item), item.quant, item.revision && `Revision ${shortRevision(item.revision)}`, known(files) && plural(files, "file"),
    known(item.bytes) && fmtBytes(item.bytes), !selection && item.projector != null && `Projector: ${item.projector === true ? "Yes" : item.projector || "No"}`];
  const use = button("Use model", () => select(row, use), "btn btn-small btn-primary");
  const remove = button("Remove model", () => select(row, remove), "btn btn-small btn-danger");
  const source = SOURCES[item.source];
  const valid = source && validId(item.id);
  use.hidden = !(valid && item.usable === true && item.complete === true && item.settings);
  remove.hidden = !(valid && item.source !== "folder" && item.removable === true);
  const label = [item.repo, selection, item.settings?.model_file, item.quant, item.revision, source, item.location].filter(Boolean).join(" · ");
  for (const action of [use, remove]) action.setAttribute("aria-label", action.textContent + ": " + label);
  use.title = "Load a draft without saving or starting the server.";
  const actions = toolbar(use, remove);
  actions.hidden = use.hidden && remove.hidden;
  const node = el("li", { class: "lab-model" }, el("div", {},
    toolbar(el("strong", { text: item.repo }), selection && badge(selection, "outline"), badge(state, item.complete ? "ok" : "unknown"), source && badge(source, "outline")),
    el("p", { class: "panel-sub", text: details.filter(Boolean).join(" · "), title: item.revision }), item.reason && note(item.reason),
    Array.isArray(item.files) && item.files.length > 0 && el("details", {}, el("summary", { text: "File names" }), note(item.files.join("\n")))),
    actions);
  const row = { node, item, use, remove };
  return row;
}

function createInventory(select, remote, onUse) {
  const heading = el("h3");
  const hint = note();
  const shared = note();
  const list = el("ul", { class: "lab-list small" });
  const node = el("section", { id: "local-inventory", tabindex: "-1", "aria-label": "Model inventory" }, heading, shared, hint, list);
  let previous, rows = [];
  function update(items, reset) {
    const key = JSON.stringify(items);
    if (previous === key && !reset) return;
    previous = key;
    rows = Array.isArray(items) ? items.map((item) => inventoryRow(item, select)) : [];
    setText(heading, rows.length ? `Model inventory · ${plural(rows.length, "entry", "entries")}` : "Model inventory");
    shared.hidden = !rows.length || !sharedWeights(items);
    setText(shared, shared.hidden ? "" : "These entries are model selections. Sizes include shared weights. Don’t add them together to estimate disk usage.");
    fill(list, rows.map((row) => row.node));
    list.hidden = !rows.length;
    hint.hidden = false;
    if (!rows.length) setText(hint, Array.isArray(items)
      ? "No downloaded models reported. The repair helper can run separately. Refresh after adding model files."
      : "Inventory unavailable. Refresh to check again.");
  }
  function sync(blocked, changed, choosing, removalHold) {
    if (!rows.length) return;
    let draft = false;
    const hints = new Set();
    for (const { item, use, remove } of rows) {
      const allowed = onUse && !use.hidden && !remote;
      if (allowed) draft = true;
      use.disabled = blocked || changed && !choosing || !allowed;
      const hold = !remove.hidden && removalHold(item);
      remove.disabled = blocked || changed || remove.hidden || Boolean(hold);
      remove.title = hold || "Review files and disk usage before removal.";
      if (hold) hints.add(hold);
    }
    const action = changed && !choosing ? "Save or discard changes before managing models."
      : draft && "“Use model” loads a draft only. Review it before saving or starting.";
    if (choosing && rows.some(({ remove }) => !remove.hidden)) hints.add("Save or discard changes before removing models.");
    setText(hint, remote ? "Open the dashboard on the host computer to select or remove models." : [action, ...hints].filter(Boolean).join(" "));
    hint.hidden = !hint.textContent;
  }
  return { node, update, sync, current: (row) => rows.includes(row) };
}

function review(title, body, label, style = "btn btn-primary") {
  return new Promise((resolve) => {
    openDialog(title, (dlg) => {
      const cancel = button("Cancel", dlg.close);
      const yes = button(label, () => {
        yes.disabled = true;
        resolve(true);
        dlg.close();
      }, style);
      dlg.dialog.addEventListener("close", () => resolve(false));
      return { body, actions: [cancel, yes], focus: cancel };
    });
  });
}

function reviewRemoval(item, preview) {
  if (!preview || preview.id !== item.id || preview.source !== item.source || preview.repo !== item.repo || preview.revision !== item.revision
    || typeof preview.scope !== "string" || !preview.scope.trim() || !validId(preview.offer)
    || !Number.isSafeInteger(preview.files) || preview.files < 1 || !Number.isSafeInteger(preview.bytes) || preview.bytes < 0) {
    throw new Error("The removal preview no longer matches. Refresh the inventory.");
  }
  const body = [el("p", { class: "setup-question" }, el("strong", { text: item.repo }), " · ", SOURCES[item.source],
    item.location && [" · ", item.location], el("br"), "Revision ", item.revision, " · ", describe(item),
    item.settings?.model_file && [el("br"), item.settings.model_file]),
    el("p", { class: "setup-question" }, el("strong", { text: `${plural(preview.files, "file")} · ${fmtBytes(preview.bytes)} (${fmtInt(preview.bytes)} bytes)` })),
    el("p", { class: "setup-question", text: preview.scope }),
    el("p", { class: "setup-question", text: "Close other apps using this cache first. They may need to download the model again." })];
  return review("Remove model from this computer?", body, "Confirm removal", "btn btn-primary btn-danger");
}

function createMonitor(detect) {
  const pressure = el("span", { title: "Normal pressure and stable swap matter more than the amount of RAM in use." });
  const thermal = el("span", { title: "If the host is hot, let it cool before benchmarking." });
  const power = el("span", { class: "small" });
  const queue = el("span", { class: "small num" });
  const whole = el("dt");
  const ram = el("dd");
  const rss = el("dd");
  const helper = el("dd");
  const memory = el("dl", { class: "lab-memory num" }, el("div", {}, whole, ram),
    el("div", { title: "Resident memory of the Neura server process only. Already included in host usage. Model workers and the legacy repair helper run separately." },
      el("dt", { text: "Neura server only" }), rss),
    el("div", { title: "Separate from local chat. Manage in " + ASSISTANCE + "." }, el("dt", { text: "Repair helper" }), helper));
  const cells = READINGS.map(() => el("dd"));
  const readings = READINGS.map(([, label, , title], i) => el("div", { title }, el("dt", { text: label }), cells[i]));
  const status = el("dl", { class: "lab-readings num" }, readings);
  const configured = el("dd");
  const running = el("dd");
  const verified = el("dd");
  const advice = note();
  const details = el("details", {}, el("summary", { text: "Host readings and chat runtime" }),
    el("div", { class: "local-stack" }, status, advice, el("dl", { class: "kv" },
      el("dt", { text: "Chat setup" }), configured, el("dt", { text: "Chat runtime" }), running,
      el("dt", { text: "Verified context" }), verified)));
  const node = el("section", { class: "local-stack" },
    toolbar(el("h3", { text: "Host activity" }), pressure, thermal, power, el("span", { class: "spacer" }), queue, detect), memory, details);
  function condition(node, name, value) {
    node.hidden = !value;
    setBadge(node, value ? `${name}: ${value}` : "", { normal: "ok", warning: "warn", critical: "bad" }[value]);
  }
  function update(data, reset) {
    const { settings, telemetry, benchmark, hardware: hw, assistant } = data;
    if (reset) details.open = false;
    const mac = hw?.platform === "Darwin";
    setText(whole, [mac ? "Whole Mac" : "Whole host", hw?.unified ? "unified memory estimate" : "RAM estimate"].join(" · "));
    whole.title = mac ? "Total RAM minus free and inactive pages. Activity Monitor groups memory differently."
      : "Total RAM minus available memory, including all apps and the operating system.";
    const used = known(telemetry?.ram_used_gb) && measure(telemetry.ram_used_gb, " GiB");
    const available = known(telemetry?.ram_available_gb) && measure(telemetry.ram_available_gb, " GiB available");
    const swap = known(telemetry?.swap_used_gb) && measure(telemetry.swap_used_gb, " GiB swap");
    setText(ram, [used && used + " used" + (known(hw?.ram_gb) ? " of " + measure(hw.ram_gb, " GiB") : ""), available, swap]
      .filter(Boolean).join(" · ") || "Not measured");
    setText(rss, known(telemetry?.neura_rss_mb) ? measure(telemetry.neura_rss_mb, " MiB RSS") : "Not measured");
    setText(helper, [assistant?.state, assistant?.version, assistant?.model].filter(Boolean).join(" · ") || "Not reported");
    setText(advice, ["Host use includes Neura. Server RSS excludes model workers and the repair helper.",
      hw?.unified && "Shared GPU memory is system-wide and already part of RAM, not dedicated VRAM. Do not add it to RAM.",
      "Missing readings are not zero. If pressure or swap rises, reduce context or try a smaller model."].filter(Boolean).join(" "));
    READINGS.forEach(([key, label, unit, title], i) => {
      const shared = key === "vram_used_gb" && hw?.unified;
      setText(readings[i].firstElementChild, shared ? "Shared GPU memory" : label);
      readings[i].title = shared ? "System RAM used by the GPU across the host. Not dedicated VRAM." : title;
      setText(cells[i], measure(telemetry?.[shared ? "gpu_shared_used_gb" : key], unit));
    });
    condition(pressure, "Memory pressure", telemetry?.pressure);
    condition(thermal, "Thermal", telemetry?.thermal);
    setText(power, [telemetry?.on_battery === true && "On battery", telemetry?.power_mode?.replaceAll("_", " ")].filter(Boolean).join(" · "));
    power.hidden = !power.textContent;
    setText(queue, [known(data.active) && measure(data.active, " active"), known(data.queued) && measure(data.queued, " queued")].filter(Boolean).join(" · "));
    queue.hidden = !queue.textContent;
    const managed = settings.mode === "managed";
    setText(configured, managed ? [settings.model || data.model_id, describe(settings)].filter(Boolean).join(" · ")
      : settings.mode === "external" ? ["External", settings.model].filter(Boolean).join(" · ") : "Local chat disabled");
    const effective = data.effective ?? {};
    setText(running, managed && data.state === "ready" ? [runtime(data), context(effective.context), settingsText(effective),
      data.verified ? "Inference verified" : "Unverified", data.revision && `Revision ${data.revision}`].filter(Boolean).join(" · ")
      : settings.mode === "external" ? "External server not verified" : "No ready managed chat server");
    setText(verified, managed && benchmark?.verified_context > 0 ? context(benchmark.verified_context) : "Not measured");
  }
  return { node, update };
}

function reading(metrics, key) {
  if (Object.hasOwn(TRIAL_METRICS, key)) return trialMetric(metrics, key);
  const value = metrics?.[key];
  return key === "cache_hit_rate" && known(value) ? value * 100 : value;
}

function settingsText(settings) {
  return [known(settings?.concurrency) && `Concurrency: ${settings.concurrency}`,
    Number.isInteger(settings?.gpu_layers) && `GPU layers: ${settings.gpu_layers === -1 ? "Auto" : settings.gpu_layers}`].filter(Boolean).join(" · ");
}

function tuningText(settings, saved) {
  const changes = [];
  const was = saved?.tuning ?? {};
  const now = settings?.tuning ?? {};
  for (const key of new Set([...Object.keys(was), ...Object.keys(now)])) {
    if (was[key] !== now[key]) changes.push(`${key.replaceAll("_", " ")}: ${now[key] ?? "Auto"}`);
  }
  return changes.join(" · ");
}

function scoreText(metrics, includeRetention = true) {
  const { generation_tps, quality_passed, quality_total, verified_context, retained } = metrics ?? {};
  return [quality_total > 0 && known(quality_passed) && `Checks: ${quality_passed}/${quality_total}`,
    `Median generation: ${measure(generation_tps, " tok/s")}`,
    includeRetention && retained && verified_context > 0 && `Retained prompt: ${context(verified_context)}`].filter(Boolean).join(" · ");
}

function metricFacts(metrics, fields) {
  return Object.entries(fields).map(([key, [label, unit]]) => {
    const value = reading(metrics, key);
    return known(value) && `${label}: ${measure(value, unit)}`;
  }).filter(Boolean);
}

function trialScore(metrics, includeRetention = true) {
  return [scoreText(metrics, includeRetention), ...metricFacts(metrics, TRIAL_METRICS), trialNotes(metrics),
    known(metrics?.peak_gpu_shared_gb) && `Peak shared GPU memory (part of RAM): ${measure(metrics.peak_gpu_shared_gb, " GiB")}`].filter(Boolean).join(" · ");
}

function measuredWinner(row, { benchmark, settings, engine, accelerator }) {
  const repo = settings.model || benchmark.models?.[0]?.model;
  const { metrics } = row;
  return row.objective === "optimize" && benchmark.objective === "optimize" && benchmark.state === "complete" && !row.reason
    && row.run_id === benchmark.run_id && row.model_index === 1 && benchmark.run_ids?.includes(row.id)
    && row.target_context === benchmark.target_context && row.find_fit === benchmark.find_fit && (!repo || row.repo === repo)
    && row.engine === engine && row.accelerator === accelerator && row.validated === true
    && row.context === row.settings?.context && row.context === benchmark.fit_context
    && row.context <= benchmark.target_context && (benchmark.find_fit || row.context === benchmark.target_context)
    && metrics?.retained === true && !metrics.screening && sameTrials(metrics, benchmark)
    && metrics.verified_context > 0 && metrics.verified_context <= row.context
    && metrics.quality_passed > 0 && metrics.quality_passed <= metrics.quality_total && metrics.generation_tps > 0;
}

function optimizedChoice(best, data) {
  const { settings, benchmark } = data;
  const baseline = benchmark.results.find((row) => row.id === benchmark.baseline_id && row.objective === "optimize"
    && !row.stale && row.validated && row.context === best.context && row.metrics?.retained && !row.metrics.screening);
  const comparison = baseline && (baseline.id === best.id ? "Baseline settings selected"
    : `Baseline at the same window: ${trialScore(baseline.metrics, false)}`);
  const lower = best.context < benchmark.target_context && `Below the requested ${context(benchmark.target_context)}`;
  return [best.repo || settings.model || data.model_id, [describe(best), lower].filter(Boolean).join(" · "), settingsText(best.settings),
    tuningText(best.settings, settings), trialScore(best.metrics), comparison].filter(Boolean);
}

function resultRow(row, metric, peak, best) {
  const { metrics } = row;
  const value = reading(metrics, metric);
  const [, unit] = METRICS[metric];
  const facts = metricFacts(metrics, METRICS);
  const usage = (row.objective === "context" || row.objective === "optimize") && contextUsage(metrics);
  const optimized = row.objective === "optimize";
  const mcp = row.objective === "mcp";
  const readiness = mcp && (Number.isInteger(metrics?.mcp_passed) && metrics.mcp_total > 0
    ? `${metrics.mcp_passed}/${metrics.mcp_total} checks passed` : "Checks unavailable");
  if (mcp) {
    facts.push("Synthetic readiness checks only. No real tools executed.");
    if (metrics?.mcp_version) facts.push(`Check version: ${metrics.mcp_version}`);
    for (const [key, passed] of Object.entries(metrics?.mcp_checks ?? {})) {
      facts.push(`${key.replaceAll("_", " ")}: ${passed === true ? "Pass" : passed === false ? "Fail" : "Not measured"}`);
    }
    if (row.reason) facts.push(row.reason);
  }
  if (Object.hasOwn(metrics ?? {}, "peak_gpu_shared_gb") && !known(metrics.peak_gpu_shared_gb)) facts.push("Peak shared GPU memory: Unavailable");
  if (optimized && !promptTested(metrics)) facts.push("Retained: Not tested");
  else if (typeof metrics?.retained === "boolean") facts.push(`Retained: ${metrics.retained ? "Yes" : "No"}`);
  if (optimized) {
    for (const [key, passed] of Object.entries(metrics?.quality_checks ?? {})) {
      facts.push(`${key.replaceAll("_", " ")}: ${passed ? "Pass" : "Fail"}`);
    }
    if (row.reason) facts.push(row.reason);
  }
  const label = [goal(row.objective), readiness, optimized && row.repo, describe(row)].filter(Boolean).join(" · ");
  const tuning = optimized && [trialNotes(metrics), settingsText(row.settings), row.baseline ? "Baseline" : tuningText(row.settings),
    metrics?.quality_total > 0 && `${metrics.quality_passed}/${metrics.quality_total} checks`].filter(Boolean).join(" · ");
  const details = el("details", { "data-id": row.id }, el("summary", {}, label, tuning && [el("br"), tuning]),
    note([fmtFull(row.at), !optimized && row.repo, row.revision, !optimized && settingsText(row.settings)].filter(Boolean).join(" · ")),
    optimized && note(scoreText(metrics)),
    usage && note(usage),
    note(facts.join(optimized || mcp ? "\n" : " · ") || "No measurements reported."));
  const meter = known(value) && peak > 0 && el("meter", { class: "usage-meter", max: peak, value, "aria-hidden": "true" });
  return el("li", { class: "lab-trial" }, details,
    el("div", { class: "lab-score num" }, row.stale ? badge("Stale", "warn") : row.validated === false ? badge("Unverified", "warn") : row === best && badge("Recommended", "ok"),
      meter, (!mcp || known(value)) && el("strong", { text: measure(value, unit) })));
}

function createHistory() {
  const select = picker("Compare benchmark results by", Object.entries(METRICS).map(([key, [label]]) => [key, label]), draw);
  const heading = el("strong");
  const list = el("ol", { class: "lab-list" });
  const node = el("div", { class: "local-stack small" }, toolbar(heading, el("span", { class: "spacer" }), select), list);
  let rows = [], best, previous;
  function draw() {
    const metric = select.value;
    const peak = Math.max(0, ...rows.map((row) => reading(row.metrics, metric)).filter(known));
    const focused = list.contains(document.activeElement) && document.activeElement.closest("details")?.dataset.id;
    const open = new Set([...list.querySelectorAll("details")].filter((item) => item.open).map((item) => item.dataset.id));
    setText(heading, rows.length ? `Compare trials (${fmtInt(rows.length)})` : "No benchmarks recorded.");
    select.hidden = list.hidden = !rows.length;
    fill(list, rows.map((row) => resultRow(row, metric, peak, best)));
    for (const item of list.querySelectorAll("details")) {
      item.open = open.has(item.dataset.id);
      if (focused && item.dataset.id === focused) item.querySelector("summary").focus({ preventScroll: true });
    }
  }
  function update(results, recommendation, reset) {
    const key = JSON.stringify([results, recommendation?.id]);
    if (!reset && previous === key) return;
    const first = !rows.length;
    previous = key;
    rows = results;
    best = recommendation;
    if (reset || first) {
      fill(list);
      select.value = Object.keys(METRICS).find((key) => rows.some((row) => known(reading(row.metrics, key)))) || "generation_tps";
    }
    draw();
  }
  return { node, update };
}

function readyManaged(data) {
  return data.settings.mode === "managed" && data.state === "ready" && data.verified === true;
}

function strixWorker(data) {
  return readyManaged(data) && data.engine === "llama" && data.accelerator === "vulkan"
    && data.plan?.tuning_target === "strix_halo_395";
}

function optimizerDevice(data, tuning) {
  const strix = strixWorker(data);
  const gpu = strix ? "Detected: Ryzen AI Max+ 395 · Radeon 8060S" : data.hardware?.gpu;
  const engine = strix ? { engine: data.engine, version: data.version } : data;
  return [gpu, runtime(engine), strix && (tuning ? "Vulkan shared-memory trials with KV tuning" : "Vulkan shared-memory trials at the same weight precision")].filter(Boolean).join(" · ");
}

function ranking(data, size) {
  const median = "median generation speed over 3 short prompts.";
  if (!strixWorker(data) || size < 32768) return `Rank by 4 correctness checks, then ${median}`;
  return `Rank by 4 correctness checks, then long-prompt input rate (verified prompt tokens ÷ time to first token), then ${median} `
    + `Skip input rate for fits below ${context(32768)} or if any eligible trial for that model lacks timing.`;
}

function createOptimizer(start, changed, withTarget, remote) {
  const input = el("input", { class: "input num", type: "number", id: "local-target_context", min: 512, max: 1048576,
    step: 1, autocomplete: "off", required: true });
  const target = field("Target context (tokens)", input);
  target.node.querySelector(".inline-error").setAttribute("aria-live", "polite");
  const slider = addGuide(target.node, input, "context", { slider: true,
    help: "Choose the full window for history, prompt and reply. Enter an exact number or use the slider for common sizes.",
    recommendation: "Start with the saved context. Set tuning options back to Auto for more trials. Only Tune KV can override pinned cache precision." });
  const fit = el("input", { type: "checkbox", id: "local-find_fit", "aria-describedby": "local-fit-hint" });
  const check = el("label", { class: "check", for: fit.id }, fit, "Find a fit");
  const options = createTrialOptions(changed, remote);
  const run = button(OPTIMIZE, start, "btn btn-primary");
  const host = note();
  const hint = el("p", { class: "panel-sub", id: "local-fit-hint" });
  run.setAttribute("aria-describedby", `${options.hint.id} ${hint.id}`);
  const node = el("div", { class: "lab-optimizer", role: "group", "aria-label": OPTIMIZE },
    toolbar(target.node, check), toolbar(options.node, el("span", { class: "spacer" }), run), options.hint, hint, host);
  const read = () => ({ target_context: Number(input.value), ...(fit.checked && { find_fit: true }), ...options.read() });
  input.addEventListener("input", changed);
  input.addEventListener("change", changed);
  fit.addEventListener("change", changed);
  let selection;
  function update(data, best) {
    // A worker can stop and restart several times without changing the user's selection.
    const key = JSON.stringify([data.host, data.device, data.host_id, data.device_id, data.settings, data.model_id]);
    if (selection !== key) {
      const bench = data.benchmark;
      // A completed run can outlive its setup. Only a current recommendation belongs to this selection.
      const resume = bench?.objective === "optimize" && (bench.state === "running" || bench.state === "complete" && best)
        && validId(bench.run_id)
        && Number.isInteger(bench.target_context) && bench.target_context >= 512 && bench.target_context <= 1048576
        && typeof bench.find_fit === "boolean";
      input.value = String(resume ? bench.target_context : data.settings.context ?? "");
      fit.checked = Boolean(resume && bench.find_fit);
      options.reset(resume && bench);
      selection = key;
    }
  }
  function sync(data, blocked) {
    const { settings, config_stamp, plan } = data;
    const native = plan?.context?.native;
    const size = Number(input.value);
    const error = !/^\d+$/.test(input.value) || size < 512 || size > 1048576 ? `Enter a whole number from 512 to ${fmtInt(1048576)}.`
      : size < settings.max_tokens ? `Use at least ${context(settings.max_tokens)} to cover Max output.`
        : !fit.checked && native > 0 && size > native ? `The model maximum is ${context(native)}. Choose a smaller target or check Find a fit.` : "";
    target.set(settings.mode === "managed" ? error : "");
    const hold = settings.memory_override ? "Turn off memory override and save before optimizing."
      : typeof config_stamp !== "string" || !/^[a-f0-9]{64}$/.test(config_stamp) ? "Refresh the saved setup before optimizing." : "";
    setText(hint, `${ranking(data, size)} Find a fit tests smaller windows if needed. Review before applying.`);
    const invalid = options.sync(data, blocked, size);
    const device = [!remote && "This proxy", optimizerDevice(data, options.read().tune_kv)].filter(Boolean).join(" · ");
    const notice = "Local chat may pause for a long time. Keep Neura running. You can still use Qwen or other devices.";
    setText(host, withTarget([device, hold || notice].filter(Boolean).join(" · ")));
    input.disabled = fit.disabled = blocked;
    run.disabled = blocked || invalid || Boolean(error || hold) || data.active !== 0 || data.queued !== 0
      || !["idle", "complete", "error", "cancelled"].includes(data.benchmark?.state);
    slider();
  }
  return { node, run, read, update, sync };
}

function identity(data) {
  const hw = data.hardware || {};
  // A new sample of free memory or disk space doesn't mean a new device.
  return JSON.stringify([data.host, data.device, data.host_id, data.device_id, data.settings, data.model_id,
    hw.platform, hw.arch, hw.os_version, hw.cpu, hw.ram_gb, hw.memory_speed_mts, hw.gpu, hw.vram_gb, hw.driver_version,
    data.engine, data.accelerator, data.version, data.revision, data.effective]);
}

const STARTUP = "Startup may install or update a private runtime and download tens of GB of weights. Check free space, data costs and model license terms.";
function queueLabels(data, ids) {
  return ids.map((id) => {
    const item = data.inventory?.find((row) => row.id === id);
    const label = item && [item.repo, selectionLabel(item), item.settings?.model_file, item.quant, SOURCES[item.source], item.location].filter(Boolean).join(" · ");
    return { label, revision: item?.revision };
  });
}

function question(action, data, objective, best, target) {
  const { settings } = data;
  const model = [settings.model || data.model_id, describe(settings)].filter(Boolean).join(" · ");
  const warning = settings.memory_override ? " Memory checks are overridden. This can freeze the host." : "";
  if (action === "restart") return ["Restart the managed server?", `Stop the running server and start ${model} with the saved settings. ${STARTUP}${warning}`, "Restart server"];
  if (action === "restore") return ["Restore the previous setup?", `Replace the saved settings with the last working setup, stop any managed server and start the restored model now. Automatic start, automatic updates and memory override will be off. ${STARTUP}`, "Restore setup"];
  if (action === "download") return ["Download model files?", `Stop any managed server and download weights for ${model}. The server will stay stopped. This can transfer tens of GB. Check disk space, data costs and model license terms.`, "Download files"];
  if (action === "benchmark/apply") {
    const choice = best.objective === "optimize" ? optimizedChoice(best, data)
      : [best.repo || settings.model || data.model_id, describe(best), settingsText(best.settings)].filter(Boolean);
    const order = best.objective === "optimize" && typeof best.metrics.context_priority === "boolean"
      && rankingSummary(data.benchmark.results.filter((row) => row.run_id === best.run_id && row.model_index === 1
        && row.metrics && data.benchmark.run_ids.includes(row.id)));
    return ["Apply the recommendation?", ["Stop the current server and restart offline with:",
      choice.flatMap((line, index) => index ? [el("br"), line] : el("strong", { text: line })), order,
      `Save these settings only after startup checks pass. If they fail, the proxy will try to restore the previous server.${warning}`], "Apply settings"];
  }
  if (objective === "optimize") {
    const device = [optimizerDevice(data, target.tune_kv), settings.quant, settingsText(settings)].filter(Boolean).join(" · ");
    const window = target.find_fit ? "Find a fit adds a limited search for smaller windows, not a guaranteed maximum." : "Use this exact window for final trials.";
    const extra = queueLabels(data, target.model_ids || []);
    return ["Optimize for context?", [
      `Current model: ${settings.model || data.model_id}`,
      device,
      extra.length > 0 && [`${plural(extra.length, "model")} for comparison only:`, extra.map(({ label, revision }) =>
        [el("br"), label, revision && [" · ", el("span", { title: revision, text: shortRevision(revision) })]])],
      [el("strong", { text: `Target: ${context(target.target_context)}` }), el("br"), window],
      ...trialPlan(target, true),
      "Accelerator, concurrency and weight precision stay fixed. Synthetic prompts run locally, offline.",
      `Check retention near the limit. ${ranking(data, target.target_context)}`,
      [el("strong", { text: "Trials interrupt local chat" }), " and may restart the server. Neura restores the original setup."],
      "Only the current model’s winner can be applied, after your review.",
    ], "Run benchmark"];
  }
  if (objective === "mcp") return ["Check MCP readiness?", `${model}. Run five synthetic checks on this managed model. No real tools execute and no settings are applied. Local chat may pause.${warning}`, "Run benchmark"];
  if (action === "benchmark") return ["Run a local benchmark?", `${goal(objective)} · ${model}. Synthetic prompts will use the managed server offline. Trials interrupt local chat and may restart the server. Results are not applied automatically.${warning}`, "Run benchmark"];
}

function describeProgress(bench, remote) {
  const { index, total, context: size, message, phase, settings, model_index, model_total, model } = bench.progress ?? {};
  const optimizing = bench.objective === "optimize";
  const progress = optimizing && !bench.busy && bench.state !== "running" ? [] : [model_index > 0 && model_total > 0 && `Model ${model_index} of ${model_total}`, model,
    index > 0 && total > 0 && `${phase === "search" ? "Fit probe" : phase === "screen" ? "Preliminary screen" : "Trial"} ${index} of ${total}`,
    index > 0 && context(size), optimizing && settingsText(settings), optimizing && tuningText(settings), !remote && message];
  const sizes = optimizing && [bench.target_context > 0 && `Requested: ${context(bench.target_context)}`,
    known(bench.estimated_safe) && `Estimated safe: ${context(bench.estimated_safe)}`,
    bench.fit_context > 0 && `Largest tested fit: ${context(bench.fit_context)}`].filter(Boolean).join(" · ");
  const trial = progress.filter(Boolean).join(" · ");
  const detail = remote ? bench.state === "error" && "Benchmark failed. Check Neura on the host device for details." : bench.message;
  const options = optimizing && (bench.quick_context || bench.resume || bench.tune_kv) && optionSummary(bench);
  const reused = optimizing && Number.isInteger(bench.reused) && (bench.resume || bench.reused > 0) && `Reused: ${plural(bench.reused, "trial")}`;
  const usage = bench.state === "running" && (optimizing || bench.objective === "context") && contextUsage(bench.progress);
  return [goal(bench.objective), sizes, options, reused, trial, !progress.includes(detail) && detail, usage]
    .filter(Boolean).join(optimizing ? "\n" : " · ");
}

export function createLocalLab({ refresh, dirty, modeOnly = () => false, post, remote, withTarget = (text) => text, onUse }) {
  let data, best, previous, scope, revision = 0, busy = false, refreshing = false;
  const detect = button("Detect hardware", () => submit("detect"));
  const monitor = createMonitor(detect);
  const inventory = createInventory(selectModel, remote, onUse);
  const restart = button("Restart server", () => submit("restart"));
  const restore = button("Restore last setup", () => submit("restore"));
  const download = button("Download weights", () => submit("download"));
  const controls = toolbar(restart, restore, download);
  const status = el("span");
  const progress = note();
  const models = note();
  const help = note();
  const removal = outcome();
  const told = outcome();
  const performance = button("Find Maximum Performance", () => submit("benchmark", "generation"));
  const capacity = button("Find Maximum Context", () => submit("benchmark", "context"));
  const objective = picker("Benchmark objective", Object.entries(GOALS), editTarget);
  const mcpHelp = el("p", { class: "panel-sub", id: "local-mcp-hint", role: "status" });
  const recovery = note();
  objective.setAttribute("aria-describedby", mcpHelp.id);
  const run = button("Run benchmark", () => submit("benchmark", objective.value));
  const cancel = button("Cancel benchmark", () => submit("benchmark/cancel"));
  const apply = button("Apply recommendation", () => submit("benchmark/apply"));
  const heading = el("strong");
  const details = el("span", { class: "panel-sub" });
  const recommendation = el("span", { role: "status" }, heading, details);
  const offer = toolbar(recommendation, apply);
  const history = createHistory();
  const comparison = createComparison();
  const optimizer = createOptimizer(() => submit("benchmark", "optimize"), editTarget, withTarget, remote);
  comparison.queue.addEventListener("change", editTarget);
  function editTarget() {
    revision++;
    sync();
  }
  let trialState;
  const trials = el("details", { class: "lab-bench" }, el("summary", {}, "Benchmarks ", status),
    el("div", { class: "local-stack" }, progress, cancel, models, recovery, help, optimizer.node, comparison.queue, offer,
      toolbar(performance, capacity, el("span", { class: "spacer" }), objective, run), mcpHelp, comparison.node, history.node));
  const node = el("section", { class: "card local-lab local-stack", "aria-label": "Models, host activity and benchmarks", hidden: true },
    inventory.node, removal.node, monitor.node, controls, told.node, trials);
  progress.setAttribute("role", "status");
  offer.classList.add("small", "lab-offer");

  function removalHold(item) {
    if (remote || data.can_remove !== true) return "Remove models from the dashboard on the host computer.";
    const { settings, assistant } = data;
    if (settings.mode === "external") return "Save Off and stop the external server before removing models.";
    if (!["off", "stopped"].includes(data.state)) return "Stop the local chat server before removing models.";
    const matches = (repo) => repo && repo.toLowerCase() === item.repo?.toLowerCase();
    const models = data.presets?.find((preset) => preset.id === settings.preset)?.models ?? {};
    const repos = settings.model ? [settings.model] : settings.engine === "auto" ? Object.values(models) : [models[settings.engine]];
    if (item.id === settings.weights_id || item.id === settings.runtime_id || settings.mode === "managed" && repos.some(matches)) {
      return "Choose another chat model or save Off before removing the selected model.";
    }
    const active = assistant?.state && !["off", "stopped"].includes(assistant.state);
    if (assistant?.mode === "external" || active && (!/^[\w.-]+\/[\w.-]+$/.test(assistant.model) || matches(assistant.model))) {
      return "Turn off the repair helper in " + ASSISTANCE + " before removing models it may use.";
    }
    return "";
  }

  function sync() {
    if (!data) return;
    const bench = data.benchmark;
    const managed = data.settings.mode === "managed";
    const ready = readyManaged(data);
    const testing = bench?.busy || bench?.state === "running" || bench?.state === "cancelling";
    const unavailable = !bench || bench.state === "unavailable";
    const changed = dirty();
    const waiting = data.active > 0 || data.queued > 0;
    const occupied = busy || refreshing || testing || waiting || ["starting", "stopping", "downloading"].includes(data.state);
    const restricted = stopOnly(remote, data.settings);
    const blocked = occupied || changed || restricted;
    inventory.sync(occupied, changed, modeOnly(), removalHold);
    detect.disabled = busy || refreshing || changed || testing;
    controls.hidden = !managed && !data.can_restore;
    restart.hidden = !managed;
    download.hidden = !managed || Boolean(data.settings.weights_id);
    restart.disabled = blocked || !managed || data.state !== "ready";
    download.disabled = blocked || download.hidden;
    restore.hidden = !data.can_restore;
    restore.disabled = blocked || restore.hidden;
    performance.disabled = capacity.disabled = objective.disabled = blocked || !ready || unavailable;
    const mcp = objective.value === "mcp";
    const mcpHold = !supportsOptions(bench, remote) ? "Update Neura on the host to check MCP readiness."
      : data.settings.tools !== true ? "Enable Allow tool calls in Advanced safety and save before checking MCP readiness."
        : typeof data.config_stamp !== "string" || !/^[a-f0-9]{64}$/.test(data.config_stamp) ? "Refresh the saved setup before checking MCP readiness." : "";
    setText(mcpHelp, mcp ? mcpHold || "Five synthetic checks. No real tools execute and there’s no recommendation to apply." : "");
    mcpHelp.hidden = !mcp;
    run.disabled = objective.disabled || mcp && Boolean(mcpHold);
    cancel.hidden = !testing;
    cancel.disabled = busy || refreshing || changed || !managed || bench?.state !== "running";
    optimizer.sync(data, objective.disabled);
    comparison.configure(data, remote, optimizer.run.disabled);
    const optimized = best?.objective === "optimize";
    const choice = optimizer.read();
    const mismatch = optimized && (choice.target_context !== bench.target_context || Boolean(choice.find_fit) !== Boolean(bench.find_fit)
      || !sameTrials(choice, bench) || Boolean(choice.resume) !== (bench.resume ?? false));
    apply.disabled = objective.disabled || !best || optimized && (optimizer.run.disabled || mismatch);
    const reset = mismatch ? `Set the target to ${context(bench.target_context)} with Find a fit ${bench.find_fit ? "on" : "off"}. ${optionSummary(bench)}. Or run again.` : "";
    const lines = optimized ? optimizedChoice(best, data) : best ? [describe(best)] : [];
    setText(heading, optimized ? "Recommended for the current model: " : best && `Recommended for ${goal(best.objective)}: `);
    setText(details, [...lines, reset].filter(Boolean).join("\n"));
    setText(help, restricted ? "Run and apply benchmarks on the host computer for this selection."
      : changed ? "Save or discard changes before using these controls."
      : unavailable ? "Benchmarks unavailable."
        : testing ? "Wait for the benchmark to finish before changing the server."
          : !ready ? "Start a managed server and wait for verified inference to run benchmarks."
            : waiting ? "Wait for active and queued requests to finish."
              : "");
    help.hidden = !help.textContent;
  }

  async function selectModel(row, control) {
    if (busy || !data || !inventory.current(row)) return;
    sync();
    if (control.disabled) return;
    const { item } = row;
    removal.say("");
    if (control === row.use) {
      onUse(item);
      return;
    }
    const before = revision;
    const target = scope;
    const current = () => {
      if (before === revision && inventory.current(row) && !dirty() && !removalHold(item)) return true;
      if (target === scope) removal.say("The selection or server changed. Review the inventory before removing files.", "error");
      return false;
    };
    const options = { timeout: CONTROL_TIMEOUT, shouldSend: current, retryToken: false };
    let sent = false;
    busy = true;
    sync();
    try {
      removal.say("Checking model files…");
      const preview = await post("/local/remove/preview", { id: item.id }, { ...options, timeout: 60000 });
      if (!current()) return;
      removal.say("");
      if (!await reviewRemoval(item, preview) || !current()) return;
      removal.say("Moving files to recovery…");
      sent = true;
      const result = await post("/local/remove", { id: item.id, offer: preview.offer, confirm: true }, options);
      if (target === scope && result) {
        refreshing = true;
        removal.say("Model removed. Refreshing inventory…");
      }
    } catch (error) {
      const hint = error.code === "local_busy" && /assistant/i.test(error.message) ? " Check " + ASSISTANCE + "." : "";
      if (target === scope) removal.say(error.message + hint, "error");
    } finally {
      busy = false;
      sync();
      if (sent && target === scope) refresh();
      if (target === scope && document.activeElement === document.body && !document.querySelector("dialog[open]")) {
        (inventory.current(row) && !control.disabled ? control : inventory.node).focus({ preventScroll: true });
      }
    }
  }

  function confirmAction(title, message, label) {
    if (!Array.isArray(message)) return ask(title, withTarget(message), label);
    const [first, ...rest] = message;
    const body = [withTarget(first), ...rest].filter(Boolean).map((line) => el("p", { class: "setup-question" }, line));
    return review(title, body, label);
  }

  async function submit(action, selected) {
    if (busy || !data) return;
    const optimizing = selected === "optimize";
    const control = { detect, restart, download, restore, benchmark: optimizing ? optimizer.run : performance, "benchmark/cancel": cancel, "benchmark/apply": apply }[action];
    sync();
    if (control.disabled || selected === "mcp" && (run.disabled || objective.value !== "mcp")) return;
    const before = revision;
    const target = scope;
    const extended = optimizing || selected === "context" || selected === "sustained";
    const configStamp = data.config_stamp;
    const reviewTarget = optimizing || action === "benchmark/apply" && best?.objective === "optimize";
    const ids = optimizing ? [...comparison.selected()] : [];
    const choice = reviewTarget ? { ...optimizer.read(), ...(ids.length && { model_ids: ids }) } : null;
    const selection = () => JSON.stringify([optimizer.read(), comparison.selected(), queueLabels(data, ids)]);
    const reviewed = reviewTarget && selection();
    const prompt = question(action, data, selected, best, choice);
    let withdrawn = false;
    const current = () => {
      if (revision === before && !dirty() && (!reviewTarget || reviewed === selection())) return true;
      withdrawn = true;
      told.say("The setup or server changed. Review it before trying again.", "error");
      return false;
    };
    busy = true;
    let sent = false;
    try {
      told.say("");
      if (prompt && (!await confirmAction(...prompt) || !current())) return;
      if (extended) {
        const warning = `${goal(selected)} can use large amounts of memory and power for a long time. The host may heat up, swap or become unresponsive. Save your work first.`;
        const message = optimizing ? [warning, `Target: ${context(choice.target_context)}. Allow for `
          + (choice.quick_context ? "up to 6 screens and 2 final trials per model, or up to 6 regular trials" : "up to 6 variants per model")
          + `${choice.find_fit ? " plus up to 6 fit probes each" : ""}.`,
          "Keep Neura running. You can still use Qwen or other devices."] : warning;
        if (!await confirmAction("Allow an extended trial?", message, "Run extended trial") || !current()) return;
      }
      const body = action === "benchmark" ? { confirm: true, objective: selected, extended, ...choice }
        : action === "benchmark/apply" ? { confirm: true, id: best.id } : prompt ? { confirm: true } : {};
      if (prompt && configStamp !== undefined) body.config_stamp = configStamp;
      sent = true;
      sync();
      told.say("Sending request…");
      const timeout = action === "detect" || action === "benchmark" ? 60000 : CONTROL_TIMEOUT;
      await post(`/local/${action}`, body, { timeout, shouldSend: current, retryToken: false });
      if (target === scope && !withdrawn) {
        refreshing = true;
        told.say("Request accepted. Refreshing status…");
      }
    } catch (error) {
      if (target === scope) told.say(error.message, "error");
    } finally {
      busy = false;
      sync();
      if (sent && target === scope) refresh();
    }
  }

  function update(snapshot) {
    node.hidden = !snapshot?.settings;
    if (node.hidden) {
      data = scope = previous = null;
      revision++;
      return;
    }
    data = snapshot;
    const bench = data.benchmark || {};
    const rows = Array.isArray(bench.results) ? bench.results : [];
    best = rows.find((row) => row.id && row.id === bench.best_id && !row.stale && row.validated !== false
      && bench.objective !== "mcp" && row.objective !== "mcp" && !row.metrics?.screening);
    if (best && (best.objective === "optimize" || bench.objective === "optimize") && !measuredWinner(best, data)) best = null;
    optimizer.update(data, best);
    const key = identity(data);
    const reset = scope !== key;
    scope = key;
    const stamp = JSON.stringify([scope, data.config_stamp, data.state, data.verified, data.active, data.queued, data.can_restore, bench.state, bench.busy, best, dirty(),
      bench.run_id, bench.target_context, bench.fit_context, bench.find_fit, bench.baseline_id, bench.quick_context, bench.resume, bench.tune_kv,
      supportsOptions(bench, remote), data.plan?.context?.native, data.plan?.tuning_target,
      data.can_remove, data.assistant]);
    if (stamp !== previous) revision++;
    previous = stamp;
    if (reset || refreshing) {
      told.say("");
      removal.say("");
    }
    refreshing = false;
    if (reset) objective.value = "generation";
    inventory.update(data.inventory, reset);
    monitor.update(data, reset);
    const state = bench.state || "";
    const reports = Array.isArray(bench.models) ? bench.models : [];
    const interrupted = bench.objective === "optimize" && ["error", "cancelled", "interrupted"].includes(state);
    const stale = !best && !bench.busy && (state === "idle" || state === "complete") && (!bench.objective || bench.objective === "optimize")
      && rows.find((row) => row.objective === "optimize" && row.model_index === 1 && row.stale
        && (state === "idle" || row.run_id === bench.run_id && bench.run_ids?.includes(row.id)
          && !row.metrics?.screening && row.context === bench.fit_context));
    if (reset || state !== trialState) {
      if (bench.busy || interrupted || stale || ["running", "cancelling", "error"].includes(state)) trials.open = true;
      else if (reset) trials.open = state === "complete" && (rows.length > 0 || reports.length > 0);
      trialState = state;
    }
    status.hidden = !state;
    setBadge(status, state.charAt(0).toUpperCase() + state.slice(1), { running: "accent", error: "bad", complete: "ok", cancelling: "warn" }[state]);
    setText(models, reports.map(({ model, estimated_safe, fit_context, reason }) => [model,
      known(estimated_safe) && `Estimated safe: ${context(estimated_safe)}`,
      fit_context > 0 ? `Largest tested fit: ${context(fit_context)}` : !bench.busy && "No fit verified", reason]
      .filter(Boolean).join(" · ")).join("\n"));
    models.hidden = !models.textContent;
    const advice = interrupted || stale ? [interrupted ? "Optimization interrupted." : "Stale trials can’t be applied directly.",
      interrupted && "If the server couldn’t stop, try Stop again on the host before restarting it.",
      stale && state === "idle" && stale.target_context > 0 && `Last target: ${context(stale.target_context)} · Find a fit: ${stale.find_fit ? "On" : "Off"}.`,
      stale && state === "idle" && stale.metrics?.quick_context && `Quick screen: ${context(stale.metrics.quick_context)}.`,
      stale && state === "idle" && stale.metrics?.tune_kv && "KV tuning was on.",
      supportsOptions(bench, remote) && "Verify the original managed model, match the target, options and queue, then select Resume saved trials and optimize again. Only exact matches can be reused."] : [];
    setText(recovery, advice.filter(Boolean).join(" "));
    recovery.hidden = !recovery.textContent;
    const description = state === "idle" && !bench.target_context ? "" : describeProgress(bench, remote);
    setText(progress, state === "running" || state === "error" ? withTarget(description) : description);
    progress.hidden = !progress.textContent;
    progress.className = state === "error" ? "inline-error" : "panel-sub";
    offer.hidden = !best;
    history.update(rows, best, reset);
    comparison.update(rows, bench.run_ids);
    sync();
  }
  return { node, update };
}
