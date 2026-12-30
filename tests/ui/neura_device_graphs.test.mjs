import { test } from "node:test";
import assert from "node:assert/strict";
import { html } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { deviceGraphs } = await load("device_graphs.js");
const { fmtTime } = await load("dom.js");
const model = "local/test";
const sample = (more) => ({ model, at: 1700000000, ok: true, completion: 50, duration_ms: 2000, first_ms: 500, ...more });
const snapshot = (telemetry, samples = []) => ({ model_id: model, hardware: { ram_gb: 32 }, telemetry, samples });
const device = (data) => ({ id: "z13", binding: "a".repeat(64), online: true, snapshot: data });
const metric = (node, label) => node.querySelectorAll(".device-metric").find((row) => row.firstElementChild.textContent === label);
const line = (node, label) => metric(node, label).querySelector(".spark-line")?.getAttribute("d");

test("real counters, zeroes, missing sensors and per-request timings have distinct accessible values", () => {
  const { node, update } = deviceGraphs();
  assert.ok(node.hidden);
  update({ id: "here", online: true, snapshot: snapshot({ cpu_percent: 0, gpu_percent: null, ram_used_gb: 12.5 }, [sample()]) });
  assert.equal(node.hidden, false);
  assert.equal(metric(node, "CPU").textContent, "CPU0%");
  assert.equal(metric(node, "GPU").textContent, "GPUN/A");
  assert.equal(line(node, "GPU"), undefined);
  assert.equal(metric(node, "RAM used").textContent, "RAM used12.5 GiB");
  assert.ok(node.textContent.includes(fmtTime(sample().at)));
  assert.match(metric(node, "Output").getAttribute("aria-label"), /including the initial wait.*25 tok\/s/);
  assert.match(metric(node, "First token").getAttribute("aria-label"), /500 ms/);
  assert.match(metric(node, "Total time").getAttribute("aria-label"), /2.00 s/);
  assert.equal(node.querySelectorAll('[role="img"]').length, 6);
  assert.equal(node.querySelectorAll(".device-dot").length, 5);
  assert.equal(node.querySelector("svg").namespaceURI, "http://www.w3.org/2000/svg");
  assert.equal(node.querySelector("[style]"), null);
});

test("repainting siblings doesn't invent readings; fresh identical counters count, missing data breaks the line", () => {
  const { node, update } = deviceGraphs();
  const row = device(snapshot({ cpu_percent: 50, ram_available_gb: 10 }));
  update(row);
  assert.match(node.textContent, /22 GiB.*No recent requests/);
  const cpu = metric(node, "CPU");
  update({ ...row, snapshot: { ...row.snapshot } });
  assert.equal(metric(node, "CPU"), cpu);
  assert.doesNotMatch(line(node, "CPU"), /L/);
  update(structuredClone(row));
  assert.match(line(node, "CPU"), /L/);
  update(device(snapshot({ cpu_percent: null })));
  assert.equal(metric(node, "CPU").querySelector(".device-dot"), null);
  update(device(snapshot({ cpu_percent: 100 })));
  assert.equal(line(node, "CPU").match(/M/g).length, 2);
  assert.equal(line(node, "CPU").match(/L/g).length, 1);
  assert.match(metric(node, "CPU").title, /3 of 4 measured.*50% to 100%/);
});

test("model filter precedes windowing; same-second requests remain distinct, failures and non-streaming replies leave gaps", () => {
  const { node, update } = deviceGraphs();
  const samples = [sample(), sample({ ok: false }), sample({ first_ms: null }), sample({ completion: 0, first_ms: 0 }),
    ...Array.from({ length: 25 }, () => sample({ model: "local/other", completion: 400 }))];
  const row = device(snapshot({}, samples));
  update(row);
  const output = metric(node, "Output");
  assert.match(output.title, /Latest: 0 tok\/s.*3 of 4 measured.*0 tok\/s to 25 tok\/s/);
  assert.equal(line(node, "Output").match(/M/g).length, 2);
  assert.equal(line(node, "Output").match(/L/g).length, 1);
  assert.doesNotMatch(line(node, "First token"), /L/);
  update(structuredClone(row));
  assert.equal(metric(node, "Output"), output);
  samples.push(sample({ ok: false }));
  update(row);
  assert.match(node.textContent, /Last request failed.*OutputN\/AFirst tokenN\/ATotal timeN\/A/);
  row.snapshot.model_id = "local/other";
  update(row);
  assert.match(metric(node, "Output").title, /200 tok\/s.*24 of 24 measured/);
  assert.equal(line(node, "Output").match(/L/g).length, 23);
  row.snapshot.samples = null;
  update(row);
  assert.match(node.textContent, /history unavailable/);
  assert.equal(metric(node, "Output"), undefined);
});

test("invalid fields, cached free memory and device round-trip time are never request or hardware readings", () => {
  const { node, update } = deviceGraphs();
  const row = device(snapshot({ cpu_percent: "50", gpu_percent: 101, ram_used_gb: 42 },
    [sample({ duration_ms: 0, first_ms: null }), sample({ completion: -1, duration_ms: NaN, first_ms: Infinity })]));
  row.snapshot.hardware.ram_available_gb = 15;
  row.latency_ms = 123;
  update(row);
  assert.equal(node.querySelectorAll("svg").length, 1);
  assert.match(metric(node, "Total time").title, /1 of 2 measured/);
  assert.doesNotMatch(html(node), /NaN|Infinity|123 ms|17 GiB|tok\/s|[a-f0-9]{64}/);
});

test("hardware history expires, stays bounded and never follows a replaced or offline device", (t) => {
  const { node, update } = deviceGraphs();
  let now = Date.now();
  t.mock.method(Date, "now", () => now);
  for (let i = 0; i < 30; i++) {
    update(device(snapshot({ cpu_percent: i })));
    now += 5000;
  }
  assert.match(metric(node, "CPU").title, /24 of 24 measured.*6% to 29%/);
  const row = device(snapshot({ cpu_percent: 31 }, [sample()]));
  update(row);
  now += 30000;
  update(row);
  assert.match(node.textContent, /Waiting for fresh readings/);
  assert.equal(metric(node, "CPU"), undefined);
  update(structuredClone(row));
  assert.doesNotMatch(line(node, "CPU"), /L/);
  for (const change of [{ id: "mac" }, { binding: "b".repeat(64) }, { address: "10.0.0.2" }]) {
    update(structuredClone(row));
    assert.match(line(node, "CPU"), /L/);
    Object.assign(row, change);
    update(structuredClone(row));
    assert.doesNotMatch(line(node, "CPU"), /L/);
  }
  update({ ...row, online: false });
  assert.ok(node.hidden);
  assert.equal(node.textContent, "");
  update(structuredClone(row));
  assert.doesNotMatch(line(node, "CPU"), /L/);
  update({ ...row, snapshot: null });
  assert.ok(node.hidden);
  assert.equal(node.querySelector("svg"), null);
});

test("the Local models device poller updates remote graphs independently of the local snapshot", async (t) => {
  const { createLocalDevices } = await load("local_devices.js");
  t.mock.timers.enable({ apis: ["setTimeout"] });
  globalThis.location = { host: "localhost:8000", hostname: "localhost" };
  const remote = device(snapshot({ cpu_percent: 18, gpu_percent: 41 }, [sample()]));
  const ui = createLocalDevices({ async get(path) {
    return path === "/local/devices" ? { devices: [structuredClone(remote)] } : {};
  } });
  t.after(() => { ui.stop(); delete globalThis.location; });
  const idle = () => new Promise((resolve) => setImmediate(resolve));
  ui.start();
  ui.update(snapshot({ cpu_percent: 21 }));
  await idle();
  const local = ui.node.querySelector('[data-device="here"] .device-graphs');
  const peer = ui.node.querySelector('[data-device="z13"] .device-graphs');
  assert.match(local.textContent, /21%/);
  assert.match(peer.textContent, /41%.*25 tok\/s/);
  ui.update(snapshot({ cpu_percent: 30 }));
  assert.match(line(local, "CPU"), /L/);
  assert.doesNotMatch(line(peer, "CPU"), /L/);
  remote.snapshot.telemetry.cpu_percent = 22;
  t.mock.timers.tick(5000);
  await idle();
  assert.match(metric(peer, "CPU").title, /2 of 2 measured.*18% to 22%/);
  assert.match(metric(local, "CPU").title, /2 of 2 measured.*21% to 30%/);
  remote.online = false;
  t.mock.timers.tick(5000);
  await idle();
  assert.ok(peer.hidden);
  assert.equal(peer.textContent, "");
});
