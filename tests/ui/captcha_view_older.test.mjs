// #verify over a server without /ui/api/captcha-view: as it was, and asked only once.
import { test } from "node:test";
import assert from "node:assert/strict";
import { loadDashboard } from "./assets.mjs";

const idle = () => new Promise((resolve) => setImmediate(resolve));

test("an older server: no trace of the view", async (t) => {
  const clock = t.mock.timers;
  clock.enable({ apis: ["setInterval", "setTimeout", "Date"], now: Date.now() });
  const responses = { session: { token: "stub" }, status: { health: { captcha: { pending: true } } },
    "captcha-view": Response.json({ detail: "Not Found" }, { status: 404 }) };
  const calls = await loadDashboard(t, responses, "#verify");
  const page = document.getElementById("verify");
  const shown = (node) => { for (let at = node; at; at = at.parentElement) if (at.hidden) return false; return node.isConnected; };
  for (let n = 0; n < 3; n++) {
    clock.tick(5000);
    await idle();
  }
  assert.equal(calls.filter(([, url]) => url.includes("captcha-view")).length, 1);
  assert.deepEqual(page.querySelectorAll("button, a, input").filter(shown).map((node) => node.textContent),
    ["Show the browser", "Open Jump Desktop (new tab)", "Refresh status", "Get an alert on your phone next time", "Dashboard"]);
  assert.match(page.textContent, /Show Chrome on your Mac, then open Jump Desktop\./);
  assert.equal(page.querySelectorAll(".btn-primary").filter(shown).length, 1);
});
