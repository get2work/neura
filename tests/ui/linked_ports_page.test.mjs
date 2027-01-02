// Linking and "Ports and firewall" on the real page (app.js): the way from a link that gets no answer to the port of linking. No browser.
import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { loadDashboard } from "./assets.mjs";

const idle = async () => { for (let i = 0; i < 30; i++) await new Promise((resolve) => setImmediate(resolve)); };

test("a search that finds nobody leads to the port of linking while the manager is on, and only then", async (t) => {
  t.mock.timers.enable({ apis: ["setInterval", "setTimeout"] });
  globalThis.history = { replaceState(_state, _title, hash) { location.hash = hash; } };
  t.after(() => { delete globalThis.history; });
  const own = (more) => ({ id: "default", label: "default", default: true, enabled: true, group: null, limits: [], signin: null, device: null, actions: [], ...more });
  const row = { id: "linking", name: "Linking computers", state: "missing", level: "warn", title: "Not allowed", message: "", reach: "here", actions: [] };
  const said = "No other computer found. This computer cannot be reached on port 47873 either: there is no rule for it.";
  const responses = { session: { token: "stub" }, status: { server: {}, health: {} }, usage: { updated_at: new Date().toISOString() },
    switch: { here: true, on: false, app: true, message: "Switch it on in the Neura app." },
    ports: { platform: "windows", checked_at: null, firewall: null, notes: [], ports: [row], changes: [], rules: [] },
    link: { incoming: [], confirm: [], computers: [], blocked: [], network: "10.77.0.0/24", discoverable: true, problem: "Neura cannot listen on port 47873." },
    search: { devices: [], problem: said }, nodes: { inbound: [], local: [], servers: [], outbound: [], members: [], fallback: {} },
    accounts: { configured: false, error: null, rotation: { on: true, events: [] }, browser: [own({ signed_in: true })], code: [own({ logged_in: false })], groups: [], moves: [] } };
  await loadDashboard(t, responses, "#accounts", "127.0.0.1");
  await idle();
  const panel = document.getElementById("panel-accounts");
  const ways = () => panel.querySelectorAll("a").filter((node) => node.textContent === "Check ports and firewall");
  assert.ok(panel.textContent.includes(said), "the server's own words");
  assert.equal(ways().length, 0);

  responses.switch = { here: true, on: true, app: true, message: null };
  window.dispatchEvent(new Event("focus"));
  await idle();
  panel.querySelectorAll("button").find((node) => node.textContent === "Search again").click();
  await idle();
  assert.deepEqual(ways().map((node) => node.href).sort(), ["#ports", "#ports/linking"]);

  location.hash = "#ports/linking";
  window.dispatchEvent(new Event("hashchange"));
  await idle();
  assert.equal(document.getElementById("panel-ports").hidden, false);
  assert.equal(document.activeElement.dataset.key, "port:linking");
});
