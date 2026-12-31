// The desktop app opens /ui#settings/phone. No tunnel, clipboard or HTTP server is needed.
import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load, loadDashboard } from "./assets.mjs";

const key = "QWEN_PROXY_WIREGUARD";
const address = "10.18.3.9";
const url = `http://${address}:8173/ui`;
const listening = { address, url, state: "listening", message: null };

test("the desktop link opens WireGuard and offers only the listening dashboard URL", async (t) => {
  const row = { key, label: "WireGuard", input: "text", kind: "str", value: "", default: "", restart: true, pending: null };
  const server = { wireguard: null, base_url: "http://127.0.0.1:8173/v1" };
  const calls = await loadDashboard(t, {
    session: { token: "stub" }, status: { server, health: {} }, usage: { updated_at: new Date().toISOString() },
    settings: { locked_note: "Only for experts.", groups: [
      { name: "Login", settings: [{ ...row, key: "QWEN_API_KEY" }] },
      { name: "Server", settings: [row] },
    ] },
  }, "#settings/phone");
  const panel = document.getElementById("settings-panel-phone");
  const card = panel.querySelectorAll(".group").find((node) => node.dataset.name === "WireGuard");
  assert.ok(!document.getElementById("panel-settings").hidden && !panel.hidden && !card.hidden);
  assert.equal(card.querySelector("input").value, "");
  assert.match(card.querySelector(".setup-state").textContent, /Only this computer/);
  const help = card.querySelector(".setup-how").textContent;
  assert.match(help, /host.*WireGuard IPv4.*CIDR/i);
  assert.match(help, /PC.*Mac.*permitted subnet/i);
  assert.match(help, /127\.0\.0\.1.*local only/i);
  assert.match(help, /pairing URL/i);
  assert.match(help, /\/32.*other devices/i);
  assert.match(help, /tunnel.*firewall.*public/i);
  assert.doesNotMatch(card.textContent, /http:\/\/\d/);
  assert.equal(card.querySelector(".setup-copy"), null);

  async function refresh(wireguard) {
    server.wireguard = wireguard;
    for (const hidden of [true, false]) {
      document.hidden = hidden;
      document.dispatchEvent(new Event("visibilitychange"));
    }
    await new Promise((resolve) => setImmediate(resolve));
  }
  row.pending = `${address}/28`;
  await refresh(null);
  assert.match(card.querySelector(".setup").textContent, /Restart needed/);
  assert.equal(card.querySelector(".setup-copy"), null);
  row.value = row.pending;
  row.pending = null;
  await refresh(listening);
  assert.match(card.textContent, /listening.*remote access.*not tested/i);
  assert.equal(card.querySelector(".setup-copy code").textContent, url);
  const copied = [];
  navigator.clipboard = { writeText: async (text) => copied.push(text) };
  t.after(() => delete navigator.clipboard);
  card.querySelector(".setup-copy button").click();
  assert.deepEqual(copied, [url]);
  for (const state of ["away", "port", "waiting"]) {
    await refresh({ ...listening, state, message: `Reason: ${state}` });
    assert.ok(card.querySelector(".setup-state").textContent.includes(`Reason: ${state}`));
    assert.equal(card.querySelector(".setup-copy"), null);
    assert.ok(!card.textContent.includes(url));
  }
  assert.ok(calls.every(([method, path]) => method === "GET" && path.startsWith("/ui/api/")));
});

test("a pending change is separate from the running listener, including a reset and a /32", async () => {
  const { createTunnel } = await load("tunnel.js");
  const guide = createTunnel();
  const set = (pending, more) => guide.load(new Map([[key, { value: `${address}/28`, pending, ...more }]]));
  const learn = (wireguard) => guide.learn({ server: { wireguard } });
  learn(listening);
  set("10.18.3.10/28");
  assert.match(guide.node.textContent, /Restart needed/);
  assert.equal(guide.node.querySelector(".setup-copy code").textContent, url);
  set("");
  assert.match(guide.node.textContent, /Restart needed.*turn off/);
  set("", { overridden: true });
  assert.doesNotMatch(guide.node.textContent, /Restart needed/);
  set(null, { value: `${address}/32` });
  assert.match(guide.node.querySelector(".setup-state").textContent, /\/32.*other devices/i);
  assert.equal(guide.node.querySelector(".setup-copy"), null);
  set(null);
  learn({ ...listening, url: null });
  assert.equal(guide.node.querySelector(".setup-copy"), null);
  learn(undefined);
  assert.equal(guide.node.querySelector(".setup-state").hidden, true);
});
