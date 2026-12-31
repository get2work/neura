import { el, fill, fmtDuration, fmtInt, fmtTime } from "./dom.js";

const WINDOW = 24;
const STALE_MS = 20000;
const known = (n) => Number.isFinite(n) && n >= 0 && n <= Number.MAX_SAFE_INTEGER;
const percent = (n) => known(n) && n <= 100 ? n : null;
const pct = (n) => `${fmtInt(n)}%`;
const gib = (n) => `${fmtInt(+n.toFixed(2))} GiB`;
const speed = (n) => n > 0 && n < 0.01 ? "<0.01 tok/s" : `${fmtInt(+n.toFixed(2))} tok/s`;

function reading({ telemetry: live, hardware }) {
  const total = hardware?.ram_gb;
  const free = live?.ram_available_gb;
  const used = live?.ram_used_gb ?? (known(total) && total > 0 && known(free) ? total - free : null);
  return {
    cpu: percent(live?.cpu_percent), gpu: percent(live?.gpu_percent),
    shared: hardware?.unified && known(live?.gpu_shared_used_gb) ? live.gpu_shared_used_gb : null,
    // Capacity is rounded to tenths of a GiB, live measurements to hundredths.
    ram: known(used) && (!known(total) || used <= total + 0.05) ? used : null,
  };
}

function request({ ok, at, duration_ms, first_ms, completion }) {
  const total = ok === true && known(duration_ms) ? duration_ms : null;
  const first = ok === true && known(first_ms) && (total == null || first_ms <= total) ? first_ms : null;
  const rate = total > 0 && known(completion) ? completion * 1000 / total : null;
  return { at: known(at) && at > 0 ? at : null, failed: ok === false, total, first, rate: known(rate) ? rate : null };
}

function svg(tag, attrs) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  return node;
}

// One slot per reading, not per second. A round cap on a zero-length stroke marks an isolated point.
function plot(values, ceiling) {
  const chart = svg("svg", { viewBox: "0 0 100 20", preserveAspectRatio: "none", "aria-hidden": "true" });
  let line = "", area = "", start, end;
  for (const [i, n] of values.entries()) {
    if (n == null) continue;
    const x = values.length === 1 ? 50 : (i * 100 / (values.length - 1)).toFixed(2);
    const y = (20 - n / (ceiling || 1) * 20).toFixed(2);
    if (values[i - 1] == null) start = x;
    end = `${x} ${y}`;
    const step = values[i - 1] == null ? `M${end}h0` : `L${end}`;
    line += step;
    area += step;
    if (values[i + 1] == null) area += `V20H${start}Z`;
  }
  chart.append(svg("path", { class: "spark-area", d: area }),
    svg("path", { class: "spark-line", d: line, "vector-effect": "non-scaling-stroke" }));
  if (values.at(-1) != null) chart.append(svg("path", { class: "spark-line device-dot", d: `M${end}h0`, "vector-effect": "non-scaling-stroke" }));
  return chart;
}

function metric(rows, key, label, format, ceiling, description = label) {
  const values = rows.map((row) => row[key]);
  const measured = values.filter(known);
  const latest = values.at(-1);
  const value = latest == null ? "Not reported" : format(latest);
  const peak = Math.max(...measured);
  const range = measured.length > 1 ? ` Range: ${format(Math.min(...measured))} to ${format(peak)}.` : "";
  const title = `${description}. Latest: ${value}. ${measured.length} of ${rows.length} measured.${range}`;
  return el("div", { class: "device-metric", role: "img", "aria-label": title, title },
    el("span", { text: label }), measured.length ? plot(values, Math.max(ceiling || 0, peak)) : el("span"),
    el("span", { class: latest == null ? "muted" : "device-value", text: latest == null ? "N/A" : value }));
}

function utilization(rows) {
  return [metric(rows, "cpu", "CPU", pct, 100), metric(rows, "gpu", "GPU", pct, 100)];
}

// One sample per fresh dashboard snapshot, even if editing the setup redraws it.
export function benchmarkGraphs() {
  const node = el("div", { class: "bench-graphs num", role: "group", "aria-label": "Host utilization by refresh, newest on the right" });
  const rows = [];
  let source, received, scope, elapsed;
  function update(snapshot) {
    const bench = snapshot?.benchmark;
    const key = bench && JSON.stringify([snapshot.host, snapshot.host_id, snapshot.device, snapshot.device_id, snapshot.model_id,
      bench.objective, bench.run_id, bench.progress?.execution_id]);
    const now = Date.now();
    const time = bench?.progress?.elapsed_ms;
    if (!bench || scope !== key || now < received || now - received > STALE_MS || known(time) && time < elapsed) {
      rows.length = 0;
      source = null;
      scope = key;
      fill(node);
    }
    const current = snapshot?.telemetry ?? snapshot;
    if (!bench || source === current) return;
    source = current;
    received = now;
    elapsed = time;
    rows.push(reading(snapshot));
    if (rows.length > WINDOW) rows.shift();
    fill(node, utilization(rows));
  }
  return { node, update };
}

export function deviceGraphs() {
  const host = el("div", { role: "group", "aria-label": "Host readings by refresh, newest on the right" });
  const replies = el("div", { role: "group", "aria-label": "Performance by request, newest on the right" });
  const node = el("div", { class: "device-graphs num", hidden: true }, host, replies);
  let identity, source, received, shown;
  let history = [];

  function update({ id, binding, address, online, snapshot }) {
    const key = JSON.stringify([id, binding, address]);
    node.hidden = online !== true || !snapshot;
    if (node.hidden || key !== identity) {
      identity = key;
      history = [];
      source = shown = undefined;
      fill(host);
      fill(replies);
    }
    if (node.hidden) return;

    // Telemetry has no server timestamp. Redrawing one card also redraws its siblings with their old snapshots.
    const now = Date.now();
    if (history.length && (now - received > STALE_MS || now < received)) {
      history = [];
      fill(host, "Waiting for fresh readings");
    }
    const current = snapshot.telemetry ?? snapshot;
    if (source !== current) {
      source = current;
      received = now;
      history.push(reading(snapshot));
      if (history.length > WINDOW) history.shift();
      const total = snapshot.hardware?.ram_gb;
      const scale = known(total) && total > 0 ? total : null;
      const caption = el("div", { class: "device-caption", text: `Host readings · ${fmtTime(received)}`, title: "Time received on this dashboard" });
      fill(host, caption, utilization(history),
        metric(history, "ram", "RAM used", gib, scale),
        snapshot.hardware?.unified && metric(history, "shared", "GPU shared", gib, scale, "System-wide GPU memory shared with RAM, not additional VRAM"));
    }

    // Each response already contains the request window. Two requests may finish in the same second.
    const { samples, model_id } = snapshot;
    const rows = Array.isArray(samples) && typeof model_id === "string" && model_id
      ? samples.filter((s) => s?.model === model_id).slice(-WINDOW).map(request) : [];
    const state = JSON.stringify([model_id, rows, Array.isArray(samples)]);
    if (shown === state) return;
    shown = state;
    if (!rows.length) {
      fill(replies, Array.isArray(samples) ? "No recent requests" : "Request history unavailable");
      return;
    }
    const last = rows.at(-1);
    const caption = [last.failed ? "Last request failed" : "Last request", fmtTime(last.at)].filter(Boolean).join(" · ");
    fill(replies, el("div", { class: "device-caption", text: caption }),
      metric(rows, "rate", "Output", speed, null, "Output tokens per second, including the initial wait"),
      metric(rows, "first", "First token", fmtDuration, null, "Time to first token"),
      metric(rows, "total", "Total time", fmtDuration));
  }
  return { node, update };
}
