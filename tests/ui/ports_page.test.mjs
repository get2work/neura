// "Ports and firewall" through the real entry point (app.js): the entry that comes and goes with the app's switch, its address, the arrow
// keys, the palette, and the line in Settings. No browser and no firewall.
import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load, loadDashboard } from "./assets.mjs";

const idle = async () => { for (let i = 0; i < 30; i++) await new Promise((resolve) => setImmediate(resolve)); };

test("the entry is there only while the switch is on, and the address leads to it", async (t) => {
  t.mock.timers.enable({ apis: ["setInterval", "setTimeout"] });
  globalThis.history = { replaceState(_state, _title, hash) { location.hash = hash; } };
  t.after(() => { delete globalThis.history; });
  const off = { here: true, on: false, app: true, message: "Switch it on in the Neura app." };
  const row = (id, state, level) => ({ id, name: id, state, level, title: state, message: "", reach: "wireguard", actions: [] });
  const responses = { session: { token: "stub" }, status: { server: {}, health: {} }, usage: { updated_at: new Date().toISOString() }, switch: off,
    ports: { platform: "windows", checked_at: null, firewall: null, notes: [], ports: [row("wireguard", "ok", "ok")], changes: [], rules: [] },
    settings: { groups: [{ name: "Login", settings: [] }, { name: "WireGuard", settings: [{ key: "QWEN_PROXY_WIREGUARD", label: "WireGuard address", help: "", kind: "str", input: "text", value: "", default: "", source: "default" },
      { key: "QWEN_PROXY_PORT_MANAGER", label: "Ports and firewall manager", help: "", kind: "bool", input: "toggle", value: null, default: "false", source: "default", locked: true, locked_why: "expert" }] }] } };
  const calls = await loadDashboard(t, responses, "#ports/wireguard", "127.0.0.1");
  await idle();
  const tab = document.getElementById("tab-ports");
  const panel = document.getElementById("panel-ports");
  const visit = async (hash) => {
    location.hash = hash;
    window.dispatchEvent(new Event("hashchange"));
    await idle();
  };
  const back = async (power) => {
    responses.switch = power;
    window.dispatchEvent(new Event("focus"));
    await idle();
  };
  const { openPalette } = await load("palette.js");
  const inPalette = () => {
    openPalette();
    const input = document.querySelector(".palette-input");
    input.value = "firewall";
    input.dispatchEvent(new Event("input"));
    const found = document.querySelectorAll(".palette-item").some((node) => /^ports/.test(node.textContent));
    document.querySelector("dialog").close();
    return found;
  };
  const arrow = (from, key) => document.getElementById(`tab-${from}`).dispatchEvent(new Event("keydown", { key }));

  // Off: whoever comes with the address is told, but there is no entry.
  assert.equal(tab.hidden, true);
  assert.equal(panel.hidden, false);
  assert.match(panel.textContent, /switched offSwitch it on in the Neura app\./);
  assert.ok(!calls.some(([, url]) => url.endsWith("/ui/api/ports")));
  assert.equal(inPalette(), false);
  const stops = () => document.querySelectorAll("button").filter((node) => /^tab-/.test(node.id) && node.tabIndex === 0).map((node) => node.id);
  assert.deepEqual(stops(), ["tab-settings"], "Tab still gets into the side bar");
  arrow("models", "ArrowDown");
  assert.equal(document.activeElement.id, "tab-settings", "the arrows pass over what is not there");
  arrow("settings", "ArrowUp");
  assert.equal(document.activeElement.id, "tab-models");
  await visit("#settings/phone");
  const note = document.getElementById("panel-settings").querySelector(".settings-ports");
  assert.equal(note.hidden, false);
  assert.doesNotMatch(document.getElementById("panel-settings").textContent, /PORT_MANAGER/, "a switch without a value has no row");
  assert.match(note.textContent, /^Cannot reach Neura from another device\? Switch it on in the Neura app\.$/);

  // On, in the app, and then the person comes back.
  await back({ here: true, on: true, app: true, message: null });
  assert.equal(tab.hidden, false);
  assert.equal(note.hidden, true);
  assert.equal(inPalette(), true);
  assert.ok(!calls.some(([, url]) => url.endsWith("/ui/api/ports")), "nothing is read before it is opened");
  arrow("models", "ArrowDown");
  await idle();
  assert.equal(document.activeElement.id, "tab-ports");
  assert.equal(location.hash, "#ports");
  assert.deepEqual(stops(), ["tab-ports"]);
  assert.match(panel.textContent, /Your other devices can reach Neura\./);
  await visit("#ports/wireguard");
  assert.equal(location.hash, "#ports/wireguard", "a reload comes back to the row");
  assert.equal(document.activeElement.dataset.key, "port:wireguard");

  // Off again while it is open.
  await back(off);
  assert.equal(tab.hidden, true);
  assert.match(panel.textContent, /switched off/);

  // The dashboard of another device: no entry, and the page is left.
  await back({ here: false, on: false, app: false, message: null });
  assert.equal(panel.hidden, true);
  assert.equal(document.getElementById("panel-status").hidden, false);
  assert.equal(note.hidden, true);
});
