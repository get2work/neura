import { badge, el, fill, fmtDuration, fmtFull, fmtInt, plural, setText } from "./dom.js";
import { stopOnly } from "./local_devices.js";

const SOURCES = { __proto__: null, managed: "Neura cache", huggingface: "Hugging Face cache", folder: "Local folder" };
const join = (...parts) => parts.filter(Boolean).join(" · ");
const note = (text) => el("p", { class: "panel-sub", text });
const lower = (value) => typeof value === "string" ? value.toLowerCase() : "";
const variant = (row) => JSON.stringify([row.engine, lower(row.repo), lower(row.revision),
  row.engine === "llama" && lower(row.quant), row.settings?.model_file || ""]);
const known = (n) => Number.isFinite(n) && n >= 0;

export function measure(n, unit = "") {
  if (!known(n)) return "Unavailable";
  return unit === " ms" && n >= 1000 ? fmtDuration(n) : fmtInt(n) + unit;
}

function installed(data, remote) {
  const { engine, settings, inventory } = data;
  const preset = data.presets?.find((item) => item.id === settings.preset);
  const repo = settings.model || preset?.models?.[engine] || data.plan?.candidates?.find((item) => item.verified)?.repo;
  // The queue checks the saved pin, not the revision resolved by the running worker.
  const revision = settings.revision;
  const quant = engine === "llama" && (settings.quant || preset?.quant);
  const seen = new Set();
  const counts = new Map();
  for (const item of inventory) counts.set(item?.id, (counts.get(item?.id) || 0) + 1);
  return inventory.filter((item) => {
    if (item?.complete !== true || item.usable !== true || item.stale || item.engine !== engine || !item.repo
      || !SOURCES[item.source] || remote && item.source !== "managed" || item.id === settings.weights_id || counts.get(item.id) !== 1
      || typeof item.id !== "string" || !/^[a-f0-9]{32}$/.test(item.id)) return false;
    if (lower(repo) === lower(item.repo) && (!revision || !item.revision || revision === item.revision)
      && (!quant || !item.quant || lower(quant) === lower(item.quant))
      && (!settings.model_file || !item.settings?.model_file || settings.model_file === item.settings.model_file)) return false;
    const key = variant(item);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

function choices(limit, changed) {
  const node = el("div", { class: "model-options" });
  let inputs = [], selected = [], blocked = false;
  function sync(ids, disabled = false) {
    selected = ids;
    blocked = disabled;
    for (const input of inputs) {
      input.checked = selected.includes(input.value);
      input.disabled = blocked || !input.checked && selected.length >= limit;
    }
  }
  function toggle({ target }) {
    if (!target.disabled && inputs.includes(target)) {
      const ids = selected.filter((id) => id !== target.value);
      if (target.checked && ids.length < limit) ids.push(target.value);
      changed(ids);
    } else sync(selected, blocked);
  }
  function update(rows, label) {
    const focused = node.contains(document.activeElement) && document.activeElement.value;
    inputs = rows.map(({ id }) => el("input", { type: "checkbox", autocomplete: "off", value: id, onchange: toggle }));
    fill(node, rows.map((row, i) => el("label", { class: "check" }, inputs[i], el("span", {}, label(row)))));
    inputs.find((input) => input.value === focused)?.focus({ preventScroll: true });
    node.hidden = !rows.length;
  }
  return { node, update, sync };
}

function queueRevision(revision, items) {
  if (!/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/i.test(revision)) return revision;
  const others = items.filter((item) => item.revision !== revision && typeof item.revision === "string");
  let length = 10;
  while (length < revision.length && others.some((item) => item.revision.startsWith(revision.slice(0, length)))) length++;
  return length <= 14 ? revision.slice(0, length) + "…" : revision.slice(0, 10) + "…" + revision.slice(length - 4, length);
}

function createQueue() {
  let scope, previous, selected = [], blocked;
  const count = el("strong", { role: "status" });
  const hint = note();
  const list = choices(3, sync);
  const queue = el("div", { class: "model-queue", role: "group", "aria-label": "Installed model queue", hidden: true }, count, hint, list.node);
  function sync(ids) {
    selected = ids;
    list.sync(ids, blocked);
    setText(count, `Queue installed models · ${ids.length} of 3 added`);
  }
  function configure(data, remote, disabled) {
    const key = data?.settings && JSON.stringify([remote, data.host, data.device, data.host_id, data.device_id,
      data.settings, data.config_stamp, data.model_id]);
    if (scope !== key) selected = [];
    scope = key;
    blocked = disabled;
    queue.hidden = !key || data.settings.mode !== "managed" || stopOnly(remote, data.settings)
      || data.state !== "ready" || data.verified !== true || !["llama", "mlx", "vllm"].includes(data.engine);
    if (queue.hidden) {
      if (previous) list.update([]);
      previous = null;
      return;
    }
    const items = Array.isArray(data.inventory) ? installed(data, remote) : [];
    const options = JSON.stringify(items.map(({ id, source, location, repo, revision, quant, settings }) =>
      [id, source, location, repo, revision, quant, settings?.model_file]));
    if (options !== previous) {
      previous = options;
      selected = selected.filter((id) => items.some((item) => item.id === id));
      list.update(items, (item) => [join(item.repo, item.quant), el("small", { title: item.revision,
        text: join(SOURCES[item.source], item.location, item.settings?.model_file,
          item.revision && `Revision ${queueRevision(item.revision, items)}`) })]);
    }
    sync(selected);
    const empty = remote ? "No other eligible models in the Neura cache on this device." : "No other complete, usable models for this engine. Refresh after adding files.";
    setText(hint, items.length ? "The active model runs first. Neura tests the rest in selection order, then restores the active model. No downloads. Settings are not saved automatically." : empty);
  }
  return { queue, configure, selected: () => queue.hidden ? [] : [...selected] };
}

export function promptTested(metrics) {
  return [metrics?.context_prompt_tokens, metrics?.verified_context].some((count) => Number.isInteger(count) && count > 0);
}

const sampleNote = "Whole-host samples during context inference, including prefill. Not peaks or model-only usage.";
const devices = ["cpu", "gpu"];
const meanLabel = (device) => `Host ${device.toUpperCase()} mean`;

function hasSamples(metrics) {
  return devices.some((device) => metrics?.[`context_${device}_samples`] != null || metrics?.[`context_${device}_avg_percent`] != null);
}

function hostMean(metrics, device) {
  const mean = metrics[`context_${device}_avg_percent`];
  const count = metrics[`context_${device}_samples`];
  if (count === 0) return "Unavailable (0 samples)";
  if (!Number.isSafeInteger(count) || count < 0 || !known(mean) || mean > 100) return "Unavailable";
  return `${measure(mean, "%")} (${plural(count, "sample")})`;
}

export function contextUsage(metrics) {
  if (!hasSamples(metrics)) return "";
  return join(...devices.map((device) => `${meanLabel(device)}: ${hostMean(metrics, device)}`), sampleNote);
}

export const TRIAL_METRICS = {
  context_input_tps: ["Long input", " tok/s"], context_ttft_ms: ["First token (long)", " ms"],
  context_prompt_tps: ["Long prompt (engine)", " tok/s"], observed_gpu_layers: ["Actual GPU layers"],
};

export function trialMetric(metrics, key) {
  const value = metrics?.[key];
  if (key === "observed_gpu_layers") return Number.isSafeInteger(value) && value >= 0 ? value : null;
  return known(value) && value > 0 ? value : null;
}

export function trialNotes(metrics) {
  if (!metrics) return "";
  const { screening, quick_context, tune_kv, reused_at, observed_kv_k, observed_kv_v, observed_flash_attention } = metrics;
  return join(screening && "Preliminary screen · Compare only", quick_context > 0 && `Quick screen: ${measure(quick_context, " tokens")}`,
    tune_kv && "KV tuning", (observed_kv_k || observed_kv_v) && `Actual KV (K/V): ${observed_kv_k || "?"}/${observed_kv_v || "?"}`,
    observed_flash_attention && `Actual flash attention: ${observed_flash_attention}`,
    known(reused_at) && reused_at > 0 && `Reused from ${fmtFull(reused_at)}`);
}

function checks({ metrics }) {
  const { quality_passed: passed, quality_total: total } = metrics;
  return Number.isInteger(passed) && Number.isInteger(total) && total > 0 && passed >= 0 && passed <= total
    ? `${passed}/${total}` : "Not measured";
}

export function ranked({ metrics, validated, context, reason }) {
  const { quality_checks, quality_version, quality_total, quality_passed, retained, verified_context, generation_tps } = metrics;
  const values = Object.values(quality_checks ?? {});
  return !metrics.screening && validated === true && !reason && retained === true && Number.isInteger(verified_context) && verified_context > 0 && verified_context <= context
    && quality_version === 1 && quality_total === 4 && quality_passed > 0 && values.length === 4
    && values.every((value) => typeof value === "boolean") && values.filter(Boolean).length === quality_passed
    && known(generation_tps) && generation_tps > 0;
}

function prioritizeInput(rows) {
  return rows.every(({ metrics }) => metrics.context_priority === true && trialMetric(metrics, "context_input_tps") !== null);
}

export function rankingSummary(rows) {
  const eligible = rows.filter(ranked);
  if (eligible.length < 2 || mismatch(eligible)) return "";
  return prioritizeInput(eligible) ? "Ranked by checks passed, then long input rate, then median speed at the same tested window."
    : "Ranked by checks passed, then median speed at the same tested window.";
}

function sortTrials(rows) {
  // Decide once per group. A missing time must not change the tie-breaker halfway through a sort.
  const input = prioritizeInput(rows);
  return rows.sort(({ metrics: a }, { metrics: b }) => b.quality_passed - a.quality_passed
    || (input && b.context_input_tps - a.context_input_tps) || b.generation_tps - a.generation_tps);
}

function bestPerModel(rows) {
  const groups = new Map();
  for (const row of rows) {
    const key = variant(row);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(row);
  }
  return [...groups.values()].map((group) => {
    const first = group.find(ranked);
    // A failed trial is still useful when a model had no validated fit.
    return first ? sortTrials(group.filter((row) => !mismatch([first, row])))[0] : group[0];
  });
}

function mismatch(rows) {
  const differs = (read) => new Set(rows.map(read)).size > 1;
  if (rows.some((row) => row.metrics.screening)) return "preliminary screens are for comparison only";
  if (rows.some((row) => !promptTested(row.metrics))) return "some prompts were not tested";
  if (differs((row) => row.context)) return "models were tested at different context windows";
  if (differs((row) => row.settings?.concurrency ?? 1)) return "configured concurrency differs";
  if (differs((row) => row.metrics.parallel)) return "the number of parallel requests differs";
  if (differs((row) => row.workload)) return "workload versions differ";
  if (differs((row) => row.metrics.quality_version)) return "answer check versions differ";
  if (!rows.every(ranked)) return "some trials did not validate";
  if (differs((row) => row.hardware)) return "host hardware or driver fingerprints differ";
  if (differs((row) => row.accelerator)) return "accelerators differ";
  if (differs((row) => row.engine) || differs((row) => row.version)) return "runtime engines or versions differ";
  if (differs((row) => JSON.stringify(Object.keys(row.metrics.quality_checks).sort()))) return "the tests differ";
  return "";
}

function tuning({ settings }) {
  return join(Number.isInteger(settings?.gpu_layers) && `GPU layers: ${settings.gpu_layers < 0 ? "Auto" : settings.gpu_layers}`,
    ...Object.entries(settings?.tuning ?? {}).map(([key, value]) => `${key.replaceAll("_", " ")}: ${value}`)) || "Auto";
}

function unverifiedLabel(row) {
  return promptTested(row.metrics) ? "Unverified" : "Not tested";
}

function cache(row) {
  const { observed_kv_k: k, observed_kv_v: v } = row.metrics;
  const { kv_k, kv_v } = row.settings?.tuning ?? {};
  if (k || v) return `KV ${k || "?"}/${v || "?"}`;
  return kv_k || kv_v ? `Set KV ${kv_k || "Auto"}/${kv_v || "Auto"}` : "";
}

export function modelName(row) {
  const name = typeof row.repo === "string" && row.repo.split("/").at(-1) || "Unknown model";
  return name.length > 26 ? `${name.slice(0, 14)}…${name.slice(-10)}` : name;
}

// run_ids is in execution order. The live counter restarts for each model and after Quick screening.
export function trialNumbers(results, runs) {
  const rows = new Map();
  for (const row of Array.isArray(results) ? results : []) {
    if (row?.objective === "optimize" && validId(row.id)) rows.set(row.id, row);
  }
  const counts = new Map(), numbers = new Map();
  for (const id of new Set(runs)) {
    const row = rows.get(id);
    if (!row) continue;
    const group = JSON.stringify([row.model_index ?? 1, Boolean(row.metrics?.screening)]);
    const index = (counts.get(group) || 0) + 1;
    counts.set(group, index);
    numbers.set(id, index);
  }
  return numbers;
}

export function trialName(row, batch) {
  const unit = row.metrics?.screening ? "Preliminary screen" : "Trial";
  const index = batch.get(row.id);
  return join(index ? `${unit} ${index}` : join(unit, validId(row.id) && row.id.slice(0, 8)), row.baseline && "Baseline");
}

function trialLabel(row, batch, compareOnly, draft) {
  const title = join(row.repo, row.settings?.model_file, row.revision, tuning(row), trialNotes(row.metrics));
  return [el("span", { title, text: join(trialName(row, batch), cache(row),
    compareOnly && draft ? "Draft only" : compareOnly || row.metrics.screening ? "Compare only" : row.stale && "Stale",
    !row.metrics.screening && !ranked(row) && unverifiedLabel(row)) }),
    el("small", { text: join(row.model_index > 1 && `Model ${row.model_index}`, modelName(row), row.quant,
      row.revision && queueRevision(row.revision, [])) }),
    el("small", { text: join(measure(row.context, " tokens"), checks(row), measure(row.metrics.generation_tps, " tok/s"),
      fmtFull(row.at), batch.has(row.id) && row.id.slice(0, 8)) })];
}

function delta(value, reference, unit) {
  if (!known(reference) || value === reference) return "";
  const difference = value - reference;
  const sign = difference < 0 ? "−" : "+";
  const percent = Math.abs(difference / reference) * 100;
  if (!reference || !Number.isFinite(percent) || !unit) return sign + measure(Math.abs(difference), unit);
  return sign + (percent < 0.1 ? "<0.1" : fmtInt(+percent.toFixed(1))) + "%";
}

function metricLine(rows, reference, highlight, key, label, unit = "") {
  const lowerBetter = unit === " ms" || unit === " GiB";
  const values = rows.map(({ metrics }) => unit === " GiB" || key === "quality_passed" || key === "ttft_ms"
    ? metrics[key] : trialMetric(metrics, key));
  const measured = values.filter(known);
  const plot = reference >= 0 && measured.length > 1;
  const max = Math.max(...measured);
  const best = lowerBetter ? Math.min(...measured) : max;
  const mark = plot && highlight && measured.length === rows.length && new Set(values).size > 1;
  return el("tr", { "data-metric": key }, el("th", { scope: "row" }, label,
    plot && el("small", { text: lowerBetter ? "Lower is better" : "Higher is better" })), rows.map((row, i) => {
    const value = values[i];
    const change = plot && known(value) && delta(value, values[reference], unit);
    const text = key === "quality_passed" ? checks(row) : measure(value, unit);
    return el("td", {}, el("div", { class: "metric-reading" }, el("strong", { text }),
      change && el("span", { class: "metric-delta", text: change }),
      mark && value === best && el("span", { class: "metric-best", text: "Best" })),
    plot && known(value) && max > 0 && el("meter", { class: "usage-meter", max: unit ? max : row.metrics.quality_total, value, "aria-hidden": "true" }));
  }));
}

function configChanges(rows) {
  const keys = new Set(rows.flatMap((row) => Object.keys(row.settings?.tuning ?? {})));
  const fields = [["GPU layers", ({ settings }) => settings?.gpu_layers < 0 ? "Auto" : settings?.gpu_layers],
    ...[...keys].map((key) => [key.replaceAll("_", " "), (row) => row.settings?.tuning?.[key]])];
  return fields.map(([name, read]) => [name, rows.map((row) => read(row) ?? "Auto")])
    .filter(([, values]) => new Set(values).size > 1);
}

const column = (i) => "ABCD"[i];

function comparisonTable(rows, batch, compareOnly, reference, highlight, drafts) {
  function line(label, render) {
    return el("tr", {}, el("th", { scope: "row", text: label }), rows.map((row, i) => el("td", {}, render(row, i))));
  }
  const tasks = new Set(rows.flatMap((row) => Object.keys(row.metrics.quality_checks ?? {})));
  const passed = (value) => value === true ? "Pass" : value === false ? "Fail" : "Not measured";
  const metric = (...args) => metricLine(rows, reference, highlight, ...args);
  const optional = (key) => rows.some(({ metrics }) => trialMetric(metrics, key) !== null) && metric(key, ...TRIAL_METRICS[key]);
  const changes = configChanges(rows);
  const multiple = new Set(rows.map((row) => row.repo)).size > 1;
  const queued = rows.some((row) => row.model_index > 1);
  const weights = new Set(rows.map((row) => row.quant)).size > 1;
  const revisions = new Set(rows.map((row) => row.revision)).size > 1;
  const difference = changes.find(([key]) => !["kv k", "kv v"].includes(key));
  const showUsage = rows.some(({ metrics }) => hasSamples(metrics));
  function group(label, ...lines) {
    return el("tbody", {}, el("tr", {}, el("th", { scope: "rowgroup", colspan: rows.length + 1 }, el("span", { text: label }))), lines);
  }
  const columns = rows.map((row, i) => {
    const detail = multiple ? join(modelName(row), row.quant) : join(weights && row.quant,
      revisions && row.revision && queueRevision(row.revision, rows), difference && `${difference[0]}: ${difference[1][i]}`);
    const load = drafts?.control(row, `${column(i)} · ${trialName(row, batch)}`);
    return el("th", { scope: "col", "data-id": row.id, title: join(row.repo, fmtFull(row.at), tuning(row)) },
      el("span", { class: "trial-letter", text: column(i) }), trialName(row, batch),
      cache(row) && el("small", { class: "trial-kv", text: cache(row) }),
      (queued || detail) && el("small", { text: join(queued && row.model_index && `Model ${row.model_index}`, detail) }),
      el("small", { text: join(!batch.has(row.id) && "Earlier trial", i === reference && "Reference") }),
      compareOnly.has(row.id) || row.metrics.screening ? badge(load ? "Draft only" : "Compare only", "outline")
        : row.stale && badge(load ? "Stale · draft only" : "Stale · compare only", "warn"),
      !row.metrics.screening && !ranked(row) && badge(unverifiedLabel(row), "warn"), load);
  });
  return el("table", { class: "num", "aria-label": "Model comparison" }, el("thead", {}, el("tr", {}, el("th", { scope: "col", text: "Metric" }), columns)),
    el("tbody", {}, metric("quality_passed", "Checks passed"), optional("context_input_tps"), optional("context_ttft_ms"),
      metric("generation_tps", "Median speed", " tok/s"), metric("ttft_ms", "First token", " ms"),
      optional("context_prompt_tps"), rows.some((row) => row.reason) && line("Trial notes", (row) => row.reason || "None")),
    changes.length > 0 && group("Configuration differences", changes.map(([name, values]) => line(name, (_, i) => String(values[i])))),
    group("Window & placement",
      line("Target window", (row) => measure(row.target_context, " tokens")),
      line("Tested window", (row) => promptTested(row.metrics) ? measure(row.context, " tokens") : "Not tested"),
      line("Retained prompt", ({ metrics }) => !promptTested(metrics) ? "Not tested"
        : metrics.retained === true ? measure(metrics.verified_context, " tokens")
          : metrics.retained === false ? join("Not retained", measure(metrics.context_prompt_tokens, " tokens tested")) : "Unavailable"),
      rows.some(({ metrics }) => trialMetric(metrics, "observed_gpu_layers") !== null)
        && line("Actual GPU layers", ({ metrics }) => measure(trialMetric(metrics, "observed_gpu_layers"))),
      rows.some((row) => cache(row)) && line("Actual KV (K/V)", ({ metrics: m }) => m.observed_kv_k || m.observed_kv_v
        ? `${m.observed_kv_k || "?"}/${m.observed_kv_v || "?"}` : "Unavailable"),
      rows.some(({ metrics }) => metrics.observed_flash_attention)
        && line("Actual flash attention", ({ metrics }) => metrics.observed_flash_attention || "Unavailable")),
    group("Host & memory",
      showUsage && devices.map((device) => line(meanLabel(device), ({ metrics }) => hostMean(metrics, device))),
      metric("peak_ram_gb", "Peak RAM", " GiB"),
      metric("peak_vram_gb", rows.some(({ metrics }) => known(metrics.peak_gpu_shared_gb)) ? "Peak VRAM (dedicated)" : "Peak VRAM", " GiB"),
      metric("peak_gpu_shared_gb", "Peak shared GPU memory (part of RAM)", " GiB")),
    tasks.size > 0 && group("Answer checks", [...tasks].map((task) => line(task, ({ metrics }) => passed(metrics.quality_checks?.[task])))),
    group("Run details",
      line("Measured", (row) => fmtFull(row.metrics.reused_at || row.at) || "Unknown"),
      line("Trial ID", (row) => el("span", { title: row.id, text: row.id.slice(0, 10) })),
      rows.some((row) => trialNotes(row.metrics)) && line("Optimizer", (row) => trialNotes(row.metrics) || "Standard"),
      line("Concurrency", (row) => measure(row.settings?.concurrency)),
      line("Parallel requests", ({ metrics }) => measure(metrics.parallel)),
      line("Workload version", (row) => measure(row.workload)),
      line("Check version", ({ metrics }) => measure(metrics.quality_version)),
      line("Runtime", (row) => join(row.engine, row.version || "Unknown version", row.accelerator)),
      line("Hardware ID", (row) => typeof row.hardware === "string" && row.hardware
        ? el("span", { title: row.hardware, text: row.hardware.slice(0, 10) }) : "Unavailable"),
      multiple && line("Repository", (row) => row.repo || "Unknown"),
      line("Weights", (row) => row.quant || "Unknown"),
      rows.some((row) => row.settings?.model_file) && line("Model file", (row) => row.settings?.model_file || "Auto"),
      line("Revision", (row) => row.revision || "Unknown"), line("Tuning", tuning)));
}

const validId = (id) => typeof id === "string" && id.length > 0 && id.trim() === id;

function trialsById(results, batch) {
  const trials = new Map();
  for (const row of Array.isArray(results) ? results : []) {
    if (row?.objective !== "optimize" || !validId(row.id) || !row.metrics) continue;
    const { screening, quality_passed, generation_tps, verified_context, context_prompt_tokens } = row.metrics;
    if (!screening && ![quality_passed, generation_tps, verified_context, context_prompt_tokens].some(known)
      && !(batch.includes(row.id) && row.reason)) continue;
    // A repeated copy is harmless, but a conflicting ID cannot select a trial unambiguously.
    if (trials.has(row.id) && JSON.stringify(trials.get(row.id)) !== JSON.stringify(row)) trials.set(row.id, null);
    else trials.set(row.id, row);
  }
  for (const [id, trial] of trials) if (!trial) trials.delete(id);
  return trials;
}

function baselinePair(current, automatic) {
  if (automatic.length !== 1) return [];
  const [top] = automatic;
  const group = current.filter((row) => row.run_id === top.run_id && variant(row) === variant(top) && !mismatch([top, row]));
  if (group.length < 2 || group.some((row) => row.stale !== false || row.model_index > 1)) return [];
  const base = group.find((row) => row.baseline);
  const challenger = sortTrials(group).find((row) => !row.baseline);
  return base && challenger ? [base.id, challenger.id] : [];
}

export function createComparison(drafts) {
  let previous, batchKey, scope, manual, rows = new Map(), batch = new Map(), compareOnly = new Set(), automatic = [], pair = [];
  const queue = createQueue();
  const title = el("strong", { tabindex: "-1" });
  const back = el("button", { class: "btn-link", type: "button", text: "Use batch results", onclick: () => {
    draw(null);
    table.scrollTop = table.scrollLeft = 0;
    title.focus({ preventScroll: true });
  } });
  const shortcut = el("button", { class: "btn btn-small", type: "button", text: "Compare top vs baseline", onclick: () => compare(pair) });
  const list = choices(4, draw);
  const summary = el("summary");
  const picker = el("details", {}, summary, list.node);
  const hint = el("div", { class: "compare-hint", role: "status" });
  const footnote = note();
  const table = el("div", { class: "table-wrap", tabindex: "0", role: "region", "aria-label": "Side-by-side results" });
  const node = el("section", { class: "model-comparison local-stack", hidden: true },
    el("div", { class: "toolbar" }, title, shortcut, back), picker, hint, table, footnote);

  function draw(ids) {
    manual = ids;
    const selected = ids ? ids.map((id) => rows.get(id)) : automatic;
    const count = selected.length;
    list.sync(selected.map((row) => row.id));
    setText(summary, `Choose up to 4 optimizer trials · ${count} selected`);
    table.hidden = footnote.hidden = !count;
    back.hidden = !manual || !automatic.length;
    shortcut.hidden = !pair.length || manual?.length === 2 && pair.every((id) => manual.includes(id));
    const reason = mismatch(selected);
    const mixed = selected.some((row) => !batch.has(row.id) || row.run_id !== selected[0].run_id);
    const fresh = !mixed && selected.every((row) => row.stale === false || compareOnly.has(row.id));
    const baseline = selected.filter((row) => row.baseline);
    const reference = reason || count < 2 ? -1 : baseline.length === 1 ? selected.indexOf(baseline[0]) : 0;
    const relative = baseline.length === 1 ? "baseline" : manual ? "first selection" : "first column";
    setText(title, manual || !automatic.length ? "Model comparison" : reason || !fresh
      ? "Model comparison · Batch results" : "Model comparison · Best trial per model in this batch");
    const showOrder = !mixed && selected.some((row) => row.stale === false)
      && !selected.some((row) => row.model_index === 1 && row.stale);
    const explanation = !count ? "Choose measured trials to compare, or queue models for an automatic comparison."
      : count === 1 ? "Choose another trial to compare side by side."
        : reason ? `Not directly comparable: ${reason}.`
          : manual ? "Trials shown in selection order." : showOrder ? rankingSummary(selected) : "";
    const model = count > 0 && selected.every((row) => row.repo === selected[0].repo) && selected[0].repo;
    hint.classList.toggle("mismatch", count > 1 && Boolean(reason));
    const draft = drafts && selected.some((row) => drafts.rows.has(row.id));
    const caution = count && !fresh && (draft ? "Review earlier or stale settings before saving." : "Earlier or stale results are for reference only.");
    fill(hint, model && el("strong", { text: model }),
      el("span", { text: [explanation, caution, draft && drafts.hint].filter(Boolean).join(" ") }),
      reference >= 0 && el("strong", { text: `Changes vs ${relative} (${column(reference)})` }));
    const showUsage = selected.some(({ metrics }) => hasSamples(metrics));
    setText(footnote, [count && "These fixed checks do not measure overall quality. Speed is the median of 3 short runs.",
      showUsage && sampleNote].filter(Boolean).join(" "));
    const focused = table.contains(document.activeElement) && document.activeElement.closest(".trial-load")?.dataset.trial;
    fill(table, count > 0 && comparisonTable(selected, batch, compareOnly, reference, fresh, drafts));
    if (focused) {
      const group = [...table.querySelectorAll(".trial-load")].find((item) => item.dataset.trial === focused);
      (group?.querySelector("button") || table).focus({ preventScroll: true });
    }
  }

  function compare(ids) {
    if (!Array.isArray(ids) || !ids.length || ids.length > 4 || new Set(ids).size !== ids.length
      || [...ids].some((id) => !rows.has(id))) return false;
    draw([...ids]);
    picker.open = false;
    for (let parent = node.closest("details"); parent; parent = parent.parentElement?.closest("details")) parent.open = true;
    table.scrollTop = table.scrollLeft = 0;
    title.focus({ preventScroll: true });
    node.scrollIntoView({ block: "start" });
    return true;
  }

  function reset() {
    manual = null;
    picker.open = false;
    table.scrollTop = table.scrollLeft = list.node.scrollTop = 0;
  }

  function configure(data, remote, disabled) {
    queue.configure(data, remote, disabled);
    const key = JSON.stringify([remote, data?.host, data?.device, data?.host_id, data?.device_id, data?.benchmark?.run_id]);
    if (scope !== undefined && scope !== key) {
      reset();
      draw(null);
    }
    scope = key;
  }

  function update(results, runIds, runId) {
    const runs = Array.isArray(runIds) ? [...new Set(runIds.filter(validId))] : [];
    const trials = trialsById(results, runs);
    const numbers = trialNumbers(results, runs);
    // The first completed trial can arrive after a manual selection during the same run.
    const next = validId(runId) ? runId : JSON.stringify([runs[0], trials.get(runs[0])?.run_id]);
    const key = JSON.stringify([[...trials.values()], runs, [...numbers], next, drafts?.key]);
    if (key === previous) return;
    previous = key;
    rows = trials;
    node.hidden = !rows.size;
    if (next !== batchKey || node.hidden) reset();
    batchKey = next;
    // run_ids lists result IDs in execution order. History is newest first, but the first trial wins ties.
    batch = numbers;
    const current = runs.map((id) => rows.get(id)).filter(Boolean);
    // Extras are never eligible for Apply. A fresh primary trial anchors their comparison to this run.
    const active = current.find((row) => row.model_index === 1 && row.stale === false && ranked(row));
    compareOnly = new Set(current.filter((row) => active && row.model_index > 1 && row.run_id === active.run_id
      && !mismatch([active, row])).map((row) => row.id));
    automatic = bestPerModel(current.filter((row) => !row.metrics.screening));
    if (!mismatch(automatic)) sortTrials(automatic);
    automatic = automatic.slice(0, 4);
    pair = baselinePair(current, automatic);
    list.update([...rows.values()], (row) => trialLabel(row, batch, compareOnly.has(row.id), drafts?.rows.has(row.id)));
    draw(manual?.filter((id) => rows.has(id)));
  }
  return { ...queue, node, update, configure, compare };
}
