// Per-model measurements from the local service's recent requests, oldest first.
import { el, fill, setText, fmtInt, fmtDuration, fmtFull, plural } from "./dom.js";

const PLOTTED = 30;
const known = (value) => Number.isFinite(value) && value >= 0;
const rate = (n) => n > 0 && n < 0.01 ? "<0.01 tok/s" : `${fmtInt(+n.toFixed(2))} tok/s`;
const time = (ms) => ms < 1000 ? `${fmtInt(ms)} ms` : fmtDuration(ms);

function measurement(sample, index) {
  const { ok, completion, duration_ms } = sample;
  const speed = ok && known(completion) && known(duration_ms) && duration_ms > 0 ? completion * 1000 / duration_ms : null;
  return { ...sample, speed, number: index + 1, when: fmtFull(sample.at), result: ok ? "Success" : "Error" };
}

function tokens(rows, key) {
  const counts = rows.map((row) => row[key]).filter(known);
  if (!counts.length) return "not reported";
  const total = counts.reduce((sum, n) => sum + n, 0);
  return `${counts.length < rows.length ? "at least " : ""}${plural(total, "token")}`;
}

function svg(tag, attrs = {}) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
  return node;
}

// Keep a slot for every request, including gaps. Percentage coordinates leave the dots round at any width.
function graph(rows, key, label, format) {
  const values = rows.map((row) => row[key]).filter(known).sort((a, b) => a - b);
  const tile = el("div", { class: "tile" }, el("dt", { text: label }));
  if (!values.length) {
    tile.append(el("dd", { class: "panel-sub", text: "No readings" }));
    return tile;
  }
  const mid = Math.floor(values.length / 2);
  const median = values.length % 2 ? values[mid] : (values[mid - 1] + values[mid]) / 2;
  const peak = values.at(-1);
  const plot = svg("svg", { role: "img", "aria-label": `${label} by request, oldest first. See Request details for values.` });
  const step = 100 / rows.length;
  let previous = null;
  for (const [i, row] of rows.entries()) {
    const value = row[key];
    if (!known(value)) {
      previous = null;
      continue;
    }
    const x = `${(i + 0.5) * step}%`;
    const y = `${peak ? 100 - value / peak * 100 : 100}%`;
    if (previous) plot.append(svg("line", { x1: previous.x, y1: previous.y, x2: x, y2: y }));
    plot.append(svg("circle", { cx: x, cy: y, r: 2.75 }));
    previous = { x, y };
  }
  for (const [i, row] of rows.entries()) {
    const hit = svg("rect", { x: `${i * step}%`, width: `${step}%`, height: "100%" });
    const title = svg("title");
    const value = known(row[key]) ? format(row[key]) : "not available";
    title.textContent = `#${row.number} · ${row.when} · ${row.result}\n${label}: ${value}`;
    hit.append(title);
    plot.append(hit);
  }
  tile.append(el("dd", { class: "toolbar" }, el("strong", { class: "tile-value", text: format(median) }), el("span", { class: "inline-note", text: "median" })),
    el("dd", { class: "local-plot" }, plot),
    el("dd", { class: "tile-sub toolbar" }, `${values.length} of ${rows.length} measured`, el("span", { class: "spacer" }), `Peak ${format(peak)}`));
  return tile;
}

function requestTable(rows, model) {
  const columns = ["Request", "Result", "Input tokens", "Output tokens", "Output speed", "First token", "Total time"];
  const cell = (value, format = fmtInt) => el("td", { class: "num", text: known(value) ? format(value) : "Unavailable" });
  const ms = (n) => `${fmtInt(n)} ms`;
  return el("table", { "aria-label": `Recent requests for ${model}, oldest first` },
    el("thead", {}, el("tr", {}, columns.map((text, i) => el("th", { scope: "col", class: i >= 2 ? "num" : null, text })))),
    el("tbody", {}, rows.map((row) => el("tr", {},
      el("td", { text: `#${row.number} · ${row.when}` }), el("td", { class: row.ok ? null : "inline-error", text: row.result }),
      cell(row.prompt), cell(row.completion), cell(row.speed, rate), cell(row.first_ms, ms), cell(row.duration_ms, ms)))));
}

export function createLocalPerformance() {
  let samples;
  let picked = "";
  let shown;
  const model = el("select", { class: "select", "aria-label": "Performance by model", hidden: true, onchange() {
    picked = model.value;
    draw();
  } });
  const summary = el("div", { class: "panel-sub num", role: "status" });
  const charts = el("div");
  const table = el("div", { class: "table-wrap", tabindex: 0, role: "region", "aria-label": "Request details" });
  const details = el("details", { class: "fold" }, el("summary", { text: "Request details" }), table);
  const node = el("section", { class: "card local-performance", "aria-label": "Local performance" },
    el("div", { class: "card-head" }, el("h3", { text: "Recent performance" }), el("span", { class: "spacer" }), model), summary, charts, details);

  function draw() {
    const rows = samples?.filter((row) => row.model === model.value);
    const key = JSON.stringify([model.value, rows, samples === undefined]);
    if (shown === key) return;
    shown = key;
    details.hidden = !rows?.length && !details.contains(document.activeElement);
    if (!rows?.length) {
      setText(summary, samples === undefined ? "Loading performance…" : !samples ? "Performance unavailable."
        : model.value ? `No recent requests for ${model.value}.` : "No recent local requests.");
      fill(charts);
      fill(table);
      return;
    }
    const errors = rows.filter((row) => !row.ok).length;
    setText(summary, [`${model.value}: ${plural(rows.length, "request")}`, `${rows.length - errors} succeeded`, plural(errors, "error"),
      `Input: ${tokens(rows, "prompt")}`, `Output: ${tokens(rows, "completion")}`].join(" · "));
    const measured = rows.map(measurement);
    const recent = measured.slice(-PLOTTED);
    const range = recent.length === 1 ? "One recent request." : `Charts show the last ${fmtInt(recent.length)} requests, oldest first.`;
    fill(charts, el("dl", { class: "tiles local-charts" },
      graph(recent, "speed", "Output speed", rate), graph(recent, "first_ms", "Time to first token", time), graph(recent, "duration_ms", "Total time", time)),
      el("p", { class: "inline-note" }, range, " Speed is output tokens divided by total seconds, including the wait for the first token. ",
        "Times include errors; speed only includes successful requests."));
    fill(table, requestTable(measured, model.value));
  }

  function update(list, modelId) {
    samples = Array.isArray(list) ? list : list === undefined ? undefined : null;
    const ids = new Set((samples ?? []).map((row) => row.model));
    if (modelId) ids.add(modelId);
    if (picked) ids.add(picked); // The chosen model can age out of the service's window.
    const label = (id) => id === modelId ? `${id} (configured)` : id;
    for (const option of [...model.options]) {
      if (ids.delete(option.value)) setText(option, label(option.value));
      else option.remove();
    }
    for (const id of ids) model.append(el("option", { value: id, text: label(id) }));
    model.hidden = !model.options.length;
    const choice = picked || modelId || samples?.at(-1)?.model || "";
    if (model.value !== choice) model.value = choice;
    draw();
  }

  draw();
  return { node, update };
}
