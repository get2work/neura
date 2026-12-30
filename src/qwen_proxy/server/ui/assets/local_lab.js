// The Local tab owns polling and device selection. This view never probes a host on its own.
import { ask } from "./asking.js";
import { badge, el, fill, fmtBytes, fmtFull, fmtInt, plural, setBadge, setText } from "./dom.js";
import { button, outcome } from "./setup_parts.js";

const GOALS = {
  generation: "Generation speed", prompt: "Prompt processing", throughput: "Throughput", quality: "Quality (weight bits)",
  model: "Model size", context: "Context retention", sustained: "Sustained performance", power: "Power efficiency",
};
const ENGINES = { auto: "Auto", llama: "llama.cpp", mlx: "MLX", vllm: "vLLM" };
const READINGS = [
  ["ram_used_gb", "RAM used", " GiB"], ["vram_used_gb", "VRAM used", " GiB"], ["swap_used_gb", "Swap used", " GiB"],
  ["cpu_percent", "CPU", "%"], ["gpu_percent", "GPU", "%"], ["temperature_c", "Temperature", " °C"],
  ["power_w", "Power", " W"], ["battery_percent", "Battery", "%"],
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

function inventoryRow(item) {
  const files = Array.isArray(item.files) ? item.files.length : item.files;
  const state = item.complete == null ? "Unknown" : item.complete ? "Complete" : "Incomplete";
  const details = [runtime(item), item.quant, item.revision && `Revision ${item.revision}`, known(files) && plural(files, "file"),
    known(item.bytes) && fmtBytes(item.bytes), item.projector != null && `Projector: ${item.projector === true ? "Yes" : item.projector || "No"}`];
  return el("li", {}, toolbar(el("strong", { text: item.repo }), badge(state, item.complete ? "ok" : "unknown")), note(details.filter(Boolean).join(" · ")),
    Array.isArray(item.files) && item.files.length > 0 && el("details", {}, el("summary", { text: "File names" }), note(item.files.join("\n"))));
}

function createMonitor(detect) {
  const pressure = el("span");
  const thermal = el("span");
  const power = el("span", { class: "small" });
  const queue = el("span", { class: "small num" });
  const cells = READINGS.map(() => el("dd"));
  const status = el("dl", { class: "lab-readings num" }, READINGS.map(([, label], i) => el("div", {}, el("dt", { text: label }), cells[i])));
  const configured = el("dd");
  const running = el("dd");
  const verified = el("dd");
  const title = el("summary");
  const inventory = el("ul", { class: "lab-list small" });
  const files = el("details", {}, title, inventory);
  const node = el("section", { class: "local-stack" },
    toolbar(el("h3", { text: "Host activity" }), pressure, thermal, power, el("span", { class: "spacer" }), queue, detect), status,
    el("dl", { class: "kv" }, el("dt", { text: "Configured" }), configured, el("dt", { text: "Running" }), running,
      el("dt", { text: "Verified context" }), verified), files);
  let previous;
  function condition(node, name, value) {
    setBadge(node, `${name}: ${value || "unknown"}`, { normal: "ok", warning: "warn", critical: "bad" }[value]);
  }
  function update(data, reset) {
    const { settings, telemetry, benchmark } = data;
    READINGS.forEach(([key, , unit], i) => setText(cells[i], measure(telemetry?.[key], unit)));
    condition(pressure, "Memory pressure", telemetry?.pressure);
    condition(thermal, "Thermal", telemetry?.thermal);
    setText(power, [telemetry?.on_battery === true && "On battery", telemetry?.power_mode?.replaceAll("_", " ")].filter(Boolean).join(" · "));
    power.hidden = !power.textContent;
    setText(queue, `${measure(data.active)} active · ${measure(data.queued)} queued`);
    const managed = settings.mode === "managed";
    setText(configured, managed ? [settings.model || data.model_id, describe(settings)].filter(Boolean).join(" · ")
      : settings.mode === "external" ? `External · ${settings.model}` : "Off");
    const effective = data.effective ?? {};
    setText(running, managed && data.state === "ready" ? [runtime(data), context(effective.context), settingsText(effective),
      data.verified ? "Inference verified" : "Unverified", data.revision && `Revision ${data.revision}`].filter(Boolean).join(" · ")
      : settings.mode === "external" ? "External server not verified" : "No ready managed server");
    setText(verified, managed && benchmark?.verified_context > 0 ? context(benchmark.verified_context) : "Not measured");
    if (reset) files.open = false;
    const key = JSON.stringify(data.inventory);
    if (previous !== key || reset) {
      previous = key;
      const items = Array.isArray(data.inventory) ? data.inventory : null;
      setText(title, `Model inventory · ${items ? plural(items.length, "entry", "entries") : "Unavailable"}`);
      fill(inventory, items?.length ? items.map(inventoryRow) : el("li", { text: items ? "No downloaded models reported." : "Inventory unavailable." }));
    }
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

export function createLocalLab({ refresh, dirty, post }) {
  let data, best, previous, scope, revision = 0, busy = false, refreshing = false;
  const detect = button("Detect hardware", () => submit("detect"));
  const monitor = createMonitor(detect);
  const restart = button("Restart server", () => submit("restart"));
  const restore = button("Restore last setup", () => submit("restore"));
  const download = button("Download weights", () => submit("download"));
  const controls = toolbar(restart, restore, download);
  const status = el("span");
  const progress = note();
  const help = note();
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
  const node = el("section", { class: "card local-lab local-stack", "aria-label": "Host activity and benchmarks", hidden: true },
    monitor.node, controls, el("div", { class: "local-stack lab-bench" },
      toolbar(el("h3", { text: "Benchmarks" }), status, cancel), progress, help,
      toolbar(performance, capacity, el("span", { class: "spacer" }), objective, run), told.node, offer, history.node));
  progress.setAttribute("role", "status");
  offer.classList.add("small");

  function sync() {
    if (!data) return;
    const bench = data.benchmark;
    const managed = data.settings.mode === "managed";
    const ready = managed && data.state === "ready" && data.verified === true;
    const testing = bench?.busy || bench?.state === "running" || bench?.state === "cancelling";
    const unavailable = !bench || bench.state === "unavailable";
    const changed = dirty();
    const waiting = data.active > 0 || data.queued > 0;
    const blocked = busy || refreshing || changed || testing || waiting || ["starting", "stopping", "downloading"].includes(data.state);
    detect.disabled = busy || refreshing || changed || testing;
    controls.hidden = !managed && !data.can_restore;
    restart.hidden = download.hidden = !managed;
    restart.disabled = blocked || !managed || data.state !== "ready";
    download.disabled = blocked || !managed;
    restore.hidden = !data.can_restore;
    restore.disabled = blocked || restore.hidden;
    performance.disabled = capacity.disabled = run.disabled = objective.disabled = blocked || !ready || unavailable;
    cancel.hidden = !testing;
    cancel.disabled = busy || refreshing || changed || !managed || bench?.state !== "running";
    apply.disabled = blocked || !ready || unavailable || !best;
    setText(help, changed ? "Save or discard changes before using these controls."
      : unavailable ? "Benchmarks unavailable."
        : testing ? "Wait for the benchmark to finish before changing the server."
          : !ready ? "Start a managed server and wait for verified inference to run benchmarks."
            : waiting ? "Wait for active and queued requests to finish."
              : "Test generation speed or context retention, or choose a different objective. Trials can interrupt local chat.");
  }

  async function submit(action, selected) {
    if (busy || !data) return;
    const control = { detect, restart, download, restore, benchmark: run, "benchmark/cancel": cancel, "benchmark/apply": apply }[action];
    sync();
    if (control.disabled) return;
    const before = revision;
    const target = scope;
    const extended = selected === "context" || selected === "sustained";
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
      if (prompt && (!await ask(...prompt) || !current())) return;
      if (extended) {
        const warning = `${goal(selected)} can use large amounts of memory and power for a long time. The host may heat up, swap or become unresponsive. Save your work first.`;
        if (!await ask("Allow an extended trial?", warning, "Run extended trial") || !current()) return;
      }
      const body = action === "benchmark" ? { confirm: true, objective: selected, extended }
        : action === "benchmark/apply" ? { confirm: true, id: best.id } : prompt ? { confirm: true } : {};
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
    const stamp = JSON.stringify([scope, data.state, data.verified, data.active, data.queued, data.can_restore, bench.state, bench.busy, best, dirty()]);
    if (stamp !== previous) revision++;
    previous = stamp;
    if (reset || refreshing) told.say("");
    refreshing = false;
    if (reset) objective.value = "generation";
    monitor.update(data, reset);
    const state = bench.state || "";
    setBadge(status, state.charAt(0).toUpperCase() + state.slice(1), { running: "accent", error: "bad", complete: "ok", cancelling: "warn" }[state]);
    setText(progress, state === "idle" ? "" : describeProgress(bench));
    progress.hidden = !progress.textContent;
    progress.className = state === "error" ? "inline-error" : "panel-sub";
    offer.hidden = !best;
    setText(recommendation, best ? `Recommended for ${goal(best.objective)}: ${describe(best)}` : "");
    history.update(rows, best, reset);
    sync();
  }
  return { node, update };
}
