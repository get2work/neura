// The Local tab owns polling and device selection. This view never probes a host on its own.
import { ask } from "./asking.js";
import { openDialog } from "./dialog.js";
import { badge, el, fill, fmtBytes, fmtFull, fmtInt, plural, setBadge, setText } from "./dom.js";
import { stopOnly } from "./local_devices.js";
import { button, outcome } from "./setup_parts.js";

export const ASSISTANCE = "Settings → Models & answers → Local assistance";
const GOALS = {
  generation: "Generation speed", prompt: "Prompt processing", throughput: "Throughput", quality: "Quality (weight bits)",
  model: "Model size", context: "Context retention", sustained: "Sustained performance", power: "Power efficiency",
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
  peak_swap_gb: ["Peak swap", " GiB"], peak_power_w: ["Peak power", " W"], peak_temperature_c: ["Peak temperature", " °C"],
  peak_cpu_percent: ["Peak CPU", "%"], peak_gpu_percent: ["Peak GPU", "%"],
};
const known = (value) => Number.isFinite(value) && value >= 0;
const measure = (value, unit = "") => known(value) ? `${fmtInt(value)}${unit}` : "Unavailable";
const note = (text) => el("p", { class: "panel-sub", text });
const toolbar = (...items) => el("div", { class: "toolbar" }, items);
const context = (value) => known(value) ? `${fmtInt(value)} tokens` : "";
const runtime = ({ engine, accelerator, version }) => [ENGINES[engine] || engine, version,
  accelerator === "auto" ? "Automatic accelerator" : accelerator?.toUpperCase()].filter(Boolean).join(" · ");
const describe = (row) => [runtime(row), row.quant, context(row.context)].filter(Boolean).join(" · ");
const goal = (name) => GOALS[name] || name;

function picker(label, options, onchange) {
  const select = el("select", { class: "select", "aria-label": label, onchange },
    options.map(([value, text]) => el("option", { value, text })));
  select.value = options[0][0];
  return select;
}

const SOURCES = { __proto__: null, managed: "Managed by Neura", huggingface: "Hugging Face cache", folder: "Local folder" };

const validId = (value) => typeof value === "string" && /^[a-f0-9]{32}$/.test(value);

function inventoryRow(item, select) {
  const files = Array.isArray(item.files) ? item.files.length : item.files;
  const state = item.complete == null ? "Unknown" : item.complete ? "Complete" : "Incomplete";
  const details = [item.location, runtime(item), item.quant, item.revision && `Revision ${item.revision}`, known(files) && plural(files, "file"),
    known(item.bytes) && fmtBytes(item.bytes), item.projector != null && `Projector: ${item.projector === true ? "Yes" : item.projector || "No"}`];
  const use = button("Use model", () => select(row, use), "btn btn-small btn-primary");
  const remove = button("Remove model", () => select(row, remove), "btn btn-small btn-danger");
  const source = SOURCES[item.source];
  const valid = source && validId(item.id);
  use.hidden = !(valid && item.usable === true && item.complete === true && item.settings);
  remove.hidden = !(valid && item.source !== "folder" && item.removable === true);
  const label = [item.repo, item.settings?.model_file, item.quant, item.revision, source, item.location].filter(Boolean).join(" · ");
  for (const action of [use, remove]) action.setAttribute("aria-label", action.textContent + ": " + label);
  use.title = "Load a draft without saving or starting the server.";
  const actions = toolbar(use, remove);
  actions.hidden = use.hidden && remove.hidden;
  const node = el("li", { class: "lab-model" }, el("div", {},
    toolbar(el("strong", { text: item.repo }), badge(state, item.complete ? "ok" : "unknown"), source && badge(source, "outline")),
    note(details.filter(Boolean).join(" · ")), item.reason && note(item.reason),
    Array.isArray(item.files) && item.files.length > 0 && el("details", {}, el("summary", { text: "File names" }), note(item.files.join("\n")))),
    actions);
  const row = { node, item, use, remove };
  return row;
}

function createInventory(select, remote, onUse) {
  const heading = el("h3");
  const hint = note();
  const list = el("ul", { class: "lab-list small" });
  const node = el("section", { id: "local-inventory", tabindex: "-1", "aria-label": "Model inventory" }, heading, hint, list);
  let previous, rows = [];
  function update(items, reset) {
    const key = JSON.stringify(items);
    if (previous === key && !reset) return;
    previous = key;
    rows = Array.isArray(items) ? items.map((item) => inventoryRow(item, select)) : [];
    setText(heading, rows.length ? `Model inventory · ${plural(rows.length, "entry", "entries")}` : "Model inventory");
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

function reviewRemoval(item, preview) {
  if (!preview || preview.id !== item.id || preview.source !== item.source || preview.repo !== item.repo || preview.revision !== item.revision
    || typeof preview.scope !== "string" || !preview.scope.trim() || !validId(preview.offer)
    || !Number.isSafeInteger(preview.files) || preview.files < 1 || !Number.isSafeInteger(preview.bytes) || preview.bytes < 0) {
    throw new Error("The removal preview no longer matches. Refresh the inventory.");
  }
  return new Promise((resolve) => {
    openDialog("Remove model from this computer?", (dlg) => {
      const cancel = button("Cancel", dlg.close);
      const yes = button("Confirm removal", () => {
        yes.disabled = true;
        resolve(true);
        dlg.close();
      }, "btn btn-primary btn-danger");
      dlg.dialog.addEventListener("close", () => resolve(false));
      const body = [el("p", { class: "setup-question" }, el("strong", { text: item.repo }), " · ", SOURCES[item.source],
        item.location && [" · ", item.location], el("br"), "Revision ", item.revision, " · ", describe(item),
        item.settings?.model_file && [el("br"), item.settings.model_file]),
        el("p", { class: "setup-question" }, el("strong", { text: `${plural(preview.files, "file")} · ${fmtBytes(preview.bytes)} (${fmtInt(preview.bytes)} bytes)` })),
        el("p", { class: "setup-question", text: preview.scope }),
        el("p", { class: "setup-question", text: "Close other apps using this cache first. They may need to download the model again." })];
      return { body, actions: [cancel, yes], focus: cancel };
    });
  });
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
  const status = el("dl", { class: "lab-readings num" }, READINGS.map(([, label, , title], i) => el("div", { title }, el("dt", { text: label }), cells[i])));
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
      hw?.unified && "CPU and GPU share unified memory; there is no separate VRAM pool.",
      "Missing readings are not zero. If pressure or swap rises, reduce context or try a smaller model."].filter(Boolean).join(" "));
    READINGS.forEach(([key, , unit], i) => setText(cells[i], key === "vram_used_gb" && hw?.unified ? "Shared RAM" : measure(telemetry?.[key], unit)));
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
  const value = metrics?.[key];
  return key === "cache_hit_rate" && known(value) ? value * 100 : value;
}

function settingsText(settings) {
  return [known(settings?.concurrency) && `Concurrency: ${settings.concurrency}`,
    Number.isInteger(settings?.gpu_layers) && `GPU layers: ${settings.gpu_layers === -1 ? "Auto" : settings.gpu_layers}`].filter(Boolean).join(" · ");
}

function resultRow(row, metric, peak, best) {
  const { metrics } = row;
  const value = reading(metrics, metric);
  const [, unit] = METRICS[metric];
  const facts = Object.entries(METRICS).map(([key, [label, suffix]]) => {
    const n = reading(metrics, key);
    return known(n) && `${label}: ${measure(n, suffix)}`;
  });
  if (typeof metrics?.retained === "boolean") facts.push(`Retained: ${metrics.retained ? "Yes" : "No"}`);
  const label = [goal(row.objective), describe(row)].filter(Boolean).join(" · ");
  const details = el("details", { "data-id": row.id }, el("summary", { text: label }),
    note([fmtFull(row.at), row.repo, row.revision, settingsText(row.settings)].filter(Boolean).join(" · ")),
    note(facts.filter(Boolean).join(" · ") || "No measurements reported."));
  const meter = known(value) && peak > 0 && el("meter", { class: "usage-meter", max: peak, value, "aria-hidden": "true" });
  return el("li", { class: "lab-trial" }, details,
    el("div", { class: "lab-score num" }, row.stale ? badge("Stale", "warn") : row.validated === false ? badge("Unverified", "warn") : row === best && badge("Recommended", "ok"),
      meter, el("strong", { text: measure(value, unit) })));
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

function identity(data) {
  const hw = data.hardware || {};
  // A new sample of free memory or disk space doesn't mean a new device.
  return JSON.stringify([data.host, data.device, data.host_id, data.device_id, data.settings, data.model_id,
    hw.platform, hw.arch, hw.os_version, hw.cpu, hw.ram_gb, hw.gpu, hw.vram_gb, hw.driver_version,
    data.engine, data.accelerator, data.version, data.revision, data.effective]);
}

const STARTUP = "Startup may install or update a private runtime and download tens of GB of weights. Check free space, data costs and model license terms.";
function question(action, data, objective, best) {
  const { settings } = data;
  const model = [settings.model || data.model_id, describe(settings)].filter(Boolean).join(" · ");
  const warning = settings.memory_override ? " Memory checks are overridden. This can freeze the host." : "";
  if (action === "restart") return ["Restart the managed server?", `Stop the running server and start ${model} with the saved settings. ${STARTUP}${warning}`, "Restart server"];
  if (action === "restore") return ["Restore the previous setup?", `Replace the saved settings with the last working setup, stop any managed server and start the restored model now. Automatic start, automatic updates and memory override will be off. ${STARTUP}`, "Restore setup"];
  if (action === "download") return ["Download model files?", `Stop any managed server and download weights for ${model}. The server will stay stopped. This can transfer tens of GB. Check disk space, data costs and model license terms.`, "Download files"];
  if (action === "benchmark/apply") {
    const choice = [best.repo || settings.model || data.model_id, describe(best), settingsText(best.settings)].filter(Boolean).join(" · ");
    return ["Apply the recommendation?", `Stop the current server and restart offline with ${choice}. Save these settings only after startup checks pass. If they fail, the proxy will try to restore the previous server.${warning}`, "Apply settings"];
  }
  if (action === "benchmark") return ["Run a local benchmark?", `${goal(objective)} · ${model}. Synthetic prompts will use the managed server offline. Trials interrupt local chat and may restart the server. Results are not applied automatically.${warning}`, "Run benchmark"];
}

function describeProgress(bench) {
  const { index, total, context: size, message } = bench.progress ?? {};
  return [...new Set([goal(bench.objective), known(index) && total > 0 && `Trial ${index} of ${total}`, context(size),
    message, bench.message].filter(Boolean))].join(" · ");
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
  const help = note();
  const removal = outcome();
  const told = outcome();
  const performance = button("Find Maximum Performance", () => submit("benchmark", "generation"), "btn btn-primary");
  const capacity = button("Find Maximum Context", () => submit("benchmark", "context"));
  const objective = picker("Benchmark objective", Object.entries(GOALS));
  const run = button("Run benchmark", () => submit("benchmark", objective.value));
  const cancel = button("Cancel benchmark", () => submit("benchmark/cancel"));
  const apply = button("Apply recommendation", () => submit("benchmark/apply"));
  const recommendation = el("span");
  const offer = toolbar(recommendation, apply);
  const history = createHistory();
  let trialState;
  const trials = el("details", { class: "lab-bench" }, el("summary", {}, "Benchmarks ", status),
    el("div", { class: "local-stack" }, progress, cancel, help,
      toolbar(performance, capacity, el("span", { class: "spacer" }), objective, run), offer, history.node));
  const node = el("section", { class: "card local-lab local-stack", "aria-label": "Models, host activity and benchmarks", hidden: true },
    inventory.node, removal.node, monitor.node, controls, told.node, trials);
  progress.setAttribute("role", "status");
  offer.classList.add("small");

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
    const ready = managed && data.state === "ready" && data.verified === true;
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
    performance.disabled = capacity.disabled = run.disabled = objective.disabled = blocked || !ready || unavailable;
    cancel.hidden = !testing;
    cancel.disabled = busy || refreshing || changed || !managed || bench?.state !== "running";
    apply.disabled = blocked || !ready || unavailable || !best;
    setText(help, restricted ? "Run and apply benchmarks on the host computer for this selection."
      : changed ? "Save or discard changes before using these controls."
      : unavailable ? "Benchmarks unavailable."
        : testing ? "Wait for the benchmark to finish before changing the server."
          : !ready ? "Start a managed server and wait for verified inference to run benchmarks."
            : waiting ? "Wait for active and queued requests to finish."
              : "Test generation speed or context retention, or choose a different objective. Trials can interrupt local chat.");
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
    const options = { timeout: 60000, shouldSend: current, retryToken: false };
    let sent = false;
    busy = true;
    sync();
    try {
      removal.say("Checking model files…");
      const preview = await post("/local/remove/preview", { id: item.id }, options);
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

  async function submit(action, selected) {
    if (busy || !data) return;
    const control = { detect, restart, download, restore, benchmark: run, "benchmark/cancel": cancel, "benchmark/apply": apply }[action];
    sync();
    if (control.disabled) return;
    const before = revision;
    const target = scope;
    const extended = selected === "context" || selected === "sustained";
    const configStamp = data.config_stamp;
    const prompt = question(action, data, selected, best);
    let withdrawn = false;
    const current = () => {
      if (revision === before && !dirty()) return true;
      withdrawn = true;
      told.say("The setup or server changed. Review it before trying again.", "error");
      return false;
    };
    busy = true;
    let sent = false;
    try {
      told.say("");
      if (prompt && (!await ask(prompt[0], withTarget(prompt[1]), prompt[2]) || !current())) return;
      if (extended) {
        const warning = `${goal(selected)} can use large amounts of memory and power for a long time. The host may heat up, swap or become unresponsive. Save your work first.`;
        if (!await ask("Allow an extended trial?", withTarget(warning), "Run extended trial") || !current()) return;
      }
      const body = action === "benchmark" ? { confirm: true, objective: selected, extended }
        : action === "benchmark/apply" ? { confirm: true, id: best.id } : prompt ? { confirm: true } : {};
      if (prompt && configStamp !== undefined) body.config_stamp = configStamp;
      sent = true;
      sync();
      told.say("Sending request…");
      await post(`/local/${action}`, body, { timeout: 60000, shouldSend: current, retryToken: false });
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
    best = rows.find((row) => row.id && row.id === bench.best_id && !row.stale && row.validated !== false);
    const key = identity(data);
    const reset = scope !== key;
    scope = key;
    const stamp = JSON.stringify([scope, data.config_stamp, data.state, data.verified, data.active, data.queued, data.can_restore, bench.state, bench.busy, best, dirty(),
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
    if (reset || state !== trialState) {
      if (bench.busy || ["running", "cancelling", "error"].includes(state)) trials.open = true;
      else if (reset) trials.open = state === "complete" && rows.length > 0;
      trialState = state;
    }
    status.hidden = !state;
    setBadge(status, state.charAt(0).toUpperCase() + state.slice(1), { running: "accent", error: "bad", complete: "ok", cancelling: "warn" }[state]);
    const description = state === "idle" ? "" : describeProgress(bench);
    setText(progress, state === "running" ? withTarget(description) : description);
    progress.hidden = !progress.textContent;
    progress.className = state === "error" ? "inline-error" : "panel-sub";
    offer.hidden = !best;
    setText(recommendation, best ? `Recommended for ${goal(best.objective)}: ${describe(best)}` : "");
    history.update(rows, best, reset);
    sync();
  }
  return { node, update };
}
