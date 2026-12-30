import { test } from "node:test";
import assert from "node:assert/strict";
import { load } from "./assets.mjs";

const { createLocalInference } = await load("local_inference.js");
const idle = () => new Promise((resolve) => setImmediate(resolve));
const MiB = 1024 ** 2;
const GiB = 1024 ** 3;
const transfer = { stage: "downloading", done_bytes: 9 * GiB, total_bytes: 36 * GiB };
const raw = "Downloading model: 9,663,676,416 of 38,654,705,664 bytes";

async function setup(t, remote = false) {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  const data = { settings: { mode: "managed", preset: "custom", model: "owner/model", alias: "test", engine: "llama",
    accelerator: "vulkan", profile: "auto", tuning: {}, quant: "Q4_K_M", projector: "auto", model_file: "", revision: "" },
    presets: [{ id: "custom", name: "Custom", models: {}, quants: [], memory_gb: {} }], hardware: {}, model_id: "local/test",
    state: "starting", active: 0, engine: "llama", samples: [], model_progress: { ...transfer }, message: raw };
  const peer = { id: "studio", name: "Studio", address: "https://192.168.0.2:1234", binding: "a".repeat(64),
    online: true, allow_management: true, snapshot: data };
  if (remote) {
    globalThis.sessionStorage = { getItem: () => peer.id };
    t.after(() => { delete globalThis.sessionStorage; });
  }
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (url === "/ui/api/session") return Response.json({ token: "test" });
    if (url === "/ui/api/local/devices") return Response.json({ devices: remote ? [peer] : [] });
    if (url === "/ui/api/local/device") requests.push(JSON.parse(options.body));
    if (remote && url === "/ui/api/local") return Response.json({ state: "off" });
    return Response.json(data);
  });
  const panel = document.createElement("section");
  document.body.append(panel);
  const tab = createLocalInference(panel);
  t.after(() => { tab.hide(); panel.remove(); });
  tab.show();
  await idle();
  const card = panel.querySelector(".local-server");
  const refresh = async (changes) => {
    Object.assign(data, changes);
    panel.querySelector("#local-refresh").click();
    await idle();
    assert.equal(card.hidden, false, panel.textContent);
  };
  return { card, data, requests, refresh, bar: () => card.querySelector('[role="progressbar"]') };
}

test("Current server polls real download counts, distinguishes full transfer from readiness and preserves Stop", async (t) => {
  const { card, data, bar } = await setup(t);
  assert.match(card.textContent, /Downloading model.*25%.*9 GiB of 36 GiB downloaded/);
  assert.doesNotMatch(card.textContent, /bytes/);
  assert.match(bar().getAttribute("aria-label"), /Downloading model/);
  assert.equal(bar().getAttribute("aria-valuenow"), "25");
  assert.match(bar().getAttribute("aria-valuetext"), /25%.*9 GiB of 36 GiB/);
  assert.equal(bar().firstChild.style.width, "25%");
  const stop = card.querySelector("#local-stop");
  assert.ok(!stop.hidden && !stop.disabled && card.querySelector("#local-start").hidden);
  stop.focus();
  data.message = "";
  for (const [done, percent] of [[0, "0"], [64 * MiB, "50"], [128 * MiB - 1, "99.9"], [128 * MiB, "100"]]) {
    data.model_progress = { stage: "downloading", done_bytes: done, total_bytes: 128 * MiB };
    t.mock.timers.tick(1500);
    await idle();
    assert.equal(bar().getAttribute("aria-valuenow"), percent);
    assert.ok(card.textContent.includes(`${percent}%`));
    assert.match(card.textContent, /of 128 MiB downloaded/);
    if (done === 128 * MiB - 1) assert.match(card.textContent, /<128 MiB of 128 MiB/);
    assert.equal(document.activeElement, stop);
  }
  assert.match(card.textContent, /Starting.*Unverified.*100%.*Verification pending/);
  assert.doesNotMatch(card.textContent, /Ready|Inference verified/);
});

test("Managed peer: verification counts are downloaded bytes, not verification progress; cached and startup phases stay indeterminate", async (t) => {
  const { card, bar, refresh, requests } = await setup(t, true);
  assert.match(card.textContent, /Target: Studio.*25%/);
  await refresh({ message: "Verifying model: 9,663,676,416 of 38,654,705,664 bytes", model_progress: { ...transfer, stage: "verifying" } });
  assert.match(card.textContent, /Verifying model files.*9 GiB of 36 GiB downloaded/);
  assert.doesNotMatch(card.textContent, /%|bytes/);
  assert.equal(bar().getAttribute("aria-valuenow"), null);
  for (const [stage, message, label] of [["checking", "", /Checking model/], ["verifying", "Verifying cached model files offline", /Verifying cached model files/],
    ["loading", "", /Loading model/], ["testing", "", /Testing inference/]]) {
    await refresh({ message, model_progress: { stage } });
    assert.match(card.textContent, label);
    assert.match(bar().getAttribute("aria-label"), label);
    assert.equal(bar().getAttribute("aria-valuenow"), null);
    assert.equal(bar().getAttribute("aria-valuetext"), null);
    assert.doesNotMatch(card.textContent, /%|downloaded|Downloading/);
  }
  assert.ok(requests.length && requests.every((req) => req.device === "studio" && req.method === "GET"));
});

test("Unknown transfer sizes stay indeterminate; older messages survive and stale progress disappears", async (t) => {
  const { card, bar, refresh } = await setup(t);
  for (const [done_bytes, total_bytes] of [[0, 0], [0], [null, 100], [200, 100], [-1, 100], [1.5, 3], ["5", 10], [0, 1e20]]) {
    await refresh({ message: "Retrying transfer", model_progress: { stage: "downloading", done_bytes, total_bytes } });
    assert.match(card.textContent, /Downloading model.*Retrying transfer/);
    assert.doesNotMatch(card.textContent, /%|NaN/);
    assert.equal(bar().getAttribute("aria-valuenow"), null);
  }
  for (const model_progress of [undefined, null, { stage: "constructor" }]) {
    await refresh({ message: raw, model_progress });
    assert.ok(card.textContent.includes(raw));
    assert.equal(bar(), null);
  }
  for (const state of ["stopping", "stopped", "error", "ready", "off"]) {
    await refresh({ state: "starting", message: "", model_progress: transfer });
    assert.ok(bar());
    await refresh({ state, verified: state === "ready" });
    assert.equal(bar(), null);
    assert.doesNotMatch(card.textContent, /25%|Downloading model|9 GiB/);
  }
});

test("Missing accelerator proof gives a cache retry, not driver advice, without hiding earlier failed attempts", async (t) => {
  const { card, refresh } = await setup(t);
  const code = "local_accelerator_unverified";
  const message = "The prompt succeeded but Neura could not confirm Vulkan.";
  const first = { engine: "llama", accelerator: "cuda", code: "local_memory", message: "Low memory." };
  const last = { engine: "llama", accelerator: "vulkan", code, message };
  for (const failures of [[], [first], [first, last]]) {
    await refresh({ state: "error", error_code: code, message, failures });
    assert.ok(card.textContent.includes(message));
    assert.match(card.textContent, /Update Neura.*cached/i);
    assert.doesNotMatch(card.textContent, /driver|Downloading model|25%/i);
    if (failures.length) assert.match(card.textContent, /CUDA: Low memory. Reduce context/);
    if (failures.length === 2) assert.match(card.textContent, /Vulkan: The prompt succeeded/);
  }
  await refresh({ error_code: "local_accelerator", message: "Initialization failed.", failures: [] });
  assert.match(card.textContent, /Initialization failed. Check the driver/);
  assert.doesNotMatch(card.textContent, /cached/);
});
