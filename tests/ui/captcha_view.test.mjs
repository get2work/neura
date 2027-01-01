// The live captcha on #verify, opened from a phone: who is offered it, what goes out for a finger, and what each state says.
// A fake socket and a canvas that draws nothing; whether a browser gives the events is not tested here.
import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { loadDashboard } from "./assets.mjs";

const idle = () => new Promise((resolve) => setImmediate(resolve));
const NOBODY = { pending: false };
const WAITING = { pending: true, waited: 3, remaining: 170 };
const phoneSays = { on: true, can_change: false, wireguard: true, here: false, computer: "Studio PC" };
const list = [{ id: "default", label: "default", kind: "slider" }, { id: "browser-b", label: "home", kind: "puzzle" }];

class FakeSocket {
  static all = [];
  constructor(url) {
    this.url = url;
    this.sent = [];
    this.closed = false;
    this.silent = false;
    FakeSocket.all.push(this);
  }

  send(text) {
    assert.ok(!this.closed, `sent after the end: ${text}`);
    const message = JSON.parse(text);
    this.sent.push(message);
    if (message.t === "ping" && !this.silent) this.say({ pong: true });
  }

  close() {
    this.closed = true;
  }

  say(message) {
    this.onmessage({ data: JSON.stringify(message) });
  }

  async picture(n, width = 420, height = 320) {
    this.say({ picture: n, width, height });
    this.onmessage({ data: { jpeg: n, width, height } });
    await idle();
  }

  take() {
    return this.sent.splice(0);
  }
}

test("a captcha on the phone", async (t) => {
  const clock = t.mock.timers;
  clock.enable({ apis: ["setInterval", "setTimeout", "Date"], now: Date.now() });
  const drawn = [];
  const freed = [];
  Object.assign(globalThis, {
    WebSocket: FakeSocket,
    history: { replaceState(_state, _title, hash) { location.hash = hash; } },
    createImageBitmap: async (data) => {
      if (data.damaged) throw new Error("no picture");
      return { ...data, close: () => freed.push(data.jpeg) };
    },
  });
  t.after(() => {
    for (const name of ["WebSocket", "history", "createImageBitmap"]) delete globalThis[name];
  });
  const health = { captcha: WAITING };
  const responses = { session: { token: "stub" }, status: { health }, usage: {}, "captcha-view": { ...phoneSays, on: false, accounts: [] } };
  await loadDashboard(t, responses, "#verify");
  Object.assign(location, { protocol: "http:", host: "10.77.0.5:8090", hostname: "10.77.0.5" });
  const page = document.getElementById("verify");
  const shown = (node) => { for (let at = node; at; at = at.parentElement) if (at.hidden) return false; return node.isConnected; };
  const shownAll = (selector) => page.querySelectorAll(selector).filter(shown);
  const names = () => shownAll("button, a").map((node) => node.textContent);
  const button = (text) => shownAll("button").find((node) => node.textContent === text);
  const press = async (text) => { button(text).click(); await idle(); };
  const poll = async (set = {}) => { Object.assign(health, set); clock.tick(5000); await idle(); };
  const says = () => page.querySelector(".captcha-says").textContent;
  let canvas; // in the page from the first time it is opened
  const point = (type, pointerId, clientX, clientY, timeStamp, more = {}) => canvas.dispatchEvent(new Event(type, { pointerId, clientX, clientY, timeStamp, button: 0, ...more }));
  const live = async (state = "live", more = {}) => {
    const socket = FakeSocket.all.at(-1);
    socket.onopen();
    socket.say({ state, account: "default", label: "default", computer: "Studio PC", ...more });
    await socket.picture(1);
    socket.take();
    return socket;
  };

  await t.test("switched off: one sentence says where to switch it on, and Jump Desktop is the way", () => {
    assert.match(page.textContent, /switch on “Captchas on your phone” on Neura’s Verification page at the computer/);
    assert.equal(shownAll("input").length, 0);
    assert.equal(button("Solve it here"), undefined);
    assert.ok(shownAll("a.btn-primary").some((node) => /Jump Desktop/.test(node.textContent)));
  });

  await t.test("switched on: solving it here comes first, Jump Desktop second, and a poll opens nothing by itself", async () => {
    responses["captcha-view"] = { ...phoneSays, accounts: list.slice(0, 1) };
    await poll();
    await poll();
    assert.deepEqual(FakeSocket.all, []);
    const order = names();
    assert.equal(order[0], "Solve it here");
    assert.ok(order.some((name) => /Jump Desktop/.test(name)));
    assert.deepEqual(shownAll("button, a").filter((node) => node.classList.contains("btn-primary")).map((node) => node.textContent), ["Solve it here"]);
    assert.match(page.textContent, /Qwen may not accept it\. Nobody has tried it with a real captcha yet\./);
    assert.equal(page.querySelector("input"), null, "no field and no switch on a phone");
  });

  await t.test("one tap opens it, and the first message names the account", async () => {
    assert.equal(page.querySelector("canvas"), null);
    await press("Solve it here");
    canvas = page.querySelector("canvas");
    canvas.getContext = () => ({ drawImage: (bitmap) => drawn.push(bitmap.jpeg) });
    canvas.getBoundingClientRect = () => ({ left: 10, top: 100, width: 400, height: 200 });
    const [socket] = FakeSocket.all;
    assert.equal(socket.url, "ws://10.77.0.5:8090/ui/api/captcha-view/socket");
    assert.match(says(), /Connecting/);
    assert.deepEqual(socket.sent, []);
    socket.onopen();
    assert.deepEqual(socket.take(), [{ account: "default" }]);
    assert.equal(shownAll("input, textarea, select, a").length, 0, "no field and no link while it is open");
    clock.tick(3000);
    await idle();
    assert.deepEqual(socket.take(), [{ t: "ping" }, { t: "ping" }, { t: "ping" }]);
    assert.equal(page.querySelector("h1[id]").textContent, "Captcha on Studio PC");
  });

  await t.test("the picture: only the newest, a damaged one is skipped, each is let go", async () => {
    const [socket] = FakeSocket.all;
    socket.say({ state: "live", account: "default", label: "default", computer: "Studio PC" });
    assert.equal(says(), "Slide it as you would at the computer. Nobody should move the mouse there meanwhile.");
    assert.ok(!shown(canvas));
    point("pointerdown", 1, 20, 110, 1);
    assert.deepEqual(socket.take(), [], "there is nothing to press before the first picture");
    await socket.picture(1);
    await socket.picture(2, 360, 400);
    socket.say({ picture: 3, width: 1, height: 1 });
    socket.onmessage({ data: { damaged: true } });
    await idle();
    assert.deepEqual([drawn, freed], [[1, 2], [1, 2]]);
    assert.deepEqual([canvas.width, canvas.height, shown(canvas)], [360, 400, true]);
    assert.equal(page.querySelector(".captcha-view").style["--ratio"], "0.9");
  });

  await t.test("each event goes out once, at once, with its own place and time; coalesced ones too", () => {
    const [socket] = FakeSocket.all;
    point("pointermove", 7, 50, 120, 5);
    assert.deepEqual(socket.take(), [], "a pointer that is not down is no press");
    point("pointerdown", 7, 30, 120, 1000.25);
    assert.deepEqual(socket.take(), [{ t: "down", u: 0.05, v: 0.1, at: 1000.25, picture: 2 }]);
    assert.equal(canvas.captured, 7);
    const between = [[40, 121, 1004.5], [40, 121, 1006], [43, 119, 1011.125]].map(([clientX, clientY, timeStamp]) => ({ clientX, clientY, timeStamp }));
    point("pointermove", 7, 43, 119, 1011.125, { getCoalescedEvents: () => between });
    assert.deepEqual(socket.take(), between.map(({ clientX, clientY, timeStamp }) => ({ t: "move", u: (clientX - 10) / 400, v: (clientY - 100) / 200, at: timeStamp, picture: 2 })),
      "three in, three out: two at one place are two");
    point("pointermove", 7, 530, 90, 1020);
    point("pointermove", 7, 531, 90, 1021, { getCoalescedEvents: () => [] });
    assert.deepEqual(socket.take().map(({ u, v, at }) => [u, v, at]), [[1.3, -0.05, 1020], [1.3025, -0.05, 1021]], "outside the picture is no edge");
    point("pointerup", 7, 530, 90, 1030.5);
    assert.deepEqual(socket.take(), [{ t: "up", u: 1.3, v: -0.05, at: 1030.5, picture: 2 }]);
    point("pointermove", 7, 60, 120, 1040);
    assert.deepEqual(socket.take(), []);
  });

  await t.test("a second finger and another mouse button are nothing", () => {
    const [socket] = FakeSocket.all;
    point("pointerdown", 1, 30, 120, 1, { button: 2 });
    point("pointerdown", 1, 30, 120, 2);
    for (const type of ["pointerdown", "pointermove", "pointerup", "pointercancel"]) point(type, 2, 200, 150, 3);
    point("pointermove", 1, 31, 120, 4);
    point("pointerup", 1, 31, 120, 5);
    assert.deepEqual(socket.take().map(({ t: kind, at }) => [kind, at]), [["down", 2], ["move", 4], ["up", 5]]);
  });

  await t.test("a cancelled finger and a hidden page let go, and what follows needs a new press", () => {
    const [socket] = FakeSocket.all;
    point("pointerdown", 1, 30, 120, 1);
    point("pointercancel", 1, 30, 120, 2);
    point("pointermove", 1, 40, 120, 3);
    assert.deepEqual(socket.take().map((message) => message.t), ["down", "cancel"]);
    point("pointerdown", 1, 30, 120, 4);
    document.hidden = true;
    document.dispatchEvent(new Event("visibilitychange"));
    point("pointermove", 1, 40, 120, 5);
    point("pointerup", 1, 40, 120, 6);
    assert.deepEqual(socket.take().map((message) => message.t), ["down", "cancel"]);
    document.hidden = false;
    document.dispatchEvent(new Event("visibilitychange"));
    assert.ok(!socket.closed && shown(canvas), "a look at another app does not end it");
    const menu = new Event("contextmenu");
    canvas.dispatchEvent(menu);
    assert.ok(menu.defaultPrevented);
  });

  await t.test("reload asks the computer, a changed captcha says so", async () => {
    const [socket] = FakeSocket.all;
    await press("Reload the page");
    assert.deepEqual(socket.take(), [{ t: "reload" }]);
    socket.say({ state: "loading", account: "default" });
    assert.match(says(), /loading again/);
    assert.ok(button("Reload the page").disabled);
    socket.say({ state: "changed", account: "default" });
    assert.match(says(), /changed.*start over/);
    assert.ok(!button("Reload the page").disabled);
    socket.say({ state: "from a later version" });
    assert.match(says(), /changed/);
  });

  await t.test("Done ends it and gives the page back", async () => {
    const [socket] = FakeSocket.all;
    await press("Done");
    assert.deepEqual(socket.take(), [{ t: "done" }]);
    assert.ok(socket.closed && !shown(canvas));
    assert.ok(document.activeElement === button("Solve it here"));
    clock.tick(5000);
    await idle();
    assert.deepEqual(socket.sent, []);
  });

  for (const [state, text, again] of [
    ["solved", /^Solved\./, false], ["blocked", /^Qwen blocked it/, false], ["elsewhere", /at the computer\.$/, false], ["gone", /no captcha/, false],
    ["busy", /Another device/, true], ["expired", /has ended.*after a pause.*10 minutes.*Connect again/, true], ["off", /switched off/, false], ["refused", /refused this device.*WireGuard network/, false], ["lost", /Chrome .*does not answer/, true]]) {
    await t.test(`"${state}" says it in a sentence, takes the picture away and is the end`, async () => {
      await poll();
      await press("Solve it here");
      const socket = await live();
      socket.say({ state, account: "default", label: "default", computer: "Studio PC" });
      assert.match(says(), text);
      assert.ok(socket.closed && !shown(canvas) && canvas.width === 0);
      point("pointerdown", 1, 30, 120, 1);
      clock.tick(3000);
      socket.onclose();
      assert.match(says(), text, "the close that follows changes nothing");
      assert.deepEqual(names(), again ? ["Connect again", "Done"] : ["Done"]);
      await press("Done");
      assert.deepEqual(socket.sent, []);
    });
  }

  await t.test("a broken connection says so and can be made again", async () => {
    await poll();
    await press("Solve it here");
    const first = await live();
    first.onclose();
    assert.match(says(), /connection broke off/);
    await press("Connect again");
    const second = FakeSocket.all.at(-1);
    assert.ok(second !== first);
    first.onmessage({ data: '{"state": "solved"}' });
    assert.match(says(), /Connecting/, "the old one has no say any more");
    await live();
    assert.match(says(), /^Slide it/);
    assert.ok(shown(canvas));
    await press("Done");
  });

  await t.test("a connection that never opened says what helps, not that it broke off", async () => {
    await poll();
    await press("Solve it here");
    const refused = FakeSocket.all.at(-1);
    refused.onclose();
    assert.match(says(), /could not be opened\. Switch WireGuard on.*the computer’s own WireGuard address/);
    assert.ok(refused.closed && !shown(canvas));
    assert.deepEqual(refused.sent, []);
    assert.deepEqual(names(), ["Connect again", "Done"]);
    await press("Connect again");
    const opened = FakeSocket.all.at(-1);
    opened.onopen();
    opened.onclose();
    assert.match(says(), /connection broke off/, "open for a moment, before any word of the computer");
    await press("Done");
  });

  await t.test("4 s without a word from the computer are a lost connection; any word, or a hidden page, is not", async () => {
    await poll();
    await press("Solve it here");
    const socket = await live();
    clock.tick(20000);
    assert.match(says(), /^Slide it/, "the answers to the pings keep it, and say nothing");
    assert.ok(shown(canvas));
    socket.silent = true;
    clock.tick(3000);
    await socket.picture(2);
    clock.tick(3999);
    assert.match(says(), /^Slide it/, "a picture counts as well");
    document.hidden = true;
    document.dispatchEvent(new Event("visibilitychange"));
    clock.tick(60000);
    document.hidden = false;
    document.dispatchEvent(new Event("visibilitychange"));
    clock.tick(3999);
    assert.ok(!socket.closed);
    clock.tick(1);
    assert.match(says(), /connection broke off/);
    assert.ok(socket.closed && !shown(canvas));
    assert.deepEqual(names(), ["Connect again", "Done"]);
    await press("Connect again");
    FakeSocket.all.at(-1).onopen();
    FakeSocket.all.at(-1).silent = true;
    clock.tick(4000);
    assert.match(says(), /connection broke off/, "also when it never said a word");
    await press("Done");
  });

  await t.test("the page of an added account shows that one, and leaving the page ends the view", async () => {
    responses["captcha-view"] = { ...phoneSays, accounts: list };
    await poll({ accounts: { browser: [{ id: "browser-b", label: "home", captcha: WAITING }] } });
    location.hash = "#verify/browser-b";
    window.dispatchEvent(new Event("hashchange"));
    await idle();
    await press("Solve it here");
    const socket = FakeSocket.all.at(-1);
    socket.onopen();
    assert.deepEqual(socket.take(), [{ account: "browser-b" }]);
    socket.say({ state: "live", account: "browser-b", label: "home", computer: "Studio PC" });
    assert.match(page.querySelector(".captcha-head").textContent, /Captcha on Studio PCAccount home/);
    await poll({ captcha: NOBODY });
    assert.ok(!socket.closed, "a poll leaves it open");
    location.hash = "#status";
    window.dispatchEvent(new Event("hashchange"));
    await idle();
    assert.deepEqual(socket.take().at(-1), { t: "done" });
    assert.ok(socket.closed);
    location.hash = "#verify/browser-b";
    window.dispatchEvent(new Event("hashchange"));
    await idle();
    assert.ok(button("Solve it here"));
    await press("Solve it here");
    const other = await live();
    location.hash = "#verify";
    window.dispatchEvent(new Event("hashchange"));
    await idle();
    assert.ok(other.closed, "another account's alert does not show this one's picture");
  });

  await t.test("one that only the computer can show is not offered, and a solved one is not offered again", async () => {
    responses["captcha-view"] = { ...phoneSays, accounts: [{ id: "default", label: "default", kind: "elsewhere" }] };
    health.accounts = undefined;
    for (let n = 0; n < 4; n++) await poll({ captcha: WAITING });
    assert.equal(button("Solve it here"), undefined);
    assert.match(page.textContent, /cannot be shown here\. It has to be solved at the computer/);
    responses["captcha-view"] = { ...phoneSays, accounts: list.slice(0, 1) };
    await poll();
    assert.ok(button("Solve it here"));
    const slow = Response.json({});
    slow.text = () => new Promise(() => {});
    responses["captcha-view"] = slow;
    await poll({ captcha: { ...NOBODY, last_outcome: "solved" } });
    assert.equal(button("Solve it here"), undefined, "the list from before that is out of date");
  });

  await t.test("a captcha that no request waits for is offered too", async () => {
    responses["captcha-view"] = { ...phoneSays, accounts: list.slice(0, 1) };
    await poll();
    assert.match(page.textContent, /Chrome shows a captcha, though no request waits for it/);
    assert.ok(button("Solve it here"));
    assert.equal(button("Show the browser"), undefined, "the proxy has nothing to show");
  });
});
