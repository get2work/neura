// The card on #verify at the computer itself: the one switch, and why it cannot be used.
import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { loadDashboard } from "./assets.mjs";

const idle = () => new Promise((resolve) => setImmediate(resolve));

test("the switch at the computer", async (t) => {
  const clock = t.mock.timers;
  clock.enable({ apis: ["setInterval", "setTimeout", "Date"], now: Date.now() });
  globalThis.matchMedia = (query) => ({ matches: query === "(pointer: coarse)", addEventListener() {} }); // a laptop with a touch screen
  t.after(() => { delete globalThis.WebSocket; });
  const sockets = [];
  globalThis.WebSocket = class { constructor() { sockets.push(this); this.sent = []; } send(text) { this.sent.push(JSON.parse(text)); } close() {} };
  const slide = [{ id: "default", label: "default", kind: "slider" }];
  const view = { on: false, can_change: true, wireguard: false, here: true, computer: "Studio PC", accounts: [] };
  const responses = { session: { token: "stub" }, status: { health: { captcha: { pending: false } } }, usage: {}, "captcha-view": view };
  await loadDashboard(t, responses, "#verify");
  const page = document.getElementById("verify");
  const card = page.querySelector(".verify-switch");
  const box = card.querySelector("input");
  const poll = async (set = {}) => { Object.assign(view, set); clock.tick(5000); await idle(); };
  const writes = () => fetch.mock.calls.map(({ arguments: [url, options] }) => [options.method, url, options.body && JSON.parse(options.body)]).filter(([method]) => method !== "GET");
  const flip = async (on) => { box.checked = on; box.dispatchEvent(new Event("change")); await idle(); };

  await t.test("it says what it does, who can open it and what is not known, and why it is off limits without WireGuard", () => {
    for (const text of ["See and solve Qwen's captcha from your phone over WireGuard. You solve it yourself; Neura only passes on the picture and your finger.",
      "Any device on your WireGuard network can open it while the switch is on.", "Qwen may not accept it. Nobody has tried it with a real captcha yet."]) {
      assert.ok(card.querySelectorAll("p").some((node) => node.textContent === text), text);
    }
    assert.ok(box.disabled && !box.checked);
    const why = card.querySelector(`#${box.getAttribute("aria-describedby")}`);
    assert.ok(!why.hidden);
    assert.match(why.textContent, /WireGuard is off/);
    assert.equal(card.querySelectorAll("input, button").length, 1, "one switch and nothing else");
    assert.doesNotMatch(page.textContent, /To solve captchas on this phone/);
  });

  await t.test("a setting from outside the page says so", async () => {
    await poll({ wireguard: true, can_change: false });
    assert.ok(box.disabled);
    assert.match(card.textContent, /QWEN_PROXY_CAPTCHA_VIEW is set outside this page/);
  });

  await t.test("a refusal puts it back, an answer is what shows", async () => {
    await poll({ can_change: true });
    assert.ok(!box.disabled);
    responses["captcha-view"] = Response.json({ error: { message: "Only at the computer.", code: "not_here" } }, { status: 403 });
    await flip(true);
    assert.equal(box.checked, false);
    assert.match(card.textContent, /Only at the computer\./);
    responses["captcha-view"] = Object.assign(view, { on: true });
    await flip(true);
    assert.ok(box.checked);
    assert.match(card.textContent, /Switched on\./);
    view.on = false;
    await flip(false);
    assert.match(card.textContent, /Switched off\./);
    assert.deepEqual(writes(), [true, true, false].map((on) => ["PUT", "/ui/api/captcha-view", { on }]));
  });

  await t.test("without WireGuard it can still be switched off, and only then not on again", async () => {
    await poll({ on: true, wireguard: false });
    assert.ok(box.checked && !box.disabled);
    assert.match(card.textContent, /no phone can open it now\. You can switch this off, but on again only with WireGuard/);
    assert.ok(!card.querySelector("a").hidden);
    view.on = false;
    await flip(false);
    assert.deepEqual(writes().at(-1), ["PUT", "/ui/api/captcha-view", { on: false }]);
    assert.ok(!box.checked && box.disabled);
    assert.match(card.textContent, /Set it up first/);
    await poll({ on: true, can_change: false });
    assert.ok(box.disabled, "a setting from outside stays what it is");
    assert.match(card.textContent, /set outside this page/);
    await poll({ can_change: true, wireguard: true });
    assert.ok(!box.disabled && card.querySelector(".inline-note").hidden);
  });

  await t.test("the computer can open the view too, as a second way", async () => {
    await poll({ on: true, accounts: slide });
    assert.equal(sockets.length, 0);
    const open = page.querySelectorAll("button").find((node) => node.textContent === "Solve it here");
    assert.ok(!open.classList.contains("btn-primary"));
    open.click();
    sockets[0].onopen();
    assert.deepEqual(sockets[0].sent, [{ account: "default" }]);
  });
});
