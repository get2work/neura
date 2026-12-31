import { badge, el, fill, fmtFull, fmtInt, setText } from "./dom.js";
import { contextUsage, measure, modelName, promptTested, trialName, trialNotes, trialNumbers } from "./model_comparison.js";
import { button } from "./setup_parts.js";

const known = (value) => Number.isFinite(value) && value >= 0;
const join = (...parts) => parts.filter(Boolean).join(" · ");
const note = (text) => el("p", { class: "panel-sub", text });
const optimized = (row) => row.objective === "optimize";
const lower = new Set(["ttft_ms", "total_ms", "context_ttft_ms", "peak_ram_gb", "peak_vram_gb", "peak_gpu_shared_gb",
  "peak_swap_gb", "mean_power_w", "peak_power_w", "peak_temperature_c"]);
const higher = new Set(["generation_tps", "prompt_tps", "throughput_tps", "sustained_tps", "context_input_tps", "context_prompt_tps",
  "verified_context", "cache_hit_rate", "tokens_per_watt"]);

function picker(label, options, onchange) {
  const select = el("select", { class: "select", "aria-label": label, onchange },
    options.map(([value, text]) => el("option", { value, text })));
  select.value = options[0][0];
  return select;
}

function timestamp({ at }) {
  const value = typeof at === "number" ? (at < 1e12 ? at * 1000 : at) : Date.parse(at);
  return Number.isFinite(value) ? value : -Infinity;
}

function windows(rows) {
  const sizes = new Set(rows.map((row) => row.context).filter((n) => known(n) && n > 0));
  return sizes.size > 1 ? "Different context windows. Compare for reference only." : "";
}

function configuration(row) {
  const { metrics, settings, quant, context } = row;
  const t = settings?.tuning ?? {};
  const actual = metrics?.observed_gpu_layers;
  const layers = settings?.gpu_layers;
  const keys = metrics?.observed_kv_k || metrics?.observed_kv_v
    ? `Actual KV ${metrics.observed_kv_k || "?"}/${metrics.observed_kv_v || "?"}`
    : (t.kv_k || t.kv_v) && `KV set ${t.kv_k || "Auto"}/${t.kv_v || "Auto"}`;
  const batch = t.batch && `Batch ${t.batch}${t.ubatch ? "/" + t.ubatch : ""}`;
  const lead = optimized(row) && !row.baseline && join(keys, batch);
  const detail = join(known(context) && `${fmtInt(context)} tokens`, quant, !lead && keys,
    Number.isSafeInteger(actual) && actual >= 0 ? `Actual GPU layers: ${actual}`
      : Number.isInteger(layers) && layers >= -1 && `GPU layers set: ${layers < 0 ? "Auto" : layers}`,
    !lead && batch, t.threads && `Threads ${t.threads}`,
    t.flash_attention && `Flash ${t.flash_attention}`, t.prefix_cache && `Prefix cache ${t.prefix_cache}`);
  return { lead, detail };
}

function checks(row) {
  const metrics = row.metrics ?? {};
  const mcp = row.objective === "mcp";
  const { mcp_passed, mcp_total, quality_passed, quality_total } = metrics;
  const [passed, total] = mcp ? [mcp_passed, mcp_total] : [quality_passed, quality_total];
  const count = Number.isInteger(passed) && Number.isInteger(total) && total > 0 && passed >= 0 && passed <= total
    ? `${passed}/${total} checks passed` : mcp && "Checks unavailable";
  const version = mcp ? metrics.mcp_version : metrics.quality_version;
  const retained = optimized(row) && !promptTested(metrics) ? "Retained: Not tested"
    : typeof metrics.retained === "boolean" && `Retained: ${metrics.retained ? "Yes" : "No"}`;
  const facts = Object.entries((mcp ? metrics.mcp_checks : metrics.quality_checks) ?? {}).map(([key, value]) =>
    `${key.replaceAll("_", " ")}: ${value === true ? "Pass" : value === false ? "Fail" : "Not measured"}`);
  return { count, facts: [retained, version && `Check version: ${version}`, ...facts].filter(Boolean) };
}

function group(label, facts) {
  if (!facts.length) return null;
  return el("div", { class: "history-facts" }, el("strong", { text: label }),
    el("div", { class: "num" }, facts.map((text) => el("span", { text }))));
}

function metricGroup(key) {
  if (key.startsWith("peak_") || key === "mean_power_w" || key === "tokens_per_watt") return "Host & power";
  if (key.startsWith("context_") || key === "verified_context" || key === "observed_gpu_layers") return "Context & offload";
  if (["prompt_tokens", "completion_tokens", "parallel", "repetitions", "weight_bits", "weights_gb"].includes(key)) return "Workload & weights";
  return "Performance";
}

export function createHistory({ METRICS, reading, metricFacts, goal, describe, settingsText, tuningText, scoreText, compare, drafts }) {
  const fields = {};
  for (const [key, value] of Object.entries(METRICS)) (fields[metricGroup(key)] ??= {})[key] = value;
  const metric = picker("Compare benchmark results by", Object.entries(METRICS).map(([key, [label]]) => [key, label]), draw);
  const order = picker("Sort benchmark results", [["newest", "Newest first"], ["metric", "By metric"]], draw);
  const filter = picker("Filter benchmark results", [["all", "All results"], ["run", "Current optimizer run"],
    ["final", "Optimizer finals"], ["screen", "Preliminary screens"], ["history", "Outside current run"]], draw);
  const heading = el("strong");
  const controls = el("div", { class: "history-controls" }, el("label", {}, "Show", filter),
    el("label", {}, "Metric", metric), el("label", {}, "Sort", order));
  const hint = note();
  const selection = el("span", { role: "status" });
  const send = button("Compare selected", () => {
    if (selected.size && compare([...selected]) === false) setText(selection, "Trials unavailable. Refresh and select again.");
  }, "btn btn-small");
  const clear = button("Clear selection", () => { selected.clear(); sync(); }, "btn-link");
  const actions = el("div", { class: "toolbar" }, selection, send, clear);
  const list = el("ol", { class: "lab-list" });
  const node = el("section", { class: "lab-history local-stack small", "aria-label": "Benchmark history" },
    el("div", { class: "toolbar" }, heading, el("span", { class: "spacer" }), actions), controls, hint, list);
  const selected = new Set(), expanded = new Set();
  let rows = [], best, previous, runId, numbers, current = new Set(), candidates = new Set();

  function sync() {
    const picks = rows.filter((row) => selected.has(row.id));
    const inputs = [...list.querySelectorAll("input")];
    let hidden = selected.size;
    for (const input of inputs) {
      input.checked = selected.has(input.value);
      if (input.checked) hidden--;
      input.disabled = !input.checked && selected.size >= 4;
    }
    send.disabled = clear.disabled = !selected.size;
    setText(selection, join(`${selected.size} of 4 optimizer trials selected`, hidden > 0 && `${hidden} hidden by filter`, windows(picks)));
  }

  function toggle({ target }) {
    if (!list.contains(target)) return;
    if (!target.checked) selected.delete(target.value);
    else if (!target.disabled && selected.size < 4 && candidates.has(target.value)) selected.add(target.value);
    sync();
  }

  function resultRow(row, peak, multiple) {
    const { metrics, id, settings } = row;
    const value = reading(metrics, metric.value);
    const [name, unit] = METRICS[metric.value];
    const { count, facts } = checks(row);
    const mcp = row.objective === "mcp";
    const { lead, detail } = configuration(row);
    const title = optimized(row) ? join(trialName(row, numbers), lead) : join(row.repo, goal(row.objective), count) || "Benchmark";
    const model = multiple && join(row.model_index && `Model ${row.model_index}`, modelName(row));
    const config = optimized(row) ? join(model, !metrics?.screening && "Optimizer final", count, detail) : detail;
    const date = join(metrics?.reused_at > 0 && "Reused", fmtFull(row.at));
    const compareOnly = row.stale || metrics?.screening || optimized(row) && (row.model_index > 1 || !current.has(id));
    const tested = !optimized(row) || promptTested(metrics);
    const verified = tested && row.validated === true && !row.reason;
    const status = row.stale ? badge("Stale", "warn") : !verified ? badge(tested ? "Unverified" : "Not tested", "warn")
      : row === best && !compareOnly && !mcp ? badge("Recommended", "ok") : badge("Verified", "outline");
    const score = el("span", { class: "lab-score num" },
      el("span", { class: "visually-hidden", text: name + ": " }), el("strong", { text: measure(value, unit) }),
      known(value) && el("meter", { class: "usage-meter", max: peak || 1, value, "aria-hidden": "true" }));
    const load = drafts?.control(row, optimized(row) ? trialName(row, numbers) : goal(row.objective));
    const summary = el("summary", {}, el("span", { class: "history-title" }, el("strong", { text: title, title: row.repo }),
      config && el("span", { class: "num", text: config })),
      el("span", { class: "history-status" }, status, compareOnly && el("span", { text: load ? "Draft only" : "Compare only" })),
      el("span", { class: "history-date num", text: date || "Date unavailable" }), score);
    const usage = (row.objective === "context" || optimized(row)) && contextUsage(metrics);
    const groups = Object.entries(fields).map(([label, entries]) => {
      const values = metricFacts(metrics, entries);
      if (label === "Host & power" && Object.hasOwn(metrics ?? {}, "peak_gpu_shared_gb") && !known(metrics.peak_gpu_shared_gb)) {
        values.push("Peak shared GPU memory: Unavailable");
      }
      return group(label, values);
    });
    const details = el("details", { "data-id": id, open: expanded.has(id) }, summary,
      el("div", { class: "history-detail" },
        note(join(goal(row.objective), optimized(row) && row.repo, describe(row), row.revision, settingsText(settings), tuningText(settings))),
        optimized(row) && note(join(trialNotes(metrics), scoreText(metrics))),
        mcp && note("Synthetic readiness checks only. No real tools executed."),
        groups, usage && note(usage), group("Checks", facts), row.reason && note(row.reason),
        !groups.some(Boolean) && !facts.length && note("No measurements reported.")));
    const pick = candidates.has(id) && el("label", { class: "check" }, el("input", { type: "checkbox", autocomplete: "off",
      value: id, "aria-label": "Compare: " + join(title, row.repo, config, date), onchange: toggle }));
    return el("li", { class: "lab-trial" }, pick, details, load);
  }

  function draw(event) {
    const focused = list.contains(document.activeElement) && document.activeElement;
    const focusId = focused && focused.closest(".lab-trial")?.querySelector("details").dataset.id;
    for (const item of list.querySelectorAll("details")) {
      if (item.open && item.dataset.id) expanded.add(item.dataset.id);
      else expanded.delete(item.dataset.id);
    }
    const visible = rows.filter((row) => {
      if (filter.value === "run") return current.has(row.id);
      if (filter.value === "history") return !current.has(row.id);
      if (filter.value === "screen") return optimized(row) && row.metrics?.screening;
      if (filter.value === "final") return optimized(row) && !row.metrics?.screening;
      return true;
    });
    const value = (row) => reading(row.metrics, metric.value);
    const ascending = lower.has(metric.value);
    const direction = ascending ? "Lower is better" : higher.has(metric.value) ? "Higher is better" : "";
    const values = visible.map(value).filter(known);
    const peak = Math.max(0, ...values);
    visible.sort((a, b) => {
      if (order.value === "metric") {
        const x = value(a), y = value(b);
        if (known(x) !== known(y)) return known(x) ? -1 : 1;
        if (known(x) && x !== y) return ascending ? x - y : y - x;
      }
      return timestamp(b) - timestamp(a);
    });
    setText(order.options[1], ascending ? "Metric: low to high" : "Metric: high to low");
    setText(heading, rows.length ? `Trial history · ${fmtInt(visible.length)} of ${fmtInt(rows.length)}` : "No benchmarks recorded.");
    controls.hidden = hint.hidden = !rows.length;
    actions.hidden = !candidates.size;
    list.hidden = !visible.length;
    const multiple = new Set(visible.map((row) => row.repo)).size > 1 || visible.some((row) => row.model_index > 1);
    const shared = !multiple && visible.some(optimized) && visible[0].repo;
    setText(hint, !visible.length ? "No results match this filter." : join(shared, METRICS[metric.value][0],
      values.length ? direction : "No readings in these results", windows(visible), order.value === "metric" && "Sort order is not a recommendation.",
      drafts && visible.some((row) => drafts.rows.has(row.id)) && drafts.hint));
    const top = event ? 0 : list.scrollTop;
    fill(list, visible.map((row) => resultRow(row, peak, multiple)));
    sync();
    list.scrollTop = top;
    if (focusId) {
      const item = [...list.querySelectorAll("details")].find((item) => item.dataset.id === focusId);
      const input = focused.type === "checkbox" && item?.closest(".lab-trial").querySelector("input");
      const load = focused.type === "button" && item?.closest(".lab-trial").querySelector(".trial-load button");
      (input || load || item?.querySelector("summary") || filter).focus({ preventScroll: true });
    }
  }

  function update(results, recommendation, reset, bench = {}) {
    const key = JSON.stringify([results, recommendation?.id, bench.run_id, bench.run_ids, drafts?.key]);
    if (!reset && previous === key) return;
    previous = key;
    const first = !rows.length;
    rows = Array.isArray(results) ? results.filter(Boolean) : [];
    const counts = new Map();
    for (const { id } of rows) counts.set(id, (counts.get(id) || 0) + 1);
    const unique = (id) => typeof id === "string" && id && id.trim() === id && counts.get(id) === 1;
    best = unique(recommendation?.id) && recommendation;
    const runs = Array.isArray(bench.run_ids) ? bench.run_ids : [];
    numbers = trialNumbers(rows, runs);
    current.clear();
    candidates.clear();
    for (const { id, objective, run_id, metrics, reason } of rows) {
      if (!unique(id) || objective !== "optimize") continue;
      if (runs.length ? runs.includes(id) : bench.run_id && run_id === bench.run_id) current.add(id);
      if (!compare || !metrics) continue;
      const { screening, quality_passed, generation_tps, verified_context, context_prompt_tokens } = metrics;
      if (screening || [quality_passed, generation_tps, verified_context, context_prompt_tokens].some(known)
        || runs.includes(id) && reason) candidates.add(id);
    }
    for (const id of selected) if (reset || runId !== bench.run_id || !candidates.has(id)) selected.delete(id);
    runId = bench.run_id;
    if (reset || first) {
      expanded.clear();
      fill(list);
      list.scrollTop = 0;
      filter.value = "all";
      order.value = "newest";
      metric.value = Object.keys(METRICS).find((key) => rows.some((row) => known(reading(row.metrics, key)))) || "generation_tps";
    }
    draw();
    for (const id of expanded) if (!unique(id)) expanded.delete(id);
  }
  return { node, update };
}
