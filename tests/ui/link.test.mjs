// Linking another computer (link.js and its hooks in accounts.js) over a fake /ui/api that keeps state: finding it, the number on both
// sides, the last question, the banner of a computer that asks, the code, and what may ask again. The banner inside app.js: link_page.test.mjs.
import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { el } = await load("dom.js");
const { createAccounts } = await load("accounts.js");
const { createLink } = await load("link.js");

const LINK = "l-555555555555";
const NODE = "node-000000000001";
const CODE = "node-000000000002";
const Z13 = `d-${"1".repeat(32)}`;
const STAMP = "e".repeat(64);
const row = (id, label, more) => ({ id, label, default: id === "default", enabled: true, group: null, limits: [], signin: null, device: null, actions: [], ...more });
const local = () => ({ configured: false, error: null, rotation: { on: true, captcha: "wait", order: "list", return: false, events: ["chat_limit"] }, groups: [], moves: [],
  browser: [row("default", "default", { running: true, signed_in: true })], code: [row("default", "default", { logged_in: true, weekly_left_pct: 60 })] });
const device = (state, more) => ({ id: Z13, name: "Flow Z13", state, seen: null, number: null, note: null, ...more });
const pending = (state, more, actions = { waiting: ["cancel"], confirm: ["confirm", "cancel"] }[state] ?? ["ask_again", "remove"]) => row(LINK, "Flow Z13", { signed_in: null, device: device(state, more), actions });
const linked = () => ({ ...local(), browser: [...local().browser, row(NODE, "Flow Z13", { group: "main", running: true, signed_in: true, device: device("online"), actions: ["toggle", "rename", "remove", "signin"] })],
  code: [...local().code, row(CODE, "Flow Z13 (Qwen Code)", { group: "main", logged_in: true, weekly_left_pct: null, device: device("online"), actions: ["toggle", "rename", "remove"] })],
  groups: [{ name: "main", browser: ["default", NODE], code: ["default", CODE], projects: [], other_projects: true }] });
const offer = (kind, more) => ({ kind, id: "default", label: "default", stamp: STAMP, reason: null, ...more });
const request = (more) => ({ id: "r-1", name: "Mac mini", address: "10.77.0.5", number: "482915", paired: false, wants_back: false, expires_at: Date.now() / 1000 + 3600, accounts: [offer("browser"), offer("code")], blocked_reason: null, add_to: null, ...more });
const linkState = (more) => ({ name: "Mac mini", listening: true, discoverable: true, network: "10.77.0.0/24", network_choices: [], problem: null, incoming: [], confirm: [], computers: [], blocked: [], ...more });
const nodes = (inbound = []) => ({ inbound, local: [], servers: [], fallback: null, notice: null, damaged: false });
const found = (status = "new", more) => ({ devices: [{ key: "k1", name: "Flow Z13", address: "10.77.0.6", status, note: null, ...more }], problem: null });

const settle = async () => { for (let i = 0; i < 30; i++) await new Promise((resolve) => setImmediate(resolve)); };
const refusal = (status, code, message) => Response.json({ error: { code, message } }, { status });
const named = (root, name) => root.querySelectorAll("button").find((node) => (node.getAttribute("aria-label") ?? node.textContent) === name);
const flip = (box) => {
  box.checked = !box.checked;
  box.dispatchEvent(new Event("change"));
};

/** The Accounts tab with its banners. `answer(method, path, sent, server)` changes the state, or gives an answer of its own. */
async function page(t, { inbound, accounts = local(), link = linkState(), search = found(), answer = () => null, host = "127.0.0.1", ports = false, signIn, mode } = {}) {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const server = { accounts, link, search, mode };
  const writes = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    const path = decodeURIComponent(url.replace("/ui/api", ""));
    if (path === "/session") return Response.json({ token: "t" });
    if (options.method === "GET") return path === "/link" && server.link instanceof Response ? server.link.clone() : Response.json({ "/accounts": server.accounts, "/link": server.link, "/nodes": nodes(inbound), "/code": { mode: server.mode, login: { state: "idle" } } }[path] ?? {});
    const sent = JSON.parse(options.body);
    writes.push([options.method, path, sent]);
    const own = await answer(options.method, path, sent, server);
    if (own) return own instanceof Response ? own : Response.json(own);
    if (path === "/link/search") return Response.json(server.search);
    return Response.json(path.startsWith("/link/requests/") || path.startsWith("/link/settings") || path.startsWith("/link/blocked") ? server.link : server.accounts);
  });
  document.hidden = false;
  document.activeElement = document.body;
  globalThis.window = el("div");
  globalThis.location = { hash: "#accounts", hostname: host };
  const slot = el("div");
  const panel = el("section");
  document.body.append(slot, panel);
  const maker = createLink({ slot, ports: () => ports, signIn });
  const tab = createAccounts(panel, { link: maker });
  t.after(() => {
    tab.hide();
    document.hidden = true;
    document.dispatchEvent(new Event("visibilitychange"));
    document.body.replaceChildren();
  });
  tab.show();
  await settle();
  const p = { slot, panel, tab, server, writes, link: maker, dialog: () => document.body.querySelector("dialog"), text: () => panel.textContent,
    sent: (path) => writes.filter(([, own]) => own === path).map(([, , body]) => body),
    press: async (name, root = p.dialog() ?? panel) => {
      const button = named(root, name);
      assert.ok(button, `no button "${name}"`);
      assert.equal(button.disabled, false, `"${name}" is off`);
      button.focus();
      button.click();
      await settle();
    },
    /** Time passes and the page polls. */
    pass: async (ms) => {
      t.mock.timers.tick(ms);
      await settle();
    },
    beat: async (health) => {
      await maker.beat(health);
      await settle();
    },
    card: (name) => panel.querySelectorAll("article").find((node) => node.getAttribute("aria-label") === `Account ${name}`) };
  return p;
}

// ---- the computer that asks ----

test("link, the number, the question and the account: two presses here, nothing typed", async (t) => {
  const p = await page(t, { answer: (method, path, sent, server) => {
    if (path === "/link") {
      server.accounts.browser.push(pending("waiting", { number: "482915" }));
      return { ...server.accounts, added: LINK };
    }
    if (path === `/link/${LINK}/confirm`) server.accounts = linked();
  } });
  assert.match(p.text(), /Add a second account.*From another computer.*Flow Z1310\.77\.0\.6Link.*Let Flow Z13 use my accounts too, if it asks.*Enter a code · Type an address.*New Qwen login on this computer/);
  const primary = p.panel.querySelectorAll("button").filter((node) => node.classList.contains("btn-primary"));
  assert.deepEqual(primary.map((node) => node.textContent), ["Link"], "one obvious thing to press");
  await p.press("Link Flow Z13");
  assert.deepEqual(p.sent("/link"), [{ key: "k1", share_back: false }]);
  assert.match(p.dialog().textContent, /Waiting for Flow Z13: choose Allow there\.482 915.*Check that it shows this number/);
  assert.match(p.card("Flow Z13").textContent, /Flow Z13waiting.*choose Allow there\.482 915/, "the same on its card");
  assert.doesNotMatch(p.text(), /Add a second account|Groups|Moving at a limit/, "nothing else to look at meanwhile");

  p.server.accounts.browser = [local().browser[0], pending("confirm", { number: "482915" })];
  await p.pass(2000);
  assert.match(p.dialog().textContent, /Flow Z13 allowed it\. Does it show the same number\?482 915Yes, use itNo/);
  await p.press("Yes, use it");
  assert.deepEqual(p.sent(`/link/${LINK}/confirm`), [{ same: true }]);
  assert.match(p.dialog().textContent, /Added: Flow Z13 and Flow Z13 \(Qwen Code\)\.It takes over when default meets a limit\. There is nothing else to do/);
  await p.press("Done");
  assert.equal(p.dialog(), null);
  assert.equal(document.activeElement, p.card("Flow Z13"));
  assert.match(p.card("Flow Z13").textContent, /ready.*Flow Z13.*Added\.It takes over/);
});

test("with Qwen Code off, the end of linking says so and switches it on right there", async (t) => {
  const p = await page(t, { mode: "off", answer: (method, path, sent, server) => {
    if (path === "/link") {
      server.accounts.browser.push(pending("confirm", { number: "482915" }));
      return { ...server.accounts, added: LINK };
    }
    if (path === `/link/${LINK}/confirm`) server.accounts = linked();
    if (path === "/settings") {
      server.mode = sent.value;
      return { ok: true, applied: true };
    }
  } });
  await p.press("Link Flow Z13");
  await p.press("Yes, use it");
  const said = () => p.dialog().textContent;
  assert.match(said(), /Added: Flow Z13 and Flow Z13 \(Qwen Code\)\.It takes over when default meets a limit\.Qwen Code is off on this computer, so this account is not used yet\.This button sets “Qwen Code first”.*Switch it on/);
  assert.doesNotMatch(said(), /nothing else to do/);
  assert.doesNotMatch(p.card("Flow Z13").textContent, /nothing else to do/);
  assert.match(p.card("Flow Z13 (Qwen Code)").textContent, /Added\.Qwen Code is off on this computer/);
  assert.ok(named(p.dialog(), "Close"), "it is not done yet");
  await p.press("Switch Qwen Code on, to use Flow Z13 (Qwen Code)");
  assert.deepEqual(p.sent("/settings"), [{ key: "QWEN_CODE_MODE", value: "prefer" }]);
  assert.match(said(), /It takes over when default meets a limit\. There is nothing else to do\./);
  assert.doesNotMatch(said(), /is off/);
  assert.equal(document.activeElement.textContent, "Done");
});

test("No to the number uses nothing and says so", async (t) => {
  const p = await page(t, { accounts: { ...local(), browser: [...local().browser, pending("confirm", { number: "482915" })] }, answer: (method, path, sent, server) => { server.accounts = local(); } });
  await p.press("No");
  assert.deepEqual(p.sent(`/link/${LINK}/confirm`), [{ same: false }]);
  assert.match(p.text(), /Not linked\. Nothing was sent or shared\..*Add a second account/);
});

test("whoever cannot compare the number now cancels the link on its card", async (t) => {
  const p = await page(t, { accounts: { ...local(), browser: [...local().browser, pending("confirm", { number: "482915" })] }, answer: (method, path, sent, server) => { server.accounts = local(); } });
  await p.press("Cancel the link with Flow Z13");
  assert.deepEqual(p.writes.filter(([method]) => method === "DELETE").map(([, path]) => path), [`/link/${LINK}`]);
  assert.equal(p.card("Flow Z13"), undefined);
});

test("the question is asked on every tab, and answered there", async (t) => {
  const p = await page(t, { link: linkState({ confirm: [{ id: LINK, name: "Flow Z13", number: "482915" }] }), answer: (method, path, sent, server) => { server.link = linkState(); } });
  assert.match(p.slot.textContent, /Flow Z13 allowed it\. Does it show the same number\?482 915Yes, use itNo/);
  await p.press("Yes, use it", p.slot);
  assert.deepEqual(p.sent(`/link/${LINK}/confirm`), [{ same: true }]);
  assert.match(p.slot.textContent, /Done\. Flow Z13 is among your accounts now\. See the accounts/);
  await p.press("OK", p.slot);
  assert.equal(p.slot.textContent, "");
});

test("an answer that is refused keeps the question, with the reason", async (t) => {
  const p = await page(t, { link: linkState({ confirm: [{ id: LINK, name: "Flow Z13", number: "482915" }] }), answer: () => refusal(503, "offline", "Flow Z13 could not be reached.") });
  await p.press("Yes, use it", p.slot);
  assert.match(p.slot.textContent, /same number.*Yes, use it.*Flow Z13 could not be reached\./);
});

test("the tick sends along that the other computer may use the accounts here", async (t) => {
  const p = await page(t, { answer: (method, path, sent, server) => (path === "/link" ? { ...server.accounts, added: null } : null) });
  flip(p.panel.querySelectorAll("input").find((node) => node.dataset.key === "link-share"));
  await p.press("Link Flow Z13");
  assert.equal(p.sent("/link")[0].share_back, true);
});

test("a computer that allowed it already is added with one press", async (t) => {
  const p = await page(t, { search: found("allowed"), answer: (method, path, sent, server) => {
    if (path !== "/link") return null;
    server.accounts = linked();
    return { ...server.accounts, added: NODE };
  } });
  assert.match(p.text(), /10\.77\.0\.6 · already allowed/);
  await p.press("Link Flow Z13");
  assert.equal(p.dialog(), null);
  assert.match(p.card("Flow Z13").textContent, /Added\.It takes over when default meets a limit/);
  assert.equal(document.activeElement, p.card("Flow Z13"));
});

test("what cannot be linked has its reason and no button", async (t) => {
  for (const [status, more, words] of [["old", { note: "Update Neura on Flow Z13." }, /Update Neura on Flow Z13\./], ["linked", {}, /already among your accounts/]]) {
    const p = await page(t, { search: found(status, more) });
    assert.match(p.text(), words);
    assert.equal(named(p.panel, "Link Flow Z13"), undefined);
    assert.ok(named(p.panel, "Search again"));
    p.tab.hide();
    p.panel.remove();
    t.mock.timers.reset();
  }
});

test("nothing found says what to do there, and looks again when asked", async (t) => {
  const p = await page(t, { search: { devices: [], problem: null } });
  assert.match(p.text(), /No other computer found\. On the other computer: start Neura, update it, connect WireGuard, and let it through the firewall\. Or use a code\./);
  assert.doesNotMatch(p.text(), /Check ports and firewall/, "only when there is such a page");
  p.server.search = found();
  await p.press("Search again");
  assert.ok(named(p.panel, "Link Flow Z13"));
  assert.equal(p.sent("/link/search").length, 2);
  await p.pass(15_000);
  assert.equal(p.sent("/link/search").length, 2, "a poll does not search");
});

test("with a page about ports and the firewall, the dead ends lead there", async (t) => {
  const p = await page(t, { ports: true, search: { devices: [], problem: null }, answer: (method, path) => (path === "/link" ? refusal(502, "link_unreachable", "Nothing answered at 10.77.0.6.") : null) });
  const links = () => p.panel.querySelectorAll("a").filter((node) => node.href === "#ports").map((node) => node.textContent);
  assert.deepEqual(links(), ["Check ports and firewall"]);
  p.server.search = { devices: [], problem: "Let it through the firewall." };
  await p.press("Search again");
  assert.match(p.text(), /Let it through the firewall\. Check ports and firewall/);
  p.server.search = { devices: [], problem: "This computer does not send 10.77.0.0/24 through WireGuard. Check AllowedIPs in its WireGuard settings, or use a code." };
  await p.press("Search again");
  assert.match(p.text(), /through WireGuard\. Check AllowedIPs in its WireGuard settings, or use a code\./);
  assert.deepEqual(links(), [], "the firewall is not the reason");
  p.server.search = { devices: [], problem: null };
  await p.press("Search again");
  await p.press("Type an address");
  p.panel.querySelectorAll("input").find((node) => node.dataset.key === "link-address").value = "10.77.0.6";
  await p.press("Link with this address");
  assert.deepEqual(p.sent("/link"), [{ address: "10.77.0.6", share_back: false }]);
  assert.match(p.text(), /Nothing answered at 10\.77\.0\.6\. Check ports and firewall/);
  assert.equal(links().length, 2);
  assert.equal(document.activeElement.getAttribute("role"), "alert");
});

test("without a known network it says where to set it, or offers the one that is there", async (t) => {
  const p = await page(t, { link: linkState({ network: null }) });
  assert.match(p.text(), /Neura does not know your WireGuard network yet\. Set it in Settings → WireGuard address, or use a code\./);
  assert.deepEqual(p.sent("/link/search"), []);
  p.tab.hide();
  p.panel.remove();
  t.mock.timers.reset();
  const choice = await page(t, { link: linkState({ network: null, network_choices: [{ network: "10.8.0.0/24", interface: "wg0", address: "10.8.0.5" }] }), answer: (method, path, sent, server) => {
    if (sent.network) Object.assign(server.link, { network: sent.network, network_choices: [] });
  } });
  assert.match(choice.text(), /Is 10\.8\.0\.x on “wg0” your own WireGuard network\? Confirm it only if it is yours/);
  assert.deepEqual(choice.sent("/link/search"), [], "nothing is looked for before that");
  await choice.press("Search 10.8.0.x");
  assert.deepEqual(choice.writes.map(([method, path, sent]) => [method, path, sent]), [["PUT", "/link/settings", { network: "10.8.0.0/24", interface: "wg0", address: "10.8.0.5" }], ["POST", "/link/search", {}]]);
  assert.ok(named(choice.panel, "Link Flow Z13"));
});

test("another network than the confirmed one is said, and asked about again", async (t) => {
  const changed = "The WireGuard connection is not the one you confirmed. Connect that one, or confirm this one.";
  const p = await page(t, { ports: true, link: linkState({ network: null, problem: changed, network_choices: [{ network: "10.9.0.0/24", interface: "wg1", address: "10.9.0.2" }] }) });
  assert.ok(p.text().includes(`${changed} Is 10.9.0.x on “wg1” your own WireGuard network?`));
  assert.equal(p.text().split(changed).length, 3, "also where this computer is found or not");
  assert.doesNotMatch(p.text(), /Check ports and firewall/);
  assert.deepEqual(p.sent("/link/search"), []);
});

test("too many requests: on both computers a code is the way, one press away", async (t) => {
  const flooded = "Too many computers asked to be linked, so new requests are not shown for now. To link one now, use a code.";
  const there = await page(t, { ports: true, link: linkState({ problem: flooded }) });
  assert.ok(there.text().includes(flooded));
  assert.ok(named(there.panel, "Let another computer use my accounts"), "where the code is made");
  assert.doesNotMatch(there.text(), /Check ports and firewall/);
  there.tab.hide();
  there.panel.remove();
  t.mock.timers.reset();
  for (const code of ["link_rate", "link_not_routed"]) {
    const p = await page(t, { answer: (method, path) => (path === "/link" ? refusal(409, code, "Use a code.") : null) });
    await p.press("Link Flow Z13");
    const error = document.activeElement;
    assert.match(error.textContent, /^Use a code\. Enter a code$/);
    await p.press("Enter a code", error);
    assert.equal(document.activeElement.dataset.key, "link-code");
    assert.doesNotMatch(p.text(), /Use a code\./);
    p.tab.hide();
    p.panel.remove();
    t.mock.timers.reset();
  }
});

test("a code is checked before it is sent, and a refusal stays beside it", async (t) => {
  const p = await page(t, { answer: (method, path) => (path === "/link" ? refusal(403, "pair_code", "The code is over.") : null) });
  await p.press("Enter a code");
  const code = p.panel.querySelectorAll("textarea").find((node) => node.dataset.key === "link-code");
  assert.equal(document.activeElement, code);
  await p.press("Link with this code");
  assert.match(p.text(), /Paste the code first\./);
  code.value = "hello";
  await p.press("Link with this code");
  assert.match(p.text(), /Paste the whole code\. It starts with N1-\./);
  assert.deepEqual(p.sent("/link"), []);
  code.value = " N1-abc ";
  await p.press("Link with this code");
  assert.deepEqual(p.sent("/link"), [{ code: "N1-abc", share_back: false }]);
  assert.match(p.text(), /The code is over\./);
  assert.equal(code.value, " N1-abc ", "it can be tried again");
});

test("with a second account there, both ways are in one dialog, which a poll leaves alone", async (t) => {
  const p = await page(t, { accounts: linked() });
  await p.press("Add account");
  assert.match(p.dialog().textContent, /From another computer.*Flow Z13.*New Qwen login on this computer.*Add and open Chrome/);
  const button = named(p.dialog(), "Link Flow Z13");
  await p.pass(15_000);
  assert.ok(button.isConnected);
  p.dialog().close();
  await p.pass(15_000);
  assert.equal(p.sent("/link/search").length, 1);
});

test("a server without the routes, and a page opened from somewhere else, have only the new login", async (t) => {
  for (const options of [{ link: refusal(404, "x", "Not Found") }, { host: "10.77.0.9" }]) {
    const p = await page(t, options);
    assert.doesNotMatch(p.text(), /From another computer|New Qwen login on this computer|Let another computer/);
    assert.ok(named(p.panel, "Add and open Chrome").classList.contains("btn-primary"));
    assert.deepEqual(p.sent("/link/search"), []);
    p.tab.hide();
    p.panel.remove();
    t.mock.timers.reset();
  }
});

test("refused, unanswered and cancelled links: one sentence and what can be done", async (t) => {
  const p = await page(t, { accounts: { ...local(), browser: [...local().browser, pending("denied")] }, answer: (method, path, sent, server) => {
    if (path.endsWith("/again")) server.accounts.browser[1] = pending("waiting", { number: "111222" });
    if (method === "DELETE") server.accounts = local();
  } });
  assert.match(p.card("Flow Z13").textContent, /not allowed.*Flow Z13 did not allow it\. Ask the person there, then choose Ask again\.Ask againRemove/);
  await p.press("Ask Flow Z13 again");
  assert.deepEqual(p.writes.at(-1), ["POST", `/link/${LINK}/again`, {}]);
  assert.match(p.card("Flow Z13").textContent, /waiting.*111 222/);
  await p.press("Cancel the link with Flow Z13");
  assert.deepEqual(p.writes.filter(([method]) => method === "DELETE").map(([, path]) => path), [`/link/${LINK}`]);
  assert.equal(p.card("Flow Z13"), undefined);
  p.server.accounts = { ...local(), browser: [...local().browser, pending("expired")] };
  await p.pass(15_000);
  assert.match(p.card("Flow Z13").textContent, /no answer.*No answer from Flow Z13\./);
});

test("while a link waits the page looks every 2 s, and the server's own sentence counts", async (t) => {
  const p = await page(t, { accounts: { ...local(), browser: [...local().browser, pending("waiting", { number: "482915", note: "Waiting for Flow Z13: sign in to Qwen there, then choose Allow." })] } });
  assert.match(p.card("Flow Z13").textContent, /sign in to Qwen there, then choose Allow\.482 915/);
  p.server.accounts = linked();
  await p.pass(2000);
  assert.match(p.card("Flow Z13").textContent, /ready/);
});

// ---- the computer that is asked ----

test("the banner says who asks and the number, both kinds come ticked, and Allow sends exactly those", async (t) => {
  const p = await page(t, { link: linkState({ incoming: [request()] }), answer: (method, path, sent, server) => {
    if (path.endsWith("/open")) return server.link.incoming[0];
    if (path === "/link/requests/r-1") server.link = linkState();
  } });
  assert.match(p.slot.textContent, /Mac mini wants to use your Qwen accounts\.482 915Allow only if Mac mini shows the same number\. Numbers differ\? Choose Don't allow\.Qwen chatQwen Code/);
  assert.match(p.slot.textContent, /can send chats on these accounts.*never gets your password or login\. You and Qwen see what it sends/);
  assert.ok(!p.slot.contains(document.activeElement), "it does not take the focus");
  await settle(); // Qwen has answered
  const boxes = p.slot.querySelectorAll("input");
  assert.deepEqual(boxes.map((box) => box.checked), [true, true, false]);
  flip(boxes[1]);
  await p.beat({ link_requests: 1 });
  assert.ok(p.slot.querySelectorAll("input")[1] === boxes[1], "a poll leaves it alone");
  assert.equal(boxes[1].checked, false);
  assert.equal(p.sent("/link/requests/r-1/open").length, 1, "Qwen is asked once");
  await p.press("Allow", p.slot);
  assert.deepEqual(p.sent("/link/requests/r-1"), [{ answer: "allow", accounts: [{ kind: "browser", id: "default", stamp: STAMP }], manage: true, back: false, confirm: true }]);
  assert.match(p.slot.textContent, /Allowed\. Now go to Mac mini and choose “Yes, use it”\.482 915It must show this number there\. Take it back in Accounts, under “Computers that use my accounts”/);
  await p.beat({});
  assert.match(p.slot.textContent, /482 915/, "the other computer asks for it next, so it stays");
  await p.press("OK", p.slot);
  assert.equal(p.slot.textContent, "");
});

test("after Allow the number is there until the other computer has compared it, on any tab", async (t) => {
  const MAC = `d-${"2".repeat(32)}`;
  const computers = (number, use = [{ kind: "browser", id: "default" }]) => linkState({ computers: [{ id: MAC, name: "Mac mini", use, manage: [], number }] });
  for (const [after, words] of [[computers(null), /^Done\. Mac mini can use these accounts\. Take it back in Accounts/], [linkState(), /^Not linked\. Mac mini cannot use your accounts\./]]) {
    const p = await page(t, { link: linkState({ incoming: [request()] }), answer: (method, path, sent, server) => {
      if (path.endsWith("/open")) return server.link.incoming[0];
      server.link = computers("482915");
    } });
    await settle();
    await p.press("Allow", p.slot);
    await p.beat({});
    assert.match(p.slot.textContent, /Now go to Mac mini.*482 915/);
    p.server.link = after;
    await p.beat({});
    assert.match(p.slot.textContent, words);
    assert.doesNotMatch(p.slot.textContent, /482 915|Now go to/);
    p.tab.hide();
    document.body.replaceChildren();
    t.mock.timers.reset();
  }
});

test("rows that the server has forgotten can be searched again at once", async (t) => {
  const p = await page(t, { answer: (method, path) => (path === "/link" ? refusal(409, "local_stale", "The list of computers is old. Search again.") : null) });
  assert.equal(named(p.panel, "Search again").hidden, true);
  await p.press("Link Flow Z13");
  assert.match(p.text(), /The list of computers is old\. Search again\./);
  assert.equal(named(p.panel, "Search again").hidden, false);
  await p.press("Search again");
  assert.equal(named(p.panel, "Search again").hidden, true);
  assert.doesNotMatch(p.text(), /is old/);
});

test("between linked computers there is no number, and it is done at once", async (t) => {
  const p = await page(t, { link: linkState({ incoming: [request({ number: null, paired: true })] }), answer: (method, path, sent, server) => {
    if (path.endsWith("/open")) return server.link.incoming[0];
    if (path === "/link/requests/r-1") server.link = linkState();
  } });
  assert.doesNotMatch(p.slot.textContent, /number/);
  flip(p.slot.querySelectorAll("input").find((box) => box.dataset.key === "r-1:back"));
  await p.press("Allow", p.slot);
  assert.equal(p.sent("/link/requests/r-1")[0].back, true);
  assert.match(p.slot.textContent, /^Done\. Mac mini can use these accounts\./);
});

test("one that is signed out cannot be ticked, says what to do, and comes ticked once it is signed in", async (t) => {
  const asked = [];
  const out = request({ accounts: [offer("browser"), offer("code", { stamp: null, reason: "Not logged in here." })] });
  const p = await page(t, { link: linkState({ incoming: [out] }), signIn: (kind) => asked.push(kind), answer: (method, path, sent, server) => (path.endsWith("/open") ? server.link.incoming[0] : null) });
  const code = () => p.slot.querySelectorAll("input").find((box) => box.dataset.key === "r-1:code:default");
  assert.deepEqual([code().checked, code().disabled], [false, true]);
  assert.match(p.slot.textContent, /Qwen CodeNot logged in here\.Log in to Qwen Code/);
  await p.press("Log in to Qwen Code", p.slot);
  assert.deepEqual(asked, ["code"]);
  p.server.link = linkState({ incoming: [request()] });
  await p.beat({ link_requests: 1 });
  assert.deepEqual([code().checked, code().disabled], [true, false]);
  assert.equal(p.sent("/link/requests/r-1/open").length, 2, "its login is asked for now");
  await p.beat({ link_requests: 1 });
  assert.equal(p.sent("/link/requests/r-1/open").length, 2);
});

test("nobody signed in: Allow is off, with the sentence", async (t) => {
  const none = request({ accounts: [offer("browser", { stamp: null, reason: "Sign in here first." }), offer("code", { stamp: null, reason: "Not logged in here." })], blocked_reason: "Sign in to Qwen here first." });
  const p = await page(t, { link: linkState({ incoming: [none] }), answer: (method, path, sent, server) => (path.endsWith("/open") ? server.link.incoming[0] : null) });
  assert.equal(named(p.slot, "Allow").disabled, true);
  assert.match(p.slot.textContent, /Sign in to Qwen here first\./);
});

test("no account ticked: Allow is off", async (t) => {
  const p = await page(t, { link: linkState({ incoming: [request({ accounts: [offer("browser")] })] }), answer: (method, path, sent, server) => (path.endsWith("/open") ? server.link.incoming[0] : null) });
  flip(p.slot.querySelectorAll("input")[0]);
  assert.equal(named(p.slot, "Allow").disabled, true);
  assert.match(p.slot.textContent, /Tick at least one account\./);
});

test("Don't allow and Don't ask again send no account, and say for how long", async (t) => {
  for (const [name, answer, words] of [["Don't allow", "deny", /Not allowed\. Mac mini cannot ask again for 24 hours\./], ["Don't ask again", "block", /Not allowed\. Mac mini cannot ask again until you unblock it/]]) {
    const p = await page(t, { link: linkState({ incoming: [request()] }), answer: (method, path, sent, server) => {
      if (path.endsWith("/open")) return server.link.incoming[0];
      if (path === "/link/requests/r-1") server.link = linkState();
    } });
    await p.press(name, p.slot);
    assert.deepEqual(p.sent("/link/requests/r-1"), [{ answer, accounts: [], manage: true, back: false, confirm: true }]);
    assert.match(p.slot.textContent, words);
    p.tab.hide();
    document.body.replaceChildren();
    t.mock.timers.reset();
  }
});

test("a request that is over, and a login that changed, are said where the button was", async (t) => {
  let reply = refusal(409, "local_stale", "A login changed. Look again.");
  const p = await page(t, { link: linkState({ incoming: [request()] }), answer: (method, path, sent, server) => (path.endsWith("/open") ? server.link.incoming[0] : reply.clone()) });
  await p.press("Allow", p.slot);
  assert.match(p.slot.textContent, /wants to use.*A login changed\. Look again\./);
  reply = refusal(404, "link_gone", "That request is over. Ask again from the other computer.");
  p.server.link = linkState();
  await p.press("Allow", p.slot);
  assert.match(p.slot.textContent, /^That request is over\. Ask again from the other computer\.OK$/);
});

test("an account that is signed in later is one question with one press", async (t) => {
  const MAC = `d-${"2".repeat(32)}`;
  const p = await page(t, { link: linkState({ computers: [{ id: MAC, name: "Mac mini", use: [{ kind: "browser", id: "default" }], manage: [] }], incoming: [request({ number: null, paired: true, add_to: MAC })] }),
    answer: (method, path, sent, server) => (path.endsWith("/open") ? server.link.incoming[0] : null) });
  assert.match(p.slot.textContent, /Qwen Code is signed in now\. Let Mac mini use it too\?/);
  assert.equal(p.slot.querySelectorAll("input").length, 0);
  await p.press("Allow it too", p.slot);
  assert.deepEqual(p.sent("/link/requests/r-1")[0].accounts, [{ kind: "code", id: "default", stamp: STAMP }]);
});

test("the status asks for the link only while somebody waits, and the banner goes when he gives up", async (t) => {
  const p = await page(t, { link: linkState() });
  const reads = () => fetch.mock.calls.filter(({ arguments: [url, { method }] }) => url.endsWith("/link") && method === "GET").length;
  const before = reads();
  await p.beat({});
  assert.equal(reads(), before);
  p.server.link = linkState({ incoming: [request()] });
  await p.beat({ link_requests: 1 });
  assert.match(p.slot.textContent, /wants to use/);
  p.server.link = linkState();
  await p.beat({});
  assert.equal(p.slot.textContent, "");
});

test("a name from another computer is text", async (t) => {
  const p = await page(t, { link: linkState({ incoming: [request({ name: "<b>x</b>" })] }), answer: (method, path, sent, server) => (path.endsWith("/open") ? server.link.incoming[0] : null) });
  assert.match(p.slot.textContent, /<b>x<\/b> wants to use/);
  assert.equal(p.slot.querySelector("b"), null);
});

// ---- computers that use my accounts ----

test("a code gives the ticked accounts, and is shown once with how to use it", async (t) => {
  const p = await page(t, { answer: (method, path) => (path === "/link/accounts" ? { accounts: [offer("browser"), offer("code")], blocked_reason: null }
    : path === "/link/code" ? { code: "N1-secret", expires_at: Date.now() / 1000 + 600 } : null) });
  assert.match(p.text(), /Computers that use my accountsNone\. A computer that wants to use them asks here first/);
  await p.press("Let another computer use my accounts");
  flip(p.dialog().querySelectorAll("input")[1]);
  await p.press("Show a code");
  assert.deepEqual(p.sent("/link/code"), [{ accounts: [{ kind: "browser", id: "default", stamp: STAMP }], manage: true, confirm: true }]);
  assert.equal(p.dialog().querySelector("textarea").value, "N1-secret");
  assert.match(p.dialog().textContent, /On the other computer: Accounts → Add account → Enter a code.*It works once, until (\w+ \d+ )?\d\d:\d\d\..*give it to nobody else/);
  assert.equal(named(p.dialog(), "Show a code"), undefined);
  await p.press("Done");
  assert.equal(p.dialog(), null);
});

test("the number stays on the card of a computer that was allowed, until that one has compared it", async (t) => {
  const MAC = `d-${"2".repeat(32)}`;
  const use = [{ kind: "browser", id: "default" }];
  const right = (accounts) => ({ rev: null, accounts, void: [] });
  const computers = (number) => linkState({ computers: [{ id: MAC, name: "Mac mini", use, manage: [], number }] });
  const p = await page(t, { link: computers("482915"), inbound: [{ id: MAC, name: "Mac mini", use: right(use), manage: right([]), tools: { rev: null, servers: [], void: [] }, reverse: null, problem: null }] });
  assert.match(p.text(), /Mac miniallowed.*482 915Now go to Mac mini and choose “Yes, use it”\. It must show this number there\./);
  p.server.link = computers(null);
  await p.pass(15_000);
  assert.match(p.text(), /Mac miniallowed/);
  assert.doesNotMatch(p.text(), /482 915/);
});

test("who is blocked can be let in again, and being found is a switch", async (t) => {
  const p = await page(t, { link: linkState({ blocked: [{ id: "x-1", name: "Unknown", address: "10.77.0.9" }] }), answer: (method, path, sent, server) => {
    if (method === "DELETE") server.link.blocked = [];
    if ("discoverable" in sent) server.link.discoverable = sent.discoverable;
  } });
  assert.match(p.text(), /Cannot askUnknown10\.77\.0\.9Unblock/);
  await p.press("Unblock Unknown");
  assert.deepEqual(p.writes.at(-1).slice(0, 2), ["DELETE", "/link/blocked/x-1"]);
  assert.doesNotMatch(p.text(), /Cannot ask/);
  flip(p.panel.querySelectorAll("input").find((box) => box.dataset.key === "link-discoverable"));
  await settle();
  assert.deepEqual(p.writes.at(-1), ["PUT", "/link/settings", { discoverable: false }]);
  assert.equal(p.panel.querySelectorAll("input").find((box) => box.dataset.key === "link-discoverable").checked, false);
});

test("no word of the machinery is on the page", async (t) => {
  const p = await page(t, { accounts: linked(), link: linkState({ incoming: [request()], blocked: [{ id: "x-1", name: "Unknown", address: "10.77.0.9" }] }), answer: (method, path, sent, server) => (path.endsWith("/open") ? server.link.incoming[0] : null) });
  const shown = (node) => (node.nodeType === 3 ? node.data : node.hidden ? "" : node.childNodes.map(shown).join(" "));
  assert.doesNotMatch(`${shown(p.slot)} ${shown(p.panel)}`, /\bnodes?\b|main node|pairing|\bgrants?\b|\bpeer/i);
});
