import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load, loadDashboard } from "./assets.mjs";

const { createLocalInference } = await load("local_inference.js");
const idle = () => new Promise((resolve) => setImmediate(resolve));
const byId = (key) => document.getElementById(`local-${key}`);
const click = async (key) => { byId(key).click(); await idle(); };
function change(key, value) {
  const input = byId(key);
  const check = typeof value === "boolean";
  if (check) input.checked = value;
  else input.value = String(value);
  input.dispatchEvent(new Event(check || input.tagName === "SELECT" ? "change" : "input"));
}
async function answer(text) {
  const dialog = document.querySelector("dialog");
  dialog.querySelectorAll("button").find((button) => button.textContent === text).click();
  await idle();
}

function snapshot(mode = "off") {
  const preset = { id: "muse", name: "Muse Glimmer 1.5 30B", description: "Meta · reads pictures", vision: true,
    models: { llama: "owner/Muse-GGUF", mlx: "owner/Muse-MLX" }, quant: "UD-Q4_K_XL", quants: ["UD-Q4_K_XL", "Q8_0"],
    memory_gb: { llama: 24, mlx: 24 }, size_gb: 15.69, projector_gb: 3.85 };
  return {
    plan: { candidates: [{ engine: "mlx", accelerator: "metal", installed: false, installable: true, compatible: true, recommended: true,
      eligible: true, running: false, verified: false, reason: "Metal available", repo: "owner/Muse-MLX", format: "MLX", estimated_gb: 24, available_gb: 48 }],
      suggested: { context: 4096, quant: "", concurrency: 1 }, warnings: [], breakdown: {} },
    settings: { mode, engine: "auto", accelerator: "auto", tools: true, structured: false, memory_override: false, download_timeout: 21600, install_timeout: 1800,
      startup_timeout: 120, load_timeout: 900, upgrade_timeout: 1800, url: "http://127.0.0.1:1234/v1", preset: "muse", model: "", alias: "custom", quant: "",
      context: 8192, max_tokens: 1024, temperature: 0.7, top_p: 0.95, timeout: 14400, concurrency: 1, auto_update: false, autostart: false, vision: false, gpu_layers: -1,
      queue_timeout: 0, prompt_timeout: 3600, first_token_timeout: 3600, idle_timeout: 300, profile: "auto", tuning: {}, projector: "auto", revision: "", model_file: "" },
    hardware: { platform: "Darwin", arch: "arm64", gpu: "M5 Pro", ram_gb: 64, unified: true, available: ["mlx", "llama"], recommended: "mlx",
      reason: "Use MLX.", caution: "Leave room for the OS." },
    presets: [preset, { ...preset, id: "other", name: "Other", description: "GGUF only", models: { llama: "example/repo" } },
      { id: "custom", name: "Custom", description: "Use your own model", models: {}, quants: [], quant: "Q4_K_M", memory_gb: {} }],
    state: mode === "managed" ? "stopped" : mode, active: 0, samples: [], models: [], model_id: "local/muse", engine: "auto",
  };
}

async function setup(t, mode) {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  const panel = document.createElement("section");
  document.body.append(panel);
  const tab = createLocalInference(panel);
  const data = snapshot(mode);
  const posts = [];
  const reads = [];
  const plans = [];
  const replies = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (url === "/ui/api/session") return Response.json({ token: "test" });
    const path = url.slice("/ui/api".length);
    if (path === "/local/devices") return Response.json({ devices: [] });
    if (path === "/local/plan") {
      plans.push([path, JSON.parse(options.body), options.headers["X-QP-Token"]]);
      return Response.json({ hardware: data.hardware, plan: data.plan });
    }
    if (options.method === "POST") posts.push([path, JSON.parse(options.body), options.headers["X-QP-Token"]]);
    else reads.push(path);
    return replies.shift() ?? Response.json(data);
  });
  t.after(() => { tab.hide(); panel.remove(); document.querySelector("dialog")?.close(); });
  tab.show();
  await idle();
  assert.equal(tab.unsaved(), false);
  assert.deepEqual(reads, ["/local"]);
  assert.deepEqual(posts, []);
  assert.deepEqual(plans, []);
  return { tab, panel, data, reads, posts, replies, plans };
}

test("Managed: separate, explicit consent for setup, download and update; stop during startup", async (t) => {
  const { panel, data, posts, tab } = await setup(t);
  assert.match(panel.textContent, /M5 Pro.*64 GiB unified memory.*Leave room/);
  assert.match(panel.textContent, /Muse Glimmer 1.5 30BMeta · reads pictures/);
  change("preset-muse", true);
  assert.equal(byId("managed").getAttribute("aria-pressed"), "true");
  change("vision", true);
  change("tools", false);
  change("structured", true);
  change("autostart", true);
  change("auto_update", true);
  assert.match(panel.textContent, /MLX ~24 GB.*\n.*llama.cpp ~24 GB.*\n.*15.69 GB.*3.85 GB/);
  await click("save");
  assert.match(document.querySelector("dialog").textContent, /automatically.*week.*prereleases.*tens of GB.*license/);
  await answer("Cancel");
  assert.deepEqual(posts, []);
  assert.ok(tab.unsaved());
  await click("save");
  Object.assign(data.settings, { mode: "managed", vision: true, tools: false, structured: true, autostart: true, auto_update: true });
  data.state = "stopped";
  await answer("Save setup");
  assert.deepEqual(posts, [["/local", { settings: data.settings, confirm: true }, "test"]]);
  assert.equal(tab.unsaved(), false);
  await click("start");
  assert.match(document.querySelector("dialog").textContent, /private runtime.*numbered.*tens of GB/);
  await answer("Cancel");
  assert.equal(posts.length, 1);
  await click("start");
  Object.assign(data, { state: "starting", message: "Installing…" });
  await answer("Download and start");
  assert.deepEqual(posts.at(-1), ["/local/start", { confirm: true }, "test"]);
  assert.match(panel.textContent, /Installing/);
  assert.ok(byId("update").hidden);
  Object.assign(data, { state: "stopped", message: "" });
  await click("stop");
  assert.deepEqual(posts.at(-1), ["/local/stop", {}, "test"]);
  await click("update");
  assert.match(document.querySelector("dialog").textContent, /prereleases/);
  await answer("Update and start");
  assert.deepEqual(posts.at(-1), ["/local/update", { confirm: true }, "test"]);
  assert.equal(posts.length, 4);
});

test("Connect: loopback discovery is explicit, unsaved and independent of status polls", async (t) => {
  const { data, posts, panel, replies } = await setup(t);
  await click("external");
  for (const url of ["http://localhost:0/v1", "http://example.org", "http://key@localhost", "http://127.0.0.1/?token=value"]) {
    change("url", url);
    assert.ok(byId("check").disabled);
    assert.ok(byId("save").disabled);
  }
  const url = "http://[::1]:8080/v1";
  change("url", url);
  assert.ok(byId("save").disabled);
  assert.deepEqual(posts, []);
  await click("check");
  assert.match(panel.textContent, /No models reported/);
  replies.push(Response.json({ ...data, models: ["my-model:4b", "other"] }));
  await click("check");
  assert.deepEqual(posts, Array(2).fill(["/local/check", { url }, "test"]));
  await click("refresh");
  assert.equal(byId("found").options[1].value, "my-model:4b");
  assert.equal(byId("model").value, "");
  change("found", "my-model:4b");
  assert.equal(byId("model").value, "my-model:4b");
  change("url", "http://localhost:9000");
  assert.ok(byId("found").hidden);
  change("alias", "example");
  Object.assign(data.settings, { mode: "external", preset: "custom", alias: "example", url: "http://localhost:9000", model: "my-model:4b" });
  Object.assign(data, { model_id: "local/example", state: "external" });
  await click("save");
  assert.deepEqual(posts.at(-1), ["/local", { settings: data.settings, confirm: false }, "test"]);
  assert.match(panel.querySelector(".local-server").textContent, /local\/example.*my-model:4b/);
  assert.equal(panel.querySelector(".local-server a").href, "#chat");
  assert.equal(posts.length, 3);
});

test("Startup polls into live performance; edits and focus survive, hidden tabs stop polling", async (t) => {
  const { tab, data, reads, panel, replies } = await setup(t, "managed");
  Object.assign(data, { state: "starting", engine: "mlx", message: "Starting MLX" });
  await click("refresh");
  byId("context").focus();
  change("context", 4096);
  Object.assign(data, { state: "ready", verified: true, accelerator: "metal", version: "0.1", message: "", active: 1,
    samples: [{ model: "local/muse", ok: true, duration_ms: 1000, first_ms: 50, prompt: 2, completion: 5, at: 123 }] });
  t.mock.timers.tick(2000);
  await idle();
  assert.match(panel.querySelector(".local-server").textContent, /Ready.*MLX · 0.1 · Metal · Inference verified · 1 active/);
  assert.match(panel.querySelector(".local-performance").textContent, /5 tok\/s/);
  assert.equal(document.activeElement, byId("context"));
  assert.ok(byId("stop").disabled && byId("save").disabled);
  tab.hide();
  const before = reads.length;
  t.mock.timers.tick(20000);
  await idle();
  assert.equal(reads.length, before);
  data.active = 0;
  data.settings.context = 16384;
  tab.show();
  await idle();
  assert.equal(byId("context").value, "4096");
  assert.match(panel.textContent, /changed elsewhere/);
  assert.equal(byId("save").disabled, false);
  assert.ok(byId("update").disabled);
  await click("discard");
  assert.equal(byId("context").value, "16384");
  assert.equal(tab.unsaved(), false);
  replies.push(Response.json({ error: { message: "Not reachable" } }, { status: 503 }));
  await click("refresh");
  assert.match(panel.textContent, /Not reachable/);
  assert.ok(byId("update").disabled);
  await click("refresh");
  assert.equal(byId("update").disabled, false);
});

test("Custom repository, alias and tuning; no unconfirmed replay after an error", async (t) => {
  const { tab, panel, posts, replies, data } = await setup(t);
  change("preset-custom", true);
  assert.ok(byId("save").disabled);
  change("repository", "organization/chat-gguf");
  change("engine", "llama");
  change("alias", "muse");
  assert.ok(byId("save").disabled, "reserved preset alias");
  change("alias", "my-gguf");
  change("quant", "Q4_K_M");
  for (const [key, bad, good] of [["context", 511, 16384], ["max_tokens", 16385, 2048], ["temperature", "", 0],
    ["top_p", 0, 1], ["timeout", 604801, 120], ["concurrency", 2.5, 2], ["gpu_layers", -2, 0], ["download_timeout", 59, 86400],
    ["install_timeout", 14401, 60], ["startup_timeout", 4, 1800], ["load_timeout", 21601, 30], ["upgrade_timeout", 29, 21600]]) {
    change(key, bad);
    assert.ok(byId("save").disabled, key);
    assert.equal(byId(key).getAttribute("aria-invalid"), "true", key);
    change(key, good);
    assert.equal(byId("save").disabled, false, key);
  }
  replies.push(Response.json({ error: { message: "Could not save settings." } }, { status: 503 }));
  await click("save");
  await answer("Save setup");
  assert.equal(posts.length, 1);
  assert.deepEqual(posts[0][1].settings, { ...data.settings, download_timeout: 86400, install_timeout: 60, startup_timeout: 1800,
    load_timeout: 30, upgrade_timeout: 21600, mode: "managed", preset: "custom", engine: "llama", model: "organization/chat-gguf",
    alias: "my-gguf", quant: "Q4_K_M", context: 16384, max_tokens: 2048, temperature: 0, top_p: 1, timeout: 120, concurrency: 2, gpu_layers: 0 });
  assert.match(panel.textContent, /Could not save settings/);
  assert.ok(tab.unsaved());
  assert.equal(byId("repository").value, "organization/chat-gguf");
});

test("Preview a plan without saving; suggestions edit only the draft and blocked launches stay blocked", async (t) => {
  const { plans, posts, panel, data } = await setup(t);
  await click("managed");
  change("accelerator", "metal");
  assert.deepEqual(plans, []);
  change("top_p", 0.9375);
  data.plan.breakdown = { weights_gb: 18.17, kv_cache_gb: 0.40, buffers_gb: 3.257, os_reserve_gb: 8,
    index_gb: 0.002, recurrent_gb: 0.06134033203125 };
  await click("plan");
  assert.deepEqual(plans, [["/local/plan", { settings: { ...data.settings, mode: "managed", accelerator: "metal", top_p: 0.9375 } }, "test"]]);
  const plan = panel.querySelector(".local-plan");
  assert.match(plan.textContent, /InstalledNoInstallableYesCompatibleYesRecommendedYesRunningNoVerifiedNo/);
  assert.match(plan.textContent, /24 GiB estimated/);
  assert.match(plan.textContent, /18.17 GiB weights.*0.4 GiB context cache.*8 GiB OS reserve/);
  assert.match(plan.textContent, /3\.26 GiB buffers.*<0\.01 GiB index.*0\.06 GiB recurrent state/);
  assert.doesNotMatch(panel.querySelector(".local-setup").textContent, /15.69 GB/, "host plan replaces static estimates");
  await click("apply");
  assert.equal(byId("context").value, "4096");
  assert.ok(plan.hidden, "preview no longer describes the draft");
  assert.deepEqual(posts, []);
  data.plan.candidates[0].eligible = false;
  data.plan.warnings.push("Not enough disk space.");
  change("autostart", true);
  change("memory_override", true);
  await click("save");
  assert.equal(document.querySelector("dialog"), null);
  assert.match(plan.textContent, /No eligible runtime.*disk space/);
  assert.ok(byId("save").disabled);
  assert.deepEqual(posts, []);
  data.plan.candidates[0].eligible = true;
  data.plan.warnings = [];
  await click("plan");
  await click("save");
  assert.match(document.querySelector("dialog").textContent, /memory checks overridden/i);
  await answer("Cancel");
  assert.deepEqual(posts, []);
});

test("Failed startup offers an exact alternative; cancel sends nothing and consent names the chosen target", async (t) => {
  const { posts, panel, data } = await setup(t, "managed");
  const fallback = { engine: "llama", accelerator: "cpu", repo: "owner/Muse-GGUF", offer: "aB-3_7.yZ" };
  Object.assign(data, { state: "error", error_code: "local_accelerator", message: "Failed smoke test", fallback,
    failures: [{ engine: "mlx", accelerator: "metal", code: "local_memory", message: "Low memory." }] });
  await click("refresh");
  assert.match(panel.querySelector(".local-server").textContent, /Unverified.*Failed smoke test/);
  assert.match(panel.querySelector(".local-server").textContent, /MLX · Metal: Low memory. Reduce context/);
  await click("fallback");
  assert.match(document.querySelector("dialog").textContent, /llama.cpp · CPU · owner\/Muse-GGUF.*tens of GB/);
  await answer("Cancel");
  assert.deepEqual(posts, []);
  await click("fallback");
  Object.assign(data, { state: "starting", fallback: null, message: "Installing…" });
  await answer("Use alternative");
  assert.deepEqual(posts, [["/local/fallback", { ...fallback, confirm: true }, "test"]]);
  assert.ok(byId("fallback").hidden);
});

test("An alternative needs an offer before it can be approved", async (t) => {
  const { data, posts } = await setup(t, "managed");
  for (const offer of [undefined, "", 42]) {
    data.fallback = { engine: "llama", accelerator: "cpu", repo: "owner/Muse-GGUF", offer };
    await click("refresh");
    assert.ok(byId("fallback").disabled);
    await click("fallback");
    assert.equal(document.querySelector("dialog"), null);
  }
  assert.deepEqual(posts, []);
});

test("Replacing an offer for the same target requires fresh consent after a stale response", async (t) => {
  const { data, panel, posts, replies } = await setup(t, "managed");
  const original = { engine: "llama", accelerator: "cpu", repo: "owner/Muse-GGUF", offer: "first" };
  data.fallback = original;
  await click("refresh");
  await click("fallback");
  data.settings.context = 4096;
  data.fallback = { ...original, offer: "second" };
  replies.push(Response.json({ error: { message: "Alternative changed." } }, { status: 409 }));
  await answer("Use alternative");
  assert.deepEqual(posts, [["/local/fallback", { ...original, confirm: true }, "test"]]);
  assert.match(panel.textContent, /Alternative changed/);
  assert.equal(byId("context").value, "4096");
  await click("fallback");
  await answer("Use alternative");
  assert.equal(posts.length, 2);
  assert.deepEqual(posts[1], ["/local/fallback", { ...data.fallback, confirm: true }, "test"]);
});

test("Starting the selected runtime remains possible when installation, repair or update is required", async (t) => {
  const { data, posts, panel } = await setup(t, "managed");
  const row = data.plan.candidates[0];
  data.settings.engine = "llama";
  const selected = { ...row, engine: "llama", recommended: false, compatible: false, repo: "owner/Muse-GGUF" };
  data.plan.candidates.push(selected);
  for (const [status, action] of [["installable", "Install"], ["repair_required", "Repair"], ["update_required", "Update"]]) {
    selected.status = status;
    await click("refresh");
    assert.equal(byId("start").textContent, `${action} and start`);
    assert.equal(byId("start").disabled, false);
    await click("start");
    assert.match(document.querySelector("dialog").textContent, /owner\/Muse-GGUF/);
    await answer("Cancel");
  }
  selected.eligible = false;
  selected.status = "incompatible";
  await click("refresh");
  assert.ok(byId("start").disabled);
  assert.match(panel.querySelector(".local-plan").textContent, /No eligible runtime/);
  assert.deepEqual(posts, []);
});

test("Dashboard distinguishes host VRAM from shared memory and confirmed activity; Off waits for consent", async (t) => {
  const { panel, posts, data } = await setup(t, "managed");
  const host = panel.querySelector(".local-hardware");
  Object.assign(data.hardware, { platform: "Windows", gpu: "Radeon 8060S", ram_gb: 128, vram_gb: 64, arch: "x86_64",
    unified: true, available: ["llama"], recommended: "llama", vulkan_available: true, disk_free_gb: 200,
    reason: "Vulkan detected.", caution: "Shared RAM.", gpu_devices: [{ name: "Radeon 8060S", unified: true, runtimes: ["vulkan"] }] });
  await click("refresh");
  assert.match(host.textContent, /Radeon 8060S.*128 GiB unified memory.*200 GiB disk free.*Vulkan/);
  assert.doesNotMatch(host.textContent, /64 GiB VRAM/);
  Object.assign(data.hardware, { gpu: "4070 Ti", unified: false, vram_gb: 12, gpu_devices: [], cuda_available: true });
  Object.assign(data, { state: "ready", verified: false, engine: "llama" });
  await click("refresh");
  assert.match(host.textContent, /4070 Ti.*12 GiB VRAM/);
  assert.equal(panel.querySelector(".badge").textContent, "Unverified");
  data.verified = true;
  await click("refresh");
  assert.equal(panel.querySelector(".badge").textContent, "Ready");
  await click("off");
  await click("save");
  assert.match(document.querySelector("dialog").textContent, /stops the current managed server/);
  await answer("Cancel");
  assert.deepEqual(posts, []);
  await click("save");
  data.settings.mode = data.state = "off";
  data.verified = false;
  await answer("Stop and save");
  assert.deepEqual(posts, [["/local", { settings: data.settings, confirm: true }, "test"]]);
  assert.equal(panel.querySelector(".badge").textContent, "Off");
  assert.match(panel.querySelector(".local-performance").textContent, /local\/muse \(configured\)/);
});

test("An older status read cannot overwrite a confirmed stop", async (t) => {
  const { panel, replies, data } = await setup(t, "managed");
  data.state = "ready";
  await click("refresh");
  const old = Response.json(data);
  const { promise, resolve } = Promise.withResolvers();
  replies.push(promise);
  await click("refresh");
  data.state = "stopped";
  await click("stop");
  resolve(old);
  await idle();
  assert.equal(panel.querySelector(".badge").textContent, "Stopped");
});

test("Large context and request limits use the same values for preview and confirmed save", async (t) => {
  const { data, plans, posts, tab } = await setup(t);
  await click("managed");
  for (const [key, min, max] of [["context", 512, 16777216], ["max_tokens", 1, 1048576], ["timeout", 1, 604800],
    ["queue_timeout", 0, 3600], ["prompt_timeout", 1, 604800], ["first_token_timeout", 1, 604800], ["idle_timeout", 1, 604800]]) {
    for (const value of [min - 1, min + 0.5, max + 1]) {
      change(key, value);
      assert.ok(byId("save").disabled && byId("plan").disabled, `${key}: ${value}`);
    }
    change(key, max);
    assert.equal(byId("plan").disabled, false, key);
  }
  await click("plan");
  const proposed = plans[0][1].settings;
  assert.deepEqual(proposed, { ...data.settings, mode: "managed", context: 16777216, max_tokens: 1048576,
    queue_timeout: 3600, timeout: 604800, first_token_timeout: 604800, prompt_timeout: 604800, idle_timeout: 604800 });
  await click("save");
  assert.match(document.querySelector("dialog").textContent, /16777216 tokens/);
  data.settings = proposed;
  await answer("Save setup");
  assert.deepEqual(posts[0][1], { confirm: true, settings: proposed });
  assert.equal(tab.unsaved(), false);
});

test("Preview, restore and tune without an implicit downgrade or write; live readings stay separate", async (t) => {
  const { data, panel, plans, posts, tab } = await setup(t, "managed");
  data.profiles = { quality: { context: 1048576, tuning: { kv_bits: 8 }, timeout: 456 } };
  data.plan.tuning_schema = { kv_bits: { type: "int", label: "Cache bits", choices: ["4", "8"], min: 4, max: 8, help: "Lower uses less memory." } };
  data.plan.context = { native: 1048576, configured: 8192, used: 0, effective: 8192, safe: 65536, verified: null };
  data.plan.breakdown = { index_gb: 0.25, recurrent_gb: 0.1 };
  Object.assign(data.plan.candidates[0], { allocation: { ram_gb: 24, shared: true, gpu_gb: 18, gpu_layers: 42 },
    architecture: { attention: "GQA", heads: 32, kv_heads: 2, sliding_layers: 39, sliding_window: 2048 } });
  Object.assign(data, { state: "ready", verified: true, requested: { kv_bits: 4, context: 8192 }, effective: { context: 8192 } });
  await click("refresh");
  const plan = panel.querySelector(".local-plan");
  assert.match(plan.textContent, /0.25 GiB index.*0.1 GiB recurrent state/);
  assert.match(plan.textContent, /GQA.*32 heads.*39 sliding layers/);
  assert.match(plan.textContent, /24 GiB shared RAM.*42 GPU layers/);
  assert.match(panel.querySelector(".local-server").textContent, /Cache bits4 → Not reported.*context8192 → 8192/);
  assert.equal(tab.unsaved(), false);
  change("profile", "quality");
  assert.equal(byId("context").value, "8192");
  assert.ok(!byId("restore-profile").hidden);
  await click("restore-profile");
  assert.equal(byId("context").value, "1048576");
  assert.equal(byId("timeout").value, "456");
  assert.equal(byId("tuning-kv_bits").value, "8");
  data.plan.suggested = { context: 65536, tuning: { kv_bits: 4 } };
  await click("plan");
  assert.equal(plans[0][1].settings.tuning.kv_bits, 8);
  assert.match(plan.textContent, /1048576 → 65536\nCache bits: 8 → 4/);
  assert.equal(byId("context").value, "1048576");
  await click("apply");
  assert.equal(byId("context").value, "65536");
  assert.equal(byId("tuning-kv_bits").value, "4");
  await click("plan");
  assert.equal(plans.at(-1)[1].settings.tuning.kv_bits, 4);
  assert.equal(plans.at(-1)[1].settings.profile, "quality");
  change("engine", "llama");
  assert.ok(byId("save").disabled && byId("plan").disabled);
  assert.equal(byId("tuning-kv_bits"), null);
  await click("reset-tuning");
  assert.equal(byId("plan").disabled, false);
  change("engine", "auto");
  await click("plan");
  change("tuning-kv_bits", "8");
  change("tuning-kv_bits", "");
  await click("plan");
  assert.deepEqual(plans.at(-1)[1].settings.tuning, {});
  await click("discard");
  assert.equal(tab.unsaved(), false);
  assert.deepEqual(posts, []);
});

test("GGUF file and vision controls are scoped, and Connect clears managed settings", async (t) => {
  const { data, plans, posts } = await setup(t, "managed");
  change("engine", "llama");
  change("vision", true);
  change("projector", "q5_k_m");
  for (const name of ["C:\\chat.gguf", "../chat.gguf", "chat.md", "CON.gguf", "dir//chat.gguf", "https://example.org/model.gguf"]) {
    change("model_file", name);
    assert.equal(byId("model_file").getAttribute("aria-invalid"), "true", name);
  }
  const file = "UD-Q4_K_XL/Muse-UD-Q4_K_XL.gguf";
  change("model_file", file);
  change("revision", "main");
  assert.ok(byId("plan").disabled);
  change("revision", "a".repeat(40));
  await click("plan");
  assert.equal(plans[0][1].settings.model_file, file);
  assert.equal(plans[0][1].settings.projector, "q5_k_m");
  change("vision", false);
  await click("plan");
  assert.equal(plans[1][1].settings.projector, "auto");
  await click("discard");
  data.settings = { ...plans[0][1].settings, tuning: { threads: 3 } };
  await click("refresh");
  await click("external");
  change("model", "test");
  change("queue_timeout", 19);
  await click("save");
  assert.deepEqual(posts[0][1].settings, { ...data.settings, mode: "external", preset: "custom", model: "test", queue_timeout: 19,
    tuning: {}, revision: "", model_file: "", projector: "auto" });
});

test("A new status during review or leaving and returning invalidates consent", async (t) => {
  const { data, posts, tab } = await setup(t, "managed");
  await click("start");
  data.settings.context = 16384;
  await click("refresh");
  await answer("Download and start");
  assert.deepEqual(posts, []);
  assert.equal(byId("context").value, "16384");
  await click("start");
  tab.hide();
  tab.show();
  await idle();
  await answer("Download and start");
  assert.deepEqual(posts, []);
});

test("A status poll replacing just the alternative offer withdraws pending approval", async (t) => {
  const { data, posts, panel } = await setup(t, "managed");
  data.fallback = { engine: "llama", accelerator: "cpu", repo: "owner/Muse-GGUF", offer: "first" };
  await click("refresh");
  await click("fallback");
  data.fallback.offer = "second";
  t.mock.timers.tick(5000);
  await idle();
  await answer("Use alternative");
  assert.deepEqual(posts, []);
  assert.match(panel.textContent, /alternative changed/i);
});

test("Remote management and lab actions use the selected device only, not the proxy's model", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  const data = snapshot("managed");
  delete data.settings.url;
  const row = { id: "studio", binding: "e".repeat(64), name: "Studio", address: "https://192.168.0.2:1234", online: true, allow_management: true, snapshot: data };
  const requests = [];
  globalThis.sessionStorage = { getItem: () => row.id };
  t.after(() => { delete globalThis.sessionStorage; });
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (url === "/ui/api/session") return Response.json({ token: "test" });
    if (url === "/ui/api/local/devices") return Response.json({ devices: [row] });
    if (options.method === "GET") return Response.json(snapshot("off"));
    const request = JSON.parse(options.body);
    requests.push([url, request]);
    return Response.json(data);
  });
  const panel = document.createElement("section");
  document.body.append(panel);
  const tab = createLocalInference(panel);
  t.after(() => { tab.hide(); panel.remove(); document.querySelector("dialog")?.close(); });
  tab.show();
  await idle();
  assert.ok(byId("external").hidden);
  assert.equal(tab.unsaved(), false);
  const lab = panel.querySelector(".local-lab");
  lab.querySelectorAll("button").find((item) => item.textContent === "Detect hardware").click();
  await idle();
  assert.ok(requests.some(([, request]) => request.path === "/local/detect"));
  await click("start");
  assert.match(document.querySelector("dialog").textContent, /Studio.*192\.168\.0\.2/);
  await answer("Download and start");
  change("context", 12000);
  await click("plan");
  assert.equal(requests.at(-1)[1].path, "/local/plan");
  assert.ok(!Object.hasOwn(requests.at(-1)[1].body.settings, "url"));
  assert.ok(requests.some(([, request]) => request.path === "/local/start" && request.body.confirm));
  assert.ok(requests.every(([url, request]) => url === "/ui/api/local/device" && request.device === row.id));
  await click("discard");
  await click("start");
  row.online = false;
  t.mock.timers.tick(16000);
  await idle();
  await answer("Download and start");
  assert.equal(requests.filter(([, request]) => request.path === "/local/start").length, 1, "never reroute or reuse consent after an outage");
  row.online = true;
  t.mock.timers.tick(16000);
  await idle();
  await click("refresh");
  await click("start");
  assert.match(document.querySelector("dialog").textContent, /Studio/);
  row.binding = "f".repeat(64);
  t.mock.timers.tick(16000);
  await idle();
  await answer("Download and start");
  assert.equal(requests.filter(([, request]) => request.path === "/local/start").length, 1, "do not transfer approval to a replacement");
  assert.ok(!requests.some(([, request]) => request.binding === row.binding));
  assert.ok(requests.every(([, request]) => request.binding === "e".repeat(64)));
});

test("Fresh #local dashboard: keyboard navigation, restart warning and separate repair settings", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval", "Date"], now: Date.now() });
  globalThis.history = { replaceState(_state, _title, hash) { location.hash = hash; } };
  t.after(() => { delete globalThis.history; });
  const control = { id: "first", restart: { possible: true }, waiting: [{ key: "A", label: "test", pending: "1" }], put_back: [], running_requests: 0, signing_in: [], after: { moves: false, url: "http://localhost/ui" } };
  const calls = await loadDashboard(t, { session: { token: "test" }, usage: { updated_at: new Date().toISOString() }, control,
    settings: { groups: [{ name: "Local assistance", settings: [{ key: "QWEN_PROXY_MLX_MODE", label: "Mode", kind: "str", input: "text", value: "off", default: "off" }] }] },
    local: snapshot(), devices: Response.json({ error: { message: "Roster unavailable" } }, { status: 503 }) }, "#local");
  assert.deepEqual(calls.filter(([, url]) => url.includes("/local")), [["GET", "/ui/api/local/devices"], ["GET", "/ui/api/local"]]);
  assert.equal(document.getElementById("panel-local").hidden, false);
  await click("managed");
  change("context", 12000);
  document.getElementById("tab-local").dispatchEvent(new Event("keydown", { key: "ArrowLeft" }));
  await idle();
  assert.equal(location.hash, "#providers");
  assert.ok(document.querySelector('#panel-providers a[href="#local"]'));
  document.getElementById("banner-restart").querySelectorAll("button").find((item) => item.textContent === "Restart now").click();
  await idle();
  assert.match(document.querySelector("dialog").textContent, /changes in Local models/);
  document.querySelector("dialog").close();
  document.getElementById("tab-settings").click();
  await idle();
  assert.match(document.querySelector('#panel-settings a[href="#local"]').textContent, /repairs/);
  document.getElementById("tab-local").click();
  await idle();
  assert.equal(byId("context").value, "12000");
  assert.deepEqual(calls.filter(([method]) => method !== "GET"), []);
});
