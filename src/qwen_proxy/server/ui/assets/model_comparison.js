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

function ranked({ metrics, validated, context, reason }) {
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
  if (differs((row) => row.settings?.concurrency ?? 1) || differs((row) => row.metrics.parallel)) return "concurrency differs";
  if (differs((row) => row.workload) || differs((row) => row.metrics.quality_version)) return "workload or check versions differ";
  if (!rows.every(ranked)) return "some trials did not validate";
  if (differs((row) => JSON.stringify([row.hardware, row.engine, row.accelerator, row.version]))) return "hardware or runtimes differ";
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

function trialLabel(row, compareOnly) {
  return [join(row.repo, row.quant, row.baseline && "Baseline", trialNotes(row.metrics), compareOnly ? "Compare only" : row.stale && "Stale",
    !row.metrics.screening && !ranked(row) && unverifiedLabel(row)),
    el("small", { text: join(fmtFull(row.at), row.settings?.model_file, row.revision, measure(row.context, " tokens"), checks(row),
      measure(row.metrics.generation_tps, " tok/s"), tuning(row)) })];
}

function comparisonTable(rows, batch, compareOnly, showUsage) {
  function line(label, render) {
    return el("tr", {}, el("th", { scope: "row", text: label }), rows.map((row) => el("td", {}, render(row))));
  }
  const tasks = new Set(rows.flatMap((row) => Object.keys(row.metrics.quality_checks ?? {})));
  const passed = (value) => value === true ? "Pass" : value === false ? "Fail" : "Not measured";
  const columns = rows.map((row) => el("th", { scope: "col", "data-id": row.id }, join(row.repo, row.quant),
    el("small", { text: join(!batch.has(row.id) && "Earlier trial", row.baseline && "Baseline", fmtFull(row.at), trialNotes(row.metrics)) }),
    compareOnly.has(row.id) ? badge("Compare only", "outline") : row.stale && badge("Stale · compare only", "warn"),
    !row.metrics.screening && !ranked(row) && badge(unverifiedLabel(row), "warn")));
  return el("table", { class: "num", "aria-label": "Model comparison" }, el("thead", {}, el("tr", {}, el("th", { scope: "col", text: "Model" }), columns)),
    el("tbody", {},
      line("Checks passed", (row) => el("strong", { text: checks(row) })),
      Object.entries(TRIAL_METRICS).map(([key, [label, unit]]) => rows.some(({ metrics }) => trialMetric(metrics, key) !== null)
        && line(label, ({ metrics }) => measure(trialMetric(metrics, key), unit))),
      line("Median speed", ({ metrics }) => el("strong", { text: measure(metrics.generation_tps, " tok/s") })),
      line("First token", ({ metrics }) => measure(metrics.ttft_ms, " ms")),
      line("Target window", (row) => measure(row.target_context, " tokens")),
      line("Tested window", (row) => promptTested(row.metrics) ? measure(row.context, " tokens") : "Not tested"),
      line("Retained prompt", ({ metrics }) => !promptTested(metrics) ? "Not tested"
        : metrics.retained === true ? measure(metrics.verified_context, " tokens")
          : metrics.retained === false ? join("Not retained", measure(metrics.context_prompt_tokens, " tokens tested")) : "Unavailable"),
      showUsage && devices.map((device) => line(meanLabel(device), ({ metrics }) => hostMean(metrics, device))),
      line("Peak RAM", ({ metrics }) => measure(metrics.peak_ram_gb, " GiB")),
      line(rows.some(({ metrics }) => known(metrics.peak_gpu_shared_gb)) ? "Peak VRAM (dedicated)" : "Peak VRAM",
        ({ metrics }) => measure(metrics.peak_vram_gb, " GiB")),
      line("Peak shared GPU memory (part of RAM)", ({ metrics }) => measure(metrics.peak_gpu_shared_gb, " GiB")),
      [...tasks].map((task) => line(task, ({ metrics }) => passed(metrics.quality_checks?.[task]))),
      rows.some((row) => row.reason) && line("Trial notes", (row) => row.reason || "None"),
      line("Concurrency", (row) => measure(row.settings?.concurrency)),
      line("Parallel requests", ({ metrics }) => measure(metrics.parallel)),
      line("Workload version", (row) => measure(row.workload)),
      line("Check version", ({ metrics }) => measure(metrics.quality_version)),
      line("Runtime", (row) => join(row.engine, row.version, row.accelerator)),
      rows.some((row) => row.settings?.model_file) && line("Model file", (row) => row.settings?.model_file || "Auto"),
      line("Revision", (row) => row.revision || "Unknown"), line("Tuning", tuning)));
}

export function createComparison() {
  let previous, batchKey, manual, rows = [], batch = new Set(), compareOnly = new Set(), automatic = [];
  const title = el("strong");
  const back = el("button", { class: "btn-link", type: "button", text: "Use batch results", onclick: () => draw(null) });
  const list = choices(4, draw);
  const picker = el("details", {}, el("summary", { text: "Choose up to 4 optimizer trials" }), list.node);
  const hint = note();
  const table = el("div", { class: "table-wrap", tabindex: "0", role: "region", "aria-label": "Side-by-side results" });
  const node = el("section", { class: "model-comparison local-stack", hidden: true },
    el("div", { class: "toolbar" }, title, back), picker, hint, table);

  function draw(ids) {
    manual = ids;
    const selected = ids ? ids.map((id) => rows.find((row) => row.id === id)) : automatic;
    list.sync(selected.map((row) => row.id));
    table.hidden = !selected.length;
    back.hidden = !manual || !automatic.length;
    const reason = mismatch(selected);
    setText(title, manual || !automatic.length ? "Model comparison" : reason
      ? "Model comparison · Batch results" : "Model comparison · Best trial per model in this batch");
    const explanation = !selected.length ? "Choose measured trials to compare, or queue models for an automatic comparison."
      : selected.length === 1 ? "Choose another trial to compare side by side."
        : reason ? `Not directly comparable: ${reason}.`
          : manual ? "Trials shown in selection order. Earlier results are for reference only."
            : rankingSummary(selected);
    const showUsage = selected.some(({ metrics }) => hasSamples(metrics));
    setText(hint, [explanation, selected.length && "These fixed checks do not measure overall quality. Speed is the median of 3 short runs.",
      showUsage && sampleNote].filter(Boolean).join(" "));
    fill(table, selected.length > 0 && comparisonTable(selected, batch, compareOnly, showUsage));
  }

  function update(results, runIds) {
    const runs = Array.isArray(runIds) ? runIds.filter((id) => typeof id === "string" && id) : [];
    const trials = (Array.isArray(results) ? results : []).filter((row) => row?.objective === "optimize" && row.id && row.metrics
      && (row.metrics.screening || known(row.metrics.quality_passed) || known(row.metrics.generation_tps) || known(row.metrics.verified_context)
        || known(row.metrics.context_prompt_tokens) || runs.includes(row.id) && row.reason));
    const key = JSON.stringify([trials, runs]);
    if (key === previous) return;
    previous = key;
    rows = trials;
    node.hidden = !rows.length;
    const next = runs[0];
    if (next !== batchKey || node.hidden) {
      manual = null;
      picker.open = false;
      batchKey = next;
    }
    // run_ids lists result IDs in execution order. History is newest first, but the first trial wins ties.
    const current = runs.map((id) => rows.find((row) => row.id === id)).filter(Boolean);
    batch = new Set(runs);
    // Extras are never eligible for Apply. A fresh primary trial anchors their comparison to this run.
    const active = current.find((row) => row.model_index === 1 && row.stale === false && ranked(row));
    compareOnly = new Set(current.filter((row) => active && row.model_index > 1 && row.run_id === active.run_id
      && !mismatch([active, row])).map((row) => row.id));
    automatic = bestPerModel(current.filter((row) => !row.metrics.screening));
    if (!mismatch(automatic)) sortTrials(automatic);
    list.update(rows, (row) => trialLabel(row, compareOnly.has(row.id)));
    draw(manual?.filter((id) => rows.some((row) => row.id === id)));
  }
  return { node, update, ...createQueue() };
}
