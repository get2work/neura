// When the captcha opens by itself: for the link of an alert, once, and for nobody who only looks at the page.
import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load, loadDashboard } from "./assets.mjs";

const idle = () => new Promise((resolve) => setImmediate(resolve));
const WAITING = { pending: true, waited: 3, remaining: 170 };
const home = { id: "browser-b", label: "home", kind: "puzzle" };
const own = { id: "default", label: "default", kind: "slider" };
const says = { on: true, can_change: false, wireguard: true, here: false, computer: "Studio PC", accounts: [own, home] };

let sockets = [];
let coarse = true;
globalThis.WebSocket = class {
  constructor() { sockets.push(this); this.sent = []; }
  send(text) { this.sent.push(JSON.parse(text)); }
  close() { this.closed = true; }
};
globalThis.matchMedia = (query) => ({ matches: coarse && query === "(pointer: coarse)", addEventListener() {} });

test("the link of an alert opens the captcha of its account without a tap, once", async (t) => {
  const clock = t.mock.timers;
  clock.enable({ apis: ["setInterval", "setTimeout", "Date"], now: Date.now() });
  globalThis.history = { replaceState(_state, _title, hash) { location.hash = hash; } };
  t.after(() => { delete globalThis.history; });
  const health = { captcha: { pending: false }, accounts: { browser: [{ id: "browser-b", label: "home", captcha: WAITING }] } };
  const calls = await loadDashboard(t, { session: { token: "stub" }, status: { health }, usage: {}, "captcha-view": says }, "#verify/browser-b");
  const page = document.getElementById("verify");
  assert.equal(sockets.length, 1);
  assert.ok(calls.every(([method]) => method === "GET"));
  sockets[0].onopen();
  assert.deepEqual(sockets[0].sent, [{ account: "browser-b" }]);
  assert.match(page.querySelector(".captcha-head").textContent, /Captcha on Studio PCAccount home/);
  assert.ok(page.querySelector(".verify-wrap").hidden);
  page.querySelectorAll("button").find((node) => node.textContent === "Done").click();
  clock.tick(20000);
  await idle();
  document.hidden = true;
  document.dispatchEvent(new Event("visibilitychange"));
  document.hidden = false;
  document.dispatchEvent(new Event("visibilitychange"));
  await idle();
  assert.equal(sockets.length, 1, "not again after Done, a poll or a look at another app");
  assert.ok(!page.querySelector(".verify-wrap").hidden);
});

test("everybody else gets the button", async (t) => {
  const { createVerify } = await load("verify.js");
  const button = () => document.createElement("button");
  let kind = "navigate";
  t.mock.method(performance, "getEntriesByType", () => [{ type: kind }]);
  /** Opens the page at `hash`, with one answer of the server after another; returns how often it opened by itself. */
  async function visit({ hash = "#verify", answers = [says], about = {}, type = "navigate", touch = true, between = () => {} }) {
    sockets = [];
    coarse = touch;
    kind = type;
    globalThis.location = { hash, protocol: "http:", host: "10.77.0.5:8090" };
    globalThis.window = { matchMedia };
    const panel = document.createElement("main");
    document.body.append(panel);
    const page = createVerify(panel, { focusButton: button(), recheckButton: button(), note: button(), refresh() {} });
    page.enter();
    for (const answer of answers) {
      t.mock.method(globalThis, "fetch", async () => Response.json(answer));
      page.update(WAITING, { id: null, ...about });
      await idle();
      between(page);
    }
    const offered = panel.querySelectorAll("button").some((node) => node.textContent === "Solve it here" && !node.parentElement.hidden);
    panel.remove();
    delete globalThis.location;
    delete globalThis.window;
    return [sockets.length, offered];
  }

  assert.deepEqual(await visit({}), [1, true], "the default account's alert");
  const none = { ...says, accounts: [] };
  for (const [what, page] of Object.entries({
    "from a link inside the dashboard": { hash: "#status" },
    "at a PC of the network": { touch: false },
    "at the computer itself": { answers: [{ ...says, here: true }] },
    "after a reload": { type: "reload" },
    "with the back button": { type: "back_forward" },
    "a captcha that comes while the page is open": { answers: [none, says] },
    "another account than the address names": { hash: "#verify/browser-gone" },
    "after he went to another page": { answers: [none, says], between: (view) => view.leave() },
  })) assert.deepEqual(await visit(page), [0, true], what);
  assert.deepEqual(await visit({ answers: [{ ...says, accounts: [{ ...own, kind: "elsewhere" }] }] }), [0, false]);
  assert.deepEqual(await visit({ answers: [{ ...says, on: false }] }), [0, false]);

  // He left before the first answer came.
  sockets = [];
  Object.assign(globalThis, { location: { hash: "#verify", protocol: "http:", host: "10.77.0.5:8090" }, window: { matchMedia } });
  kind = "navigate";
  const page = createVerify(document.createElement("main"), { focusButton: button(), recheckButton: button(), note: button(), refresh() {} });
  page.enter();
  t.mock.method(globalThis, "fetch", async () => Response.json(says));
  page.update(WAITING, { id: null });
  page.leave();
  await idle();
  assert.equal(sockets.length, 0);
  delete globalThis.location;
  delete globalThis.window;
});
