import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { createLocalDevices } = await load("local_devices.js");
const { get, post, session } = await load("api.js");
const idle = () => new Promise((resolve) => setImmediate(resolve));
const control = (id) => document.getElementById(`local-device-${id}`);
const labBinding = "a".repeat(64);
const denBinding = "b".repeat(64);
const model = "local/muse-glimmer-1.5-30b";
const snapshot = () => ({
  settings: { mode: "managed", context: 8192 }, state: "ready", verified: true, model_id: model,
  hardware: { platform: "Linux", cpu: "Zen", gpu: "Discrete", ram_gb: 64, vram_gb: 24, disk_free_gb: 208, installed_engines: { llama: "b7000" } },
  telemetry: { power_w: 130, temperature_c: 71, ram_available_gb: 19 }, inventory: [{ repo: "owner/model", quant: "Q4", complete: false }],
  active: 1, queued: 2, samples: [{ model, ok: true, duration_ms: 2000, first_ms: 120, completion: 42 }],
});
const remote = (id = "lab", props = {}) => ({ id, name: `Desk ${id}`, address: "https://10.0.0.3:8000", online: true,
  binding: id === "den" ? denBinding : labBinding, allow_inference: true, allow_management: true, allow_automatic: true, latency_ms: 17, snapshot: snapshot(), ...props });

function choose(id, value) {
  const item = control(id);
  item.value = value;
  item.dispatchEvent(new Event(id === "prompt" ? "input" : "change"));
}

async function answer(text) {
  document.querySelector("dialog").querySelectorAll("button").find((btn) => btn.textContent === text).click();
  await idle();
}

async function setup(t, devices = [remote()], selected = null) {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const data = { devices, here: snapshot(), reloads: 0, refreshed: 0, calls: [], chats: [], storage: new Map() };
  const original = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
  if (selected) data.storage.set("qwen-proxy.local-device", selected);
  Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: {
    getItem: (key) => data.storage.get(key) ?? null, setItem: (key, value) => data.storage.set(key, value), removeItem: (key) => data.storage.delete(key),
  } });
  globalThis.location = { host: "localhost:8000", reload() { data.reloads++; } };
  t.mock.method(globalThis, "fetch", async (url, init) => {
    if (url === "/v1/chat/completions") {
      data.chats.push(init);
      return data.reply ?? Response.json({ model, choices: [{ message: { content: "<b>reply</b>" } }] });
    }
    if (url === "/ui/api/session") return data.session ?? Response.json({ token: "dashboard-token" });
    data.calls.push([init.method, url, init.body && JSON.parse(init.body)]);
    if (url === "/ui/api/local/devices") return data.failed ? Response.json({}, { status: 503 }) : Response.json({ devices: data.devices });
    if (url === "/ui/api/local/device") return data.action ?? Response.json(data.devices[0].snapshot);
    return data.here instanceof Response ? data.here : Response.json(data.here);
  });
  const ui = createLocalDevices({ get, post, refresh() { data.refreshed++; }, dirty: () => data.dirty });
  document.body.append(ui.node);
  t.after(() => {
    ui.stop();
    ui.node.remove();
    document.querySelector("dialog")?.close();
    delete globalThis.location;
    if (original) Object.defineProperty(globalThis, "sessionStorage", original);
    else delete globalThis.sessionStorage;
  });
  assert.deepEqual(data.calls, []);
  ui.start();
  if (!selected) ui.update(data.here);
  await idle();
  return Object.assign(data, ui);
}

test("empty roster still shows this host, local calls and options are unchanged, hiding stops discovery", async (t) => {
  const ui = await setup(t, []);
  assert.equal(ui.node.hidden, false);
  assert.equal(ui.node.querySelectorAll("article").length, 1);
  assert.ok(ui.node.querySelector('[data-device="here"] .device-graphs'));
  assert.ok(ui.node.querySelector(".device-target").hidden);
  assert.ok(ui.node.querySelector(".device-chat").hidden);
  assert.equal(ui.get, get);
  assert.equal(ui.post, post);
  assert.deepEqual(ui.calls, [["GET", "/ui/api/local/devices", undefined]]);
  ui.failed = true;
  ui.stop();
  t.mock.timers.tick(90000);
  await idle();
  assert.equal(ui.calls.length, 1);
  ui.start();
  await idle();
  assert.equal(ui.calls.length, 2);
  assert.equal(ui.node.hidden, false);
  assert.match(ui.node.textContent, /Could not refresh device status/);
  assert.deepEqual(ui.chats, []);
});

test("side by side host status, shared memory, metrics and permissions survive refresh", async (t) => {
  const ui = await setup(t, [remote(), remote("den", { online: false, snapshot: null, error: "Unreachable", allow_management: false })]);
  assert.equal(ui.node.hidden, false);
  ui.here.hardware.unified = true;
  ui.update(ui.here);
  const [here, lab, den] = ui.node.querySelectorAll("article");
  assert.match(here.textContent, /localhost:8000.*Unified RAM64 GiB/);
  assert.doesNotMatch(here.textContent, /VRAM/);
  assert.match(lab.textContent, /Desk labOnline.*10\.0\.0\.3:8000.*17 ms.*Ready.*Verified.*Linux.*Zen.*Discrete.*19 GiB free.*VRAM24 GiB.*208 GiB free/);
  assert.match(lab.textContent, /llama b7000.*owner\/model.*Q4.*partial.*1 active.*2 queued.*21 tok\/s.*120 ms.*71 °C.*130 W/);
  assert.match(den.textContent, /Offline.*Unreachable/);
  assert.ok(control("picker").options.at(-1).disabled);
  const details = lab.querySelector("details");
  details.open = true;
  details.querySelector("summary").focus();
  ui.devices[0].snapshot.telemetry.temperature_c = 0;
  t.mock.timers.tick(15000);
  await idle();
  assert.equal(lab.querySelector("details"), details);
  assert.ok(details.open);
  assert.equal(document.activeElement, details.querySelector("summary"));
  assert.match(lab.textContent, /Temperature0 °C/);
});

test("Qwen verification is a live yes/no badge, never a stale detail or a remote control", async (t) => {
  const lab = remote("lab", { allow_management: false, allow_inference: false, snapshot: { state: "off", qwen_verification: true } });
  const den = remote("den");
  const ui = await setup(t, [lab, den]);
  const [here, first, second] = ui.node.querySelectorAll("article");
  const refresh = async () => { t.mock.timers.tick(5000); await idle(); };
  const needed = /Qwen verification needed/;
  assert.match(first.querySelector(".badge-warn").textContent, needed);
  assert.match(first.textContent, /Complete.*that device/);
  assert.equal(first.querySelector("button, a"), null);
  assert.doesNotMatch(second.textContent, needed);
  ui.update({ ...ui.here, qwen_verification: true });
  assert.match(here.textContent, needed);
  ui.update(null);
  assert.doesNotMatch(here.textContent, needed);
  lab.online = false;
  den.snapshot.qwen_verification = true;
  await refresh();
  assert.doesNotMatch(first.textContent, needed);
  assert.match(second.textContent, needed);
  lab.online = true;
  for (const value of [false, null, "true", 1, { name: "private" }, undefined]) {
    lab.snapshot.qwen_verification = value;
    await refresh();
    assert.doesNotMatch(first.textContent, /Qwen verification needed|private/);
  }
  ui.failed = true;
  await refresh();
  assert.doesNotMatch(ui.node.textContent, needed);
  assert.ok(ui.calls.every(([method]) => method === "GET"));
});

test("device details distinguish detected components from private engines and readiness", async (t) => {
  const ui = await setup(t);
  const here = ui.node.querySelector('[data-device="here"]');
  const runtime = { name: "MLX-VLM", version: "1.2", source: "assistant", usable: true };
  ui.here.hardware.runtimes = [runtime, { name: "MLX core", source: "current", usable: false }];
  ui.here.state = "stopped";
  ui.update(ui.here);
  assert.match(here.textContent, /Neura-managed.*llama b7000.*Detected.*MLX-VLM.*1\.2.*MLX core.*unavailable/i);
  ui.here.hardware.installed_engines = {};
  ui.update(ui.here);
  assert.match(here.textContent, /Detected.*MLX-VLM/);
  assert.doesNotMatch(here.textContent, /No engines|Ready|Verified|b7000/);
});

test("switch requires confirmation, stores just the target in this tab and does not retarget existing drafts", async (t) => {
  const ui = await setup(t);
  ui.dirty = true;
  choose("picker", "lab");
  assert.match(document.querySelector("dialog").textContent, /unsaved changes.*Desk lab/);
  await answer("Cancel");
  assert.equal(control("picker").value, "here");
  assert.equal(ui.reloads, 0);
  choose("picker", "lab");
  await answer("Switch and reload");
  assert.equal(ui.reloads, 1);
  assert.deepEqual([...ui.storage.values()], ["lab"]);
  assert.equal(control("picker").value, "here");
  assert.equal(ui.calls.length, 1);
});

test("a remote target wraps reads, plans and writes; action failure never submits to this proxy", async (t) => {
  const ui = await setup(t, [remote()], "lab");
  assert.match(ui.node.textContent, /Target: Desk lab/);
  assert.deepEqual(ui.calls.map(([, url]) => url), ["/ui/api/local/devices", "/ui/api/local"]);
  const result = await ui.get("/local");
  result.hardware.cpu = "Lab CPU";
  ui.update(result);
  assert.match(ui.node.querySelector('[data-device="lab"]').textContent, /Lab CPU/);
  assert.doesNotMatch(ui.node.querySelector('[data-device="here"]').textContent, /Lab CPU/);
  const settings = { mode: "managed", url: "http://localhost:1000" };
  await ui.post("/local/plan", { settings });
  assert.equal(settings.url, "http://localhost:1000");
  await assert.rejects(ui.post("/local", { settings: { mode: "external" } }), /managed/);
  await ui.post("/local/start", { confirm: true }, { shouldSend: () => false });
  ui.action = Response.json({}, { status: 503 });
  await assert.rejects(ui.post("/local/stop", {}), /503/);
  await assert.rejects(ui.post("/local/check", { url: "localhost" }), /managed/);
  await assert.rejects(ui.post("/settings", {}), /Unsupported/);
  assert.deepEqual(ui.calls.slice(2), [
    ["POST", "/ui/api/local/device", { device: "lab", binding: labBinding, method: "GET", path: "/local", body: {} }],
    ["POST", "/ui/api/local/device", { device: "lab", binding: labBinding, method: "POST", path: "/local/plan", body: { settings: { mode: "managed" } } }],
    ["POST", "/ui/api/local/device", { device: "lab", binding: labBinding, method: "POST", path: "/local/stop", body: {} }],
  ]);
});

test("lost, malformed and missing device lists still let the user return home", async (t) => {
  const ui = await setup(t, [], "gone");
  assert.equal(ui.node.hidden, false);
  await assert.rejects(ui.get("/local"), /unavailable/);
  ui.devices = [remote("gone"), remote("gone")];
  t.mock.timers.tick(15000);
  await idle();
  await assert.rejects(ui.post("/local/stop", {}), /unavailable/);
  ui.failed = true;
  t.mock.timers.tick(15000);
  await idle();
  assert.ok(ui.calls.every(([method, path]) => method === "GET" && ["/ui/api/local/devices", "/ui/api/local"].includes(path)));
  assert.equal(ui.node.querySelector(".device-target").hidden, false);
  choose("picker", "here");
  await answer("Switch and reload");
  assert.equal(ui.storage.size, 0);
  assert.equal(ui.reloads, 1);
});

test("single-turn device chat works with the hub off; uses only its prompt and exact destination, never credentials", async (t) => {
  const ui = await setup(t, [remote("lab", { allow_management: false })]);
  ui.update({ ...ui.here, settings: { mode: "off" }, state: "off" });
  const here = ui.node.querySelector('[data-device="here"]');
  assert.match(here.textContent, /Local chat off/);
  assert.doesNotMatch(here.textContent, /local\/muse/);
  choose("destination", "lab");
  choose("prompt", "Draft");
  control("send").click();
  assert.match(document.querySelector("dialog").textContent, /local\/muse-glimmer-1\.5-30b.*Desk lab.*10\.0\.0\.3/);
  await answer("Cancel");
  assert.deepEqual(ui.chats, []);
  control("send").click();
  await answer("Send prompt");
  assert.equal(ui.chats.length, 1);
  const [init] = ui.chats;
  assert.equal(init.method, "POST");
  assert.equal(init.credentials, "omit");
  assert.equal(init.redirect, "error");
  assert.equal(init.mode, "same-origin");
  assert.deepEqual(init.headers, { "Content-Type": "application/json", "X-Local-Device": "lab", "X-Local-Bindings": `lab:${labBinding}` });
  assert.deepEqual(JSON.parse(init.body), { model, messages: [{ role: "user", content: "Draft" }], stream: false });
  assert.equal(ui.node.querySelector(".device-answer").textContent, "<b>reply</b>");
  assert.equal(ui.node.querySelector("b"), null);
  assert.equal(control("prompt").value, "");
  assert.equal(ui.storage.size, 0);
  ui.update(ui.here);
  choose("destination", "here");
  choose("prompt", "Next");
  ui.reply = Response.json({ error: { message: "private details" } }, { status: 403 });
  control("send").click();
  await answer("Send prompt");
  assert.equal(ui.chats.length, 2);
  assert.equal(ui.chats[1].headers["X-Local-Device"], "here");
  assert.ok(!Object.hasOwn(ui.chats[1].headers, "X-Local-Bindings"));
  assert.deepEqual(JSON.parse(ui.chats[1].body).messages, [{ role: "user", content: "Next" }]);
  assert.match(ui.node.textContent, /HTTP 403/);
  assert.doesNotMatch(ui.node.textContent, /private details/);
});

test("automatic placement is per-model and per-prompt; only checked, authorized devices appear in the request", async (t) => {
  const ui = await setup(t, [remote(), remote("den"), remote("manual", { allow_automatic: false }),
    remote("other", { snapshot: { ...snapshot(), model_id: "local/other" } }), remote("blocked", { allow_inference: false }),
    remote("unverified", { snapshot: { ...snapshot(), verified: false } }), remote("external", { snapshot: { ...snapshot(), settings: { mode: "external" } } }),
    remote("invalid", { snapshot: { ...snapshot(), model_id: "local/muse@project" } }), remote("offline", { online: false })]);
  assert.deepEqual(control("destination").options.map((item) => item.value), ["", "here", "lab", "den", "manual", "other", model, "local/other"]);
  assert.deepEqual(control("route").options.map((item) => item.value), ["auto", "generation", "quality", "context", "latency", "throughput", "power"]);
  choose("destination", model);
  choose("route", "power");
  choose("prompt", "One request");
  const checks = () => ui.node.querySelectorAll('input[type="checkbox"]');
  assert.ok(control("send").disabled);
  assert.deepEqual(checks().map((input) => input.value), ["here", "lab", "den"]);
  assert.ok(checks().every((input) => !input.checked));
  for (const input of checks().slice(1)) {
    input.checked = true;
    input.dispatchEvent(new Event("change"));
  }
  control("send").click();
  const confirmation = document.querySelector("dialog").textContent;
  assert.match(confirmation, /Power efficiency.*Desk lab.*Desk den/);
  assert.doesNotMatch(confirmation, /manual|here|other/);
  await answer("Send prompt");
  assert.equal(ui.chats.length, 1);
  assert.deepEqual(ui.chats[0].headers, { "Content-Type": "application/json", "X-Local-Route": "power", "X-Local-Allow": "lab,den",
    "X-Local-Bindings": `lab:${labBinding},den:${denBinding}` });
  choose("prompt", "Second request");
  assert.ok(checks().every((input) => !input.checked));
  assert.ok(control("send").disabled);
});

test("automatic chat binds only the selected remotes and never displays their bindings", async (t) => {
  const ui = await setup(t, [remote(), remote("den")]);
  choose("destination", model);
  choose("prompt", "One request");
  for (const input of ui.node.querySelectorAll('input[type="checkbox"]')) {
    input.checked = input.value !== "lab";
    input.dispatchEvent(new Event("change"));
  }
  control("send").click();
  assert.doesNotMatch(document.body.textContent, /[a-f0-9]{64}/);
  await answer("Send prompt");
  assert.deepEqual(ui.chats[0].headers, { "Content-Type": "application/json", "X-Local-Route": "auto", "X-Local-Allow": "here,den",
    "X-Local-Bindings": `den:${denBinding}` });
  assert.doesNotMatch(ui.chats[0].body, /[a-f0-9]{64}/);
  assert.doesNotMatch(ui.node.textContent, /[a-f0-9]{64}/);
  assert.equal(ui.storage.size, 0);
});

test("missing or malformed bindings never authorize chat, switching or setup", async (t) => {
  const invalid = [undefined, "", "A".repeat(64), "a".repeat(63), "a".repeat(65), "g".repeat(64), [labBinding]];
  const rows = invalid.map((binding, i) => remote(`bad-${i}`, { binding }));
  const ui = await setup(t, [...rows, remote()], "bad-0");
  assert.deepEqual(control("destination").options.map((opt) => opt.value), ["", "here", "lab", model]);
  assert.ok(control("picker").options.filter((opt) => opt.value.startsWith("bad-")).every((opt) => opt.disabled));
  await assert.rejects(ui.post("/local/stop"), /unavailable/);
  assert.ok(ui.calls.every(([method]) => method === "GET"));
});

test("a binding change resets the destination before review and cancels automatic consent during review", async (t) => {
  const ui = await setup(t);
  choose("destination", "lab");
  choose("prompt", "Sensitive");
  ui.devices[0].binding = denBinding;
  t.mock.timers.tick(15000);
  await idle();
  assert.equal(control("destination").value, "");
  assert.ok(control("send").disabled);
  choose("destination", model);
  const check = ui.node.querySelectorAll('input[type="checkbox"]').find((input) => input.value === "lab");
  check.checked = true;
  check.dispatchEvent(new Event("change"));
  control("send").click();
  ui.devices[0].binding = labBinding;
  t.mock.timers.tick(15000);
  await idle();
  await answer("Send prompt");
  assert.deepEqual(ui.chats, []);
  assert.equal(control("prompt").value, "Sensitive");
  assert.match(ui.node.textContent, /changed/);
});

test("a replacement at the same address cannot inherit a pending setup switch", async (t) => {
  const ui = await setup(t);
  choose("picker", "lab");
  ui.devices[0].binding = denBinding;
  t.mock.timers.tick(15000);
  await idle();
  await answer("Switch and reload");
  assert.equal(ui.storage.size, 0);
  assert.equal(ui.reloads, 0);
  assert.match(ui.node.textContent, /changed/);
});

test("a binding change while waiting for a dashboard token prevents the POST", async (t) => {
  const ui = await setup(t, [remote()], "lab");
  const { promise, resolve } = Promise.withResolvers();
  ui.session = promise;
  const token = session(true);
  const request = ui.post("/local/stop");
  await idle();
  ui.devices[0].binding = denBinding;
  t.mock.timers.tick(15000);
  await idle();
  resolve(Response.json({ token: "dashboard-token" }));
  await token;
  await assert.rejects(request, /Device changed/);
  assert.ok(ui.calls.every(([method]) => method === "GET"));
});

test("a replacement cannot receive a draft or return a pending management reply", async (t) => {
  const ui = await setup(t, [remote()], "lab");
  const { promise, resolve } = Promise.withResolvers();
  ui.action = promise;
  const request = ui.get("/local");
  await idle();
  ui.devices[0].binding = denBinding;
  t.mock.timers.tick(15000);
  await idle();
  resolve(Response.json(snapshot()));
  await assert.rejects(request, /Device changed/);
  await assert.rejects(ui.post("/local/start", { confirm: true }), /unavailable|changed/);
  assert.equal(ui.calls.filter(([method]) => method === "POST").length, 1);
  assert.match(ui.node.textContent, /changed.*reload/i);
  assert.doesNotMatch(ui.node.textContent, /[a-f0-9]{64}/);
});

test("a destination or permission change during confirmation never silently transfers the prompt", async (t) => {
  const ui = await setup(t);
  choose("destination", "lab");
  choose("prompt", "Sensitive");
  control("send").click();
  ui.devices[0].allow_inference = false;
  t.mock.timers.tick(15000);
  await idle();
  await answer("Send prompt");
  assert.deepEqual(ui.chats, []);
  assert.equal(control("destination").value, "");
  assert.equal(control("prompt").value, "Sensitive");
  assert.ok(control("send").disabled);
  assert.match(ui.node.textContent, /changed/);
});

test("revoked management cannot apply a pending reply to a different device", async (t) => {
  const ui = await setup(t, [remote()], "lab");
  const { promise, resolve } = Promise.withResolvers();
  ui.action = promise;
  const request = ui.get("/local");
  await idle();
  ui.devices[0].allow_management = false;
  t.mock.timers.tick(15000);
  await idle();
  resolve(Response.json(snapshot()));
  await assert.rejects(request, /Device changed/);
  await assert.rejects(ui.post("/local/start", { confirm: true }), /unavailable/);
  assert.equal(ui.calls.filter(([method]) => method === "POST").length, 1);
  assert.match(ui.node.textContent, /Management disabled/);
});

test("opening Local models on a failed remote read keeps the switcher reachable and never renders local setup", async (t) => {
  const { createLocalInference } = await load("local_inference.js");
  const ui = await setup(t, [remote()], "lab");
  ui.stop();
  ui.node.remove();
  ui.calls.length = 0;
  ui.action = Response.json({ error: { message: "Peer unavailable" } }, { status: 503 });
  const panel = document.createElement("section");
  document.body.append(panel);
  const tab = createLocalInference(panel);
  t.after(() => { tab.hide(); panel.remove(); });
  tab.show();
  await idle();
  assert.match(panel.textContent, /Target: Desk lab.*Peer unavailable/s);
  assert.ok(panel.querySelector(".local-layout").hidden);
  assert.equal(panel.querySelector(".local-devices").hidden, false);
  assert.deepEqual(ui.calls.filter(([method]) => method === "POST"), [
    ["POST", "/ui/api/local/device", { device: "lab", binding: labBinding, method: "GET", path: "/local", body: {} }],
  ]);
  choose("picker", "here");
  await answer("Switch and reload");
  assert.equal(ui.reloads, 1);
  assert.deepEqual(ui.chats, []);
});

test("device cards sample once per refresh, show missing readings and clear offline plots", async (t) => {
  const ui = await setup(t);
  const [here, lab] = ui.node.querySelectorAll(".device-graphs");
  const metric = (node, i) => node.querySelectorAll(".device-metric")[i];
  assert.match(metric(here, 0).getAttribute("aria-label"), /CPU.*Not reported/);
  assert.match(metric(lab, 3).textContent, /21 tok\/s/);
  ui.update({ ...ui.here, telemetry: { cpu_percent: 0, gpu_percent: null } });
  assert.match(metric(here, 0).textContent, /0%/);
  assert.match(metric(here, 1).getAttribute("aria-label"), /Not reported/);
  ui.devices[0].snapshot.telemetry.cpu_percent = 41;
  t.mock.timers.tick(5000);
  await idle();
  assert.match(metric(lab, 0).textContent, /41%/);
  ui.devices[0].online = false;
  t.mock.timers.tick(5000);
  await idle();
  assert.ok(lab.hidden);
  assert.equal(lab.querySelector("svg"), null);
  assert.equal(ui.calls.length, 3);
});

test("Failed local reads with a remote target clear this proxy's readings only", async (t) => {
  const ui = await setup(t, [remote()], "lab");
  const here = ui.node.querySelector('[data-device="here"]');
  assert.match(here.textContent, /Online.*Ready.*71 °C/);
  ui.here = Response.json({}, { status: 503 });
  t.mock.timers.tick(5000);
  await idle();
  assert.doesNotMatch(here.textContent, /Online|Ready|71 °C/);
  assert.deepEqual(control("destination").options.map((option) => option.value), ["", "lab", model]);
  ui.here = snapshot();
  t.mock.timers.tick(5000);
  await idle();
  assert.match(here.textContent, /Online.*Ready.*71 °C/);
});

test("pinned remote selection explains Stop only without altering the destination or allowing remote pairing", async (t) => {
  const ui = await setup(t, [remote()], "lab");
  const destination = ui.node.querySelector(".device-target strong");
  const before = destination.textContent;
  for (const key of ["weights_id", "runtime_id"]) {
    const next = snapshot();
    next.settings[key] = "a".repeat(32);
    ui.update(next);
    const warning = ui.node.querySelectorAll("p").find((p) => /Stop only/.test(p.textContent));
    assert.equal(warning.hidden, false);
    assert.equal(destination.textContent, before);
    ui.update(snapshot());
    assert.ok(warning.hidden);
  }
  await assert.rejects(ui.post("/local/pairing/invite", {}), /Unsupported/);
  assert.ok(ui.calls.every(([method]) => method === "GET"));
});
