// The real entry point (app.js) with other computers: the banner of one that asks, on any tab, and a captcha that waits there. No browser.
import { test } from "node:test";
import assert from "node:assert/strict";
import { loadDashboard } from "./assets.mjs";

const idle = async () => { for (let i = 0; i < 30; i++) await new Promise((resolve) => setImmediate(resolve)); };
const STAMP = "e".repeat(64);

test("on every tab: who asks is shown while the status says so, and a captcha on another computer names where to go", async (t) => {
  const clock = t.mock.timers;
  clock.enable({ apis: ["setInterval", "setTimeout", "Date"], now: Date.now() });
  globalThis.history = { replaceState(_state, _title, hash) { location.hash = hash; } };
  t.after(() => { delete globalThis.history; });
  const health = { captcha: { pending: false } };
  const code = { kind: "code", id: "default", label: "default", stamp: null, reason: "Not logged in here." };
  const asks = { id: "r-1", name: "Mac mini", address: "10.77.0.5", number: "482915", paired: false, wants_back: false, expires_at: 0, blocked_reason: null, add_to: null,
    accounts: [{ kind: "browser", id: "default", label: "default", stamp: STAMP, reason: null }, code] };
  const link = { incoming: [], confirm: [], computers: [], blocked: [], network: "10.77.0.0/24", discoverable: true };
  const own = (id, more) => ({ id, label: id, default: true, enabled: true, group: null, limits: [], signin: null, device: null, actions: [], ...more });
  const responses = { session: { token: "stub" }, status: { health }, link, usage: { updated_at: new Date().toISOString() }, open: asks,
    accounts: { configured: false, error: null, rotation: { on: true, events: [] }, browser: [own("default", { signed_in: true })], code: [own("default", { logged_in: false })], groups: [], moves: [] } };
  const calls = await loadDashboard(t, responses, "#logs");
  location.hostname = "127.0.0.1";
  const slot = document.getElementById("banner-link");
  const captcha = document.getElementById("banner-captcha");
  const poll = async (set = {}) => {
    Object.assign(health, set);
    clock.tick(10_000);
    await idle();
  };
  await poll();
  assert.equal(slot.textContent, "");
  assert.ok(!calls.some(([, url]) => url.endsWith("/link")), "nothing is asked while nobody waits");

  link.incoming = [asks];
  await poll({ link_requests: 1 });
  assert.match(slot.textContent, /Mac mini wants to use your Qwen accounts\.482 915/);
  slot.querySelectorAll("button").find((node) => node.textContent === "Log in to Qwen Code").click();
  await idle();
  assert.equal(location.hash, "#accounts");
  assert.ok(calls.some(([method, url]) => method === "POST" && url.endsWith("/code/login")), "the sign-in is under way where its steps are shown");
  link.incoming = [];
  await poll({ link_requests: undefined });
  assert.equal(slot.textContent, "");

  const there = (pending) => ({ id: "node-000000000001", label: "Flow Z13", enabled: true, device: { id: "d-1", name: "Flow Z13" }, captcha: { pending } });
  await poll({ accounts: { browser: [there(true)], code: [] } });
  assert.match(captcha.textContent, /^A captcha waits on Flow Z13\. Solve it there, or on your phone from Flow Z13's own address\.$/);
  assert.equal(captcha.querySelectorAll("button, a").length, 0, "nothing here opens it");
  await poll({ captcha: { pending: true, waited: 1, remaining: 100 } });
  assert.match(captcha.textContent, /Qwen wants a captcha solved in the browser window/, "the one here is still the one to solve here");
  await poll({ captcha: { pending: false }, accounts: { browser: [there(false)], code: [] } });
  assert.equal(captcha.textContent, "");
});
