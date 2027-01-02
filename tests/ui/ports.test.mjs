// "Ports and firewall" (ports.js) over a fake /ui/api: the answer on top, problems before good rows, offer and apply, Undo, the long lists.
// The side bar entry, the address and the palette: ports_page.test.mjs. Nothing here asks a real firewall or a real administrator.
import { test } from "node:test";
import assert from "node:assert/strict";
import { Event, elements } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { el } = await load("dom.js");
const { createPorts, problemsOf, verdict } = await load("ports.js");

const ON = { here: true, on: true, app: true, message: null };
const OFF = { here: true, on: false, app: true, message: "Switch on “Ports and firewall manager” in the Neura app on this computer." };
const LEVEL = { ok: "ok", local: "ok", partial: "info", open: "info", waiting: "info", closed: "info", not_checked: "info", missing: "warn", unknown: "warn", blocked: "bad", taken: "bad" };
const port = (id, state, more) => ({ id, name: `Name of ${id}`, purpose: `Purpose of ${id}`, address: "10.77.0.2", port: 8090, listening: true, holder: null, reach: ["taken", "waiting", "closed"].includes(state) ? "nobody" : state === "local" ? "here" : "wireguard",
  reach_text: "Your WireGuard network", state, level: LEVEL[state], title: `Title ${state}`, message: `Message ${state}.`, rule: null, next: null, actions: [], ...more });
const here = port("dashboard", "local");
const overview = (ports = [here, port("wireguard", "ok")], more) => ({ platform: "windows", checked_at: new Date().toISOString(), firewall: { state: "on", title: "Windows Firewall is on", message: "It lets in only what a rule allows." }, notes: [], ports, changes: [], rules: [], can_open_settings: true, ...more });
const missing = () => port("wireguard", "missing", { next: "Allow this port. Windows asks for an administrator.", actions: ["allow", "settings"] });
const offer = (more) => ({ offer: "9f0c", action: "allow", title: "Allow port 8090?", details: [["Rule", "Neura-WireGuard"], ["Program", "C:\\Python315\\pythonw.exe"]], warning: "Every device can then open it.", strong: false, undo: "You can undo it here at any time.", system: "Windows then asks for an administrator.", button: "Allow", ...more });
const rule = (index, more) => ({ id: `r-${index}`, name: `Rule ${index}`, program: `C:\\Apps\\app${index}.exe`, ports: "Any", protocol: "TCP", from: "Anyone", networks: ["Public"], on: true, system: false, level: "info", reason: "Any port of this program.", changed: null, actions: ["turn_off", "only_wireguard", "only_lan"], why_not: null, ...more });
const program = (name, more) => ({ program: name, path: `C:\\Apps\\${name}`, folder: "C:\\Apps", pids: [42], service: null, ports: [{ id: `p-${name}`, address: "0.0.0.0", port: 32400, open: "yes", changed: null, actions: ["block"], why_not: null }], system: false, level: "info", reason: "Other devices can reach it.", ...more });
const others = (programs = [], rules = []) => ({ checked_at: new Date().toISOString(), programs, rules, notes: ["Only TCP is listed."], can_open_settings: true });
const refusal = (status, code, message) => Response.json({ error: { code, message } }, { status });

const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((resolve) => setImmediate(resolve)); };
const named = (root, name) => root.querySelectorAll("button").find((node) => (node.getAttribute("aria-label") ?? node.textContent) === name);
const shown = (node) => (node.nodeType === 3 ? node.data : node.hidden ? "" : node.localName === "details" && !node.open ? node.childNodes.filter((child) => child.localName === "summary").map(shown).join("") : node.childNodes.map(shown).join(""));

/** `answer(path, sent)`: what a change gives; `server` is what the two lists give. */
async function page(t, { power = ON, data = overview(), doors = others(), answer = () => offer(), host = "127.0.0.1", show = true, place = null } = {}) {
  const server = { power, data, doors };
  const calls = [];
  const told = [];
  const reply = (value) => (value instanceof Response ? value.clone() : Response.json(value));
  t.mock.method(globalThis, "fetch", async (url, options) => {
    const path = url.replace("/ui/api", "");
    if (path === "/session") return Response.json({ token: "t" });
    calls.push([options.method, path, options.body ? JSON.parse(options.body) : null]);
    if (options.method === "GET") return reply(await { "/ports/switch": server.power, "/ports": server.data, "/ports/others": server.doors }[path]);
    return reply(await answer(path, JSON.parse(options.body), server));
  });
  document.hidden = false;
  document.activeElement = document.body;
  globalThis.window = el("div");
  globalThis.location = { hash: "#ports", hostname: host };
  const panel = el("section");
  document.body.append(panel);
  const tab = createPorts(panel, { switched: (state) => told.push(state) });
  t.after(() => document.body.replaceChildren());
  if (place !== null) tab.go(place);
  if (show) tab.show();
  await settle();
  return { panel, tab, server, calls, told, text: () => shown(panel), dialog: () => document.querySelector("dialog"),
    reads: (path) => calls.filter(([method, own]) => method === "GET" && own === path).length,
    sent: (path) => calls.filter(([method, own]) => method === "POST" && own === path).map(([, , body]) => body),
    async press(name, root = document.querySelector("dialog") ?? panel) {
      const button = named(root, name);
      assert.ok(button, `no button "${name}"`);
      button.focus();
      button.click();
      await settle();
    },
    async open(node = panel.querySelector(".ports-others")) {
      node.open = true;
      node.dispatchEvent(new Event("toggle"));
      await settle();
    },
    async back() {
      window.dispatchEvent(new Event("focus"));
      await settle();
    } };
}

// ---- the answer on top ----

test("one sentence says whether the other devices reach Neura", () => {
  const say = (ports, platform = "windows") => { const { level, title, text } = verdict({ platform, ports: [here, ...ports] }); return [level, title, text]; };
  assert.deepEqual(say([port("wireguard", "ok")]), ["ok", "Your other devices can reach Neura.", "There is nothing to do here."]);
  assert.deepEqual(say([port("wireguard", "open")]), ["ok", "Your other devices can reach Neura.", "There is nothing to do here."]);
  assert.equal(say([port("wireguard", "partial")])[1], "Some of your devices can reach Neura.");
  assert.deepEqual(say([port("wireguard", "missing")]), ["warn", "Your phone and your other devices cannot reach Neura.", null]);
  assert.deepEqual(say([port("wireguard", "blocked")]).slice(0, 2), ["bad", "Your phone and your other devices cannot reach Neura."]);
  assert.equal(say([port("wireguard", "missing")], "mac")[1], "Your phone and your other devices may not be able to reach Neura yet.", "macOS may let it in by itself");
  assert.equal(say([port("wireguard", "unknown")])[1], "It is not clear whether your phone and your other devices can reach Neura.");
  assert.deepEqual(say([port("wireguard", "ok"), port("linking", "missing")]), ["warn", "Your other computers cannot find this computer.", "Your phone and your other devices can reach Neura."]);
  assert.equal(say([port("wireguard", "ok"), port("linking", "taken")])[1], "Another program uses a port that Neura needs.");
  assert.equal(say([port("wireguard", "not_checked"), port("linking", "taken")])[2], null, "what was not checked is not called reachable");
  assert.deepEqual(say([port("wireguard", "waiting", { next: "Connect WireGuard." })]), ["info", "Your phone and your other devices cannot reach Neura now.", "Message waiting. Connect WireGuard."]);
  assert.deepEqual(say([]), ["info", "Neura works on this computer only.", "Your phone and your other devices have no way in yet."]);
  assert.equal(say([port("wireguard", "not_checked")], "other")[1], "Neura cannot check the firewall of this system.");
  assert.deepEqual(say([port("linking", "missing"), port("wireguard", "blocked"), port("pairing", "unknown")]), ["bad", "Your phone and your other devices cannot reach Neura.", "2 more things below need a look."], "the worst one on top");
  assert.equal(verdict({ platform: "windows", ports: [port("dashboard", "missing", { reach: "lan" })] }).title, "Other devices cannot reach Neura.");
});

test("words come from the title and the colour from the level, whatever the state is called", async (t) => {
  const engine = port("engine", "ok", { level: "warn", reach: "lan", title: "Other devices can reach it", address: "0.0.0.0", actions: ["settings"] });
  const say = (ports) => { const { level, title, text } = verdict({ platform: "windows", ports }); return [level, title, text]; };
  assert.deepEqual(say([here, port("wireguard", "ok"), engine]), ["warn", "Name of engine: Other devices can reach it.", "Your phone and your other devices can reach Neura."]);
  assert.equal(say([port("dashboard", "ok", { level: "warn", reach: "lan" })])[1], "Name of dashboard: Title ok.", "open is not called closed");
  const p = await page(t, { data: overview([here, port("wireguard", "ok"), engine]) });
  const card = p.panel.querySelector("article");
  assert.ok(card.classList.contains("is-warn"));
  assert.match(card.textContent, /Name of engineOther devices can reach itMessage ok\.Open firewall settings.*8090 on 0\.0\.0\.0/);
});

test("a port for this computer alone that is closed is no way in for others", () => {
  assert.equal(verdict({ platform: "windows", ports: [port("dashboard", "closed")] }).title, "Neura works on this computer only.");
});

test("problems come first with one filled button, good rows are one line without a number", async (t) => {
  const p = await page(t, { data: overview([here, port("linking", "missing", { actions: ["allow", "settings"] }), port("wireguard", "blocked", { actions: ["settings"] })]) });
  assert.deepEqual(p.panel.querySelectorAll("article").map((node) => node.getAttribute("aria-label")), ["Name of wireguard", "Name of linking"]);
  assert.deepEqual(p.panel.querySelectorAll(".btn-primary").map((node) => node.getAttribute("aria-label")), ["Open firewall settings: Name of wireguard"], "the one thing to press");
  assert.match(p.text(), /Neura's other portsName of dashboardTitle local/);
  assert.doesNotMatch(p.text(), /8090|10\.44/, "numbers are details");
  assert.match(p.panel.textContent, /Port8090 on 10\.77\.0\.2/);
  assert.deepEqual(problemsOf([missing(), port("x", "blocked"), here]).map((row) => row.id), ["x", "wireguard"]);
});

test("a row draws exactly the buttons the server names, and who holds its port", async (t) => {
  const p = await page(t, { data: overview([port("wireguard", "missing", { next: "Ask who runs this network." }), port("linking", "taken", { holder: { program: null, pid: 4711 } })]) });
  assert.equal(named(p.panel, "Allow: Name of wireguard"), undefined, "missing without an offer");
  assert.match(p.text(), /Ask who runs this network\./);
  assert.match(p.panel.textContent, /Used byThe system does not say which program \(process 4711\)/);
});

// ---- the switch of the app ----

test("switched off: what to do is said, and nothing of this computer is read", async (t) => {
  const p = await page(t, { power: OFF });
  assert.match(p.text(), /Ports and firewall is switched offSwitch on “Ports and firewall manager” in the Neura app on this computer\./);
  assert.deepEqual(p.told, [OFF]);
  assert.equal(p.tab.on(), false);
  assert.deepEqual(p.calls.map(([, path]) => path), ["/ports/switch"]);
  p.server.power = ON; // in the app, and then the person comes back
  await p.back();
  assert.match(p.text(), /Your other devices can reach Neura\./);
  assert.equal(p.tab.on(), true);
  p.server.power = OFF;
  await p.back();
  assert.doesNotMatch(p.text(), /can reach Neura\.|Windows Firewall/);
  assert.match(p.text(), /switched off/);
});

test("another device asks nothing at all, and an older server has no page", async (t) => {
  const phone = await page(t, { host: "10.77.0.2" });
  assert.deepEqual(phone.calls, []);
  assert.deepEqual(phone.told, [{ here: false, on: false, message: null }]);
  const older = await page(t, { power: refusal(404, null, "Not Found") });
  assert.equal(older.told[0].on, false);
  assert.deepEqual(older.calls.map(([, path]) => path), ["/ports/switch"]);
});

test("the switch went off while the page was open: a refusal shows it", async (t) => {
  const p = await page(t);
  p.server.power = OFF;
  p.server.data = refusal(403, "port_manager_off", OFF.message);
  await p.press("Check again");
  assert.match(p.text(), /switched off/);
});

test("what was read before it was switched off does not come back", async (t) => {
  const p = await page(t);
  p.server.power = OFF;
  await p.back();
  p.server.power = ON;
  p.server.data = refusal(409, "not_readable", "Could not be read.");
  await p.back();
  assert.match(p.text(), /Could not be read\./);
  assert.doesNotMatch(p.text(), /can reach Neura\./);
});

test("switched off and on again before the answer: it can be tried again, and nothing hangs", async (t) => {
  const p = await page(t);
  p.server.data = refusal(403, "port_manager_off", OFF.message);
  await p.press("Check again");
  p.server.data = overview();
  await p.press("Try again");
  assert.match(p.text(), /Your other devices can reach Neura\./);
});

test("it reads when it is opened and on Check again, not by itself or when the window comes back", async (t) => {
  const p = await page(t, { show: false });
  assert.equal(p.reads("/ports"), 0, "not before the page is opened");
  p.tab.show();
  await settle();
  assert.equal(p.reads("/ports"), 1);
  document.hidden = true;
  p.tab.hide();
  document.hidden = false;
  p.tab.show();
  await p.back();
  assert.equal(p.reads("/ports"), 1, "the window was only covered");
  await p.press("Check again");
  assert.equal(p.reads("/ports"), 2);
  p.tab.hide();
  p.tab.show();
  await settle();
  assert.equal(p.reads("/ports"), 3, "opened again");
  assert.equal(p.reads("/ports/others"), 0, "that part was never opened");
});

test("what could not be read is said, and what was there stays", async (t) => {
  const p = await page(t, { data: refusal(409, "not_readable", "The system did not let Neura read its ports.") });
  assert.match(p.text(), /Could not load this.*The system did not let Neura read its ports\.Try again/);
  p.server.data = overview();
  await p.press("Try again");
  assert.match(p.text(), /can reach Neura\./);
  p.server.data = refusal(409, "not_readable", "Not now.");
  await p.press("Check again");
  assert.match(p.text(), /Not checked: Not now\..*can reach Neura\./);
  assert.equal(named(p.panel, "Check again").disabled, false);
});

// ---- offer, question, result ----

test("Allow: first the offer, then the system's question, then the result and the new state", async (t) => {
  const gate = Promise.withResolvers();
  const p = await page(t, { data: overview([here, missing()]), answer: (path) => (path === "/ports/offer" ? offer() : gate.promise) });
  await p.press("Allow: Name of wireguard");
  assert.deepEqual(p.sent("/ports/offer"), [{ action: "allow", id: "wireguard" }]);
  assert.match(p.dialog().textContent, /Allow port 8090\?Every device can then open it\.RuleNeura-WireGuardProgramC:\\Python315\\pythonw\.exeWindows then asks for an administrator\. You can undo it here at any time\.CancelAllow/);
  assert.deepEqual(p.sent("/ports/apply"), [], "nothing changes before the second step");
  assert.equal(document.activeElement.textContent, "Allow");
  await p.press("Allow");
  assert.deepEqual(p.sent("/ports/apply"), [{ offer: "9f0c", confirm: true }]);
  assert.match(p.dialog().textContent, /Answer the question from Windows on this computer\./);
  assert.ok(named(p.dialog(), "Allow").disabled && named(p.dialog(), "Cancel").disabled);
  const esc = new Event("cancel");
  p.dialog().dispatchEvent(esc);
  assert.equal(esc.defaultPrevented, true, "Esc does not hide a question that is still open");
  gate.resolve({ result: "done", message: "The firewall now lets your WireGuard network in.", ports: overview() });
  await settle();
  assert.match(p.dialog().textContent, /The firewall now lets your WireGuard network in\.Done$/);
  assert.match(p.text(), /Your other devices can reach Neura\./, "drawn from the answer");
  assert.equal(p.reads("/ports"), 1);
  document.activeElement = document.body; // the browser does that when the dialog closes
  named(p.dialog(), "Done").click();
  assert.equal(p.dialog(), null);
  assert.equal(document.activeElement.dataset.key, "port:wireguard", "back at the row");
});

test("no, changed meanwhile, failed and refused: the words of the server, nothing looks done", async (t) => {
  for (const [answer, words] of [[{ result: "cancelled", message: "You did not agree. Nothing was changed.", ports: overview([missing()]) }, /You did not agree\. Nothing was changed\.Done$/],
    [{ result: "changed", message: "Look again and try once more.", ports: overview([missing()]) }, /Look again and try once more\.Done$/], [{ result: "failed", message: "It could not be confirmed.", ports: overview([missing()]) }, /It could not be confirmed\.Done$/],
    [refusal(409, "offer_gone", "This offer is over."), /This offer is over\.Done$/], [refusal(409, "busy", "Another change is waiting."), /Another change is waiting\.Done$/]]) {
    const p = await page(t, { data: overview([missing()]), answer: (path) => (path === "/ports/offer" ? offer() : answer) });
    await p.press("Allow: Name of wireguard");
    await p.press("Allow");
    assert.match(p.dialog().textContent, words);
    assert.equal(p.dialog().querySelector(".is-ok"), null);
    await p.press("Done");
    assert.match(p.text(), /cannot reach Neura/);
    p.panel.remove();
  }
});

test("Cancel changes nothing, and has the focus where the warning is a strong one", async (t) => {
  const p = await page(t, { data: overview([missing()]), answer: () => offer({ strong: true, button: "Turn off", warning: "You lock yourself out." }) });
  await p.press("Allow: Name of wireguard");
  assert.equal(document.activeElement.textContent, "Cancel");
  assert.ok(p.dialog().querySelector(".ports-strong"));
  assert.ok(named(p.dialog(), "Turn off").classList.contains("btn-danger"));
  await p.press("Cancel");
  assert.equal(p.dialog(), null);
  assert.deepEqual(p.sent("/ports/apply"), []);
});

test("nothing offered any more is said at the button, and the settings open without a dialog", async (t) => {
  const p = await page(t, { data: overview([missing()]), answer: (path) => (path === "/ports/offer" ? refusal(409, "not_offered", "There is nothing to change there now.") : refusal(409, "not_opened", "Look in Windows Security.")) });
  await p.press("Allow: Name of wireguard");
  assert.equal(p.dialog(), null);
  assert.match(p.text(), /There is nothing to change there now\./);
  await p.press("Open firewall settings: Name of wireguard");
  assert.deepEqual(p.sent("/ports/system-settings"), [{}]);
  assert.match(p.text(), /Look in Windows Security\./);
  assert.equal(named(p.panel, "Allow: Name of wireguard").textContent, "Allow");
});

test("on a Mac the question comes from macOS", async (t) => {
  const gate = Promise.withResolvers();
  const p = await page(t, { data: overview([missing()], { platform: "mac" }), answer: (path) => (path === "/ports/offer" ? offer() : gate.promise) });
  await p.press("Allow: Name of wireguard");
  await p.press("Allow");
  assert.match(p.dialog().textContent, /Answer the question from macOS on this computer\./);
  gate.resolve({ result: "done", message: "ok" });
  await settle();
});

// ---- what Neura changed ----

test("changes have Undo or the reason why not, own rules have Remove, and without any there is no heading", async (t) => {
  const changes = [{ id: "c-2", at: new Date().toISOString(), action: "turn_off", text: "Turned off the rule “Python”", note: null, actions: ["undo"] }, { id: "c-1", at: new Date().toISOString(), action: "block", text: "Blocked x", note: "Somebody else changed it since.", actions: [] }];
  const p = await page(t, { data: overview(undefined, { changes, rules: [{ id: "r-own", name: "Neura-WireGuard-8091", text: "Lets the network in to port 8091", used: false, note: "Neura does not use this port now.", actions: ["remove"] }] }) });
  assert.match(p.text(), /Changed by NeuraTurned off the rule “Python” \d\d:\d\dUndoBlocked x \d\d:\d\dSomebody else changed it since\.Rules made by NeuraLets the network in to port 8091Neura does not use this port now\./);
  await p.press("Undo: Turned off the rule “Python”");
  await p.press("Cancel");
  await p.press("Remove: Lets the network in to port 8091");
  assert.deepEqual(p.sent("/ports/offer"), [{ action: "undo", id: "c-2" }, { action: "remove", id: "r-own" }]);
  const none = await page(t);
  assert.doesNotMatch(none.text(), /Changed by Neura|Rules made by Neura/);
});

// ---- other open doors ----

test("the other doors are closed and unread until they are opened", async (t) => {
  const p = await page(t, { doors: others([program("plex.exe")], [rule(1)]) });
  assert.equal(p.panel.querySelector(".ports-others").open, false);
  assert.equal(p.reads("/ports/others"), 0);
  await p.open();
  assert.equal(p.reads("/ports/others"), 1);
  assert.match(p.text(), /Programs 1.*plex\.exeReachableOther devices can reach it\..*Rules of the firewall 1.*Rule 1Any port of this program\..*Only TCP is listed\./);
  await p.press("Check again");
  assert.equal(p.reads("/ports/others"), 2);
});

test("a long list: what is worth a look and a few others, the rest on request, the system's own folded", async (t) => {
  const rules = [rule(1, { level: "look", reason: "Any program on any port." }), ...Array.from({ length: 177 }, (_, index) => rule(index + 2)), ...Array.from({ length: 86 }, (_, index) => rule(index + 200, { system: true }))];
  const p = await page(t, { doors: others([], rules) });
  await p.open();
  const list = () => p.panel.querySelectorAll("[data-list=rules]")[0].children;
  assert.equal(list().length, 6);
  assert.match(list()[0].textContent, /^Rule 1worth a lookAny program on any port\./);
  assert.doesNotMatch(p.panel.textContent, /danger|unsafe|risk/i);
  assert.match(p.text(), /Windows services \(86\)/);
  assert.doesNotMatch(p.panel.textContent, /Rule 200/, "not even made before somebody opens it");
  await p.press("Show all 178: Rules of the firewall");
  assert.equal(list().length, 178);
  assert.equal(document.activeElement.dataset.key, "rule:r-7", "the first new one");
  await p.open(p.panel.querySelectorAll("details").find((node) => /^Windows services/.test(node.textContent)));
  assert.match(p.panel.textContent, /Rule 285/);
});

test("dozens that are worth a look do not make the list long, and their number is said", async (t) => {
  const rules = [...Array.from({ length: 34 }, (_, index) => rule(index + 1, { level: "look" })), ...Array.from({ length: 60 }, (_, index) => rule(index + 100))];
  const p = await page(t, { doors: others([], rules) });
  await p.open();
  assert.equal(p.panel.querySelector("[data-list=rules]").children.length, 12);
  assert.match(p.text(), /Rules of the firewall 94 · 34 worth a look/);
  await p.press("Show all 94: Rules of the firewall");
  assert.equal(p.panel.querySelector("[data-list=rules]").children.length, 94);
});

test("entries of one name show what tells them apart, others do not", async (t) => {
  const p = await page(t, { doors: others([program("python.exe"), program("python.exe", { folder: "D:\\Other", ports: [{ id: "p-9", address: "::", port: 9, open: "no", changed: null, actions: [], why_not: null }] }), program("plex.exe")],
    [rule(1, { name: "discord.exe" }), rule(2, { name: "discord.exe", protocol: "UDP", ports: "50000" }), rule(3)]) });
  await p.open();
  assert.match(p.text(), /python\.exe.*32400 · C:\\Apps.*python\.exe.*9 · D:\\Other/);
  assert.match(p.text(), /discord\.exe.*TCP · C:\\Apps\\app1\.exe.*discord\.exe.*UDP · 50000 · C:\\Apps\\app2\.exe/);
  assert.doesNotMatch(p.text(), /plex\.exe[^▸]*32400|app3\.exe/);
});

test("the search looks in names, paths, ports and the system's own, and says when there is nothing", async (t) => {
  const rules = [...Array.from({ length: 30 }, (_, index) => rule(index + 1)), rule(99, { name: "Print Spooler", system: true })];
  const p = await page(t, { doors: others([program("plex.exe")], rules) });
  await p.open();
  const field = p.panel.querySelector(".input-search");
  const look = async (words) => {
    field.value = words;
    field.dispatchEvent(new Event("input"));
    await settle();
  };
  await look("app28");
  assert.match(p.text(), /1 of 32 found.*Rule 28/);
  await look("SPOOLER");
  assert.match(p.text(), /Windows services \(1\)Print Spooler/);
  await look("32400");
  assert.match(p.text(), /1 of 32 found.*plex\.exe/);
  await look("zzz");
  assert.match(p.text(), /0 of 32 found.*Nothing found for “zzz”\./);
  await look("");
  assert.match(p.text(), /Show all 30/);
  assert.equal(p.reads("/ports/others"), 1);
});

test("a program shows its ports with the button of each, or why there is none", async (t) => {
  const two = program("plex.exe", { ports: [{ id: "p-1", address: "0.0.0.0", port: 32400, open: "no", changed: null, actions: ["block"], why_not: null }, { id: "p-2", address: "::", port: 5000, open: "some", changed: null, actions: [], why_not: "Several services share it." }] });
  const p = await page(t, { doors: others([two, program(null, { path: null, folder: null })]) });
  await p.open();
  const [first, second] = p.panel.querySelectorAll(".door");
  assert.match(first.textContent, /^plex\.exeSome devices/, "how far open the widest one is");
  assert.match(first.textContent, /FolderC:\\Apps.*Process42.*Port 32400 Turned away 0\.0\.0\.0Block from other computers.*Port 5000 Some devices ::Several services share it\./);
  assert.match(second.textContent, /^The system does not say which program/);
  await p.press("Block from other computers: plex.exe, port 32400");
  assert.deepEqual(p.sent("/ports/offer"), [{ action: "block", id: "p-1" }]);
});

test("a changed entry has Undo beside it, and not a second button for the same", async (t) => {
  const changed = { id: "c-1", at: new Date().toISOString(), text: "Turned off the rule “Rule 1”" };
  const changes = [{ ...changed, action: "turn_off", note: null, actions: ["undo"] }];
  const off = rule(1, { on: false, changed, actions: ["turn_on"] });
  const p = await page(t, { data: overview(undefined, { changes }), doors: others([], [off]) });
  await p.open();
  const entry = () => p.panel.querySelector(".door");
  assert.match(shown(entry()), /Rule 1off.*Changed by Neura, \d\d:\d\d: Turned off the rule “Rule 1”Undo$/, "to be seen without opening the entry");
  assert.equal(named(entry(), "Turn on: Rule 1"), undefined);
  await p.press("Undo: Rule 1", entry());
  assert.deepEqual(p.sent("/ports/offer"), [{ action: "undo", id: "c-1" }]);
  p.dialog().close();
  p.server.data = overview(undefined, { changes: [{ ...changes[0], actions: [], note: "Somebody else changed it." }] });
  await p.press("Check again");
  assert.equal(named(entry(), "Undo: Rule 1"), undefined);
  assert.ok(named(entry(), "Turn on: Rule 1"), "then the other way is there");
});

test("what Neura blocked and how it stands now are two things", async (t) => {
  const changed = { id: "c-1", at: new Date().toISOString(), text: "Blocked from other computers" };
  const entry = (open, more) => program("plex.exe", { ports: [{ id: "p-1", address: "::", port: 32400, open, changed, actions: ["unblock"], why_not: null }], ...more });
  for (const [open, words] of [["yes", "Reachable"], ["no", "Turned away"]]) {
    const p = await page(t, { doors: others([entry(open)]) });
    await p.open();
    assert.match(shown(p.panel.querySelector(".door")), new RegExp(`^plex\\.exe${words}.*Changed by Neura, [^:]+:\\d\\d: Blocked from other computers\\. Now: ${words.toLowerCase()}\\.$`));
    assert.ok(named(p.panel, "Allow again: plex.exe, port 32400"));
    p.panel.remove();
  }
  const open = await page(t, { doors: others([entry("yes", { ports: [{ ...entry("yes").ports[0], changed: null, actions: ["block"] }] })]) });
  await open.open();
  assert.doesNotMatch(open.text(), /Changed by Neura/);
});

test("the Undo offer is shown whole, and not the words of the change", async (t) => {
  const many = Array.from({ length: 40 }, (_, index) => `192.168.${index}.0/24`).join(", ");
  const changes = [{ id: "c-1", at: new Date().toISOString(), action: "only_lan", text: "Narrowed the rule “Python”", note: null, actions: ["undo"] }];
  const p = await page(t, { data: overview(undefined, { changes }), answer: () => offer({ action: "undo", title: "Change who this rule lets in?", button: "Undo", strong: true, undo: null,
    warning: "With Remote Desktop, whoever can log in works this computer from elsewhere.", details: [["Rule", "Python"], ["Now", "Only the local network"], ["From now on", many]] }) });
  await p.press("Undo: Narrowed the rule “Python”");
  const said = p.dialog().textContent;
  assert.match(said, /^Change who this rule lets in\?.*whoever can log in works this computer from elsewhere\.RulePythonNowOnly the local networkFrom now on192\.168\.0\.0/);
  assert.ok(said.includes(many), "every address");
  assert.doesNotMatch(said, /Narrowed|null/);
  assert.equal(document.activeElement.textContent, "Cancel");
});

test("the notes of both lists are there, also that changes cannot be read", async (t) => {
  const lost = "Neura cannot read what it changed before (firewall-changes.json is damaged).";
  const p = await page(t, { data: overview(undefined, { notes: [lost] }), doors: { ...others([], [rule(1)]), notes: [lost, "Only TCP is listed."] } });
  assert.ok(p.text().includes(lost));
  await p.open();
  assert.equal(p.text().split(lost).length, 3);
});

test("after a change both lists are read again", async (t) => {
  const p = await page(t, { doors: others([], [rule(1)]), answer: (path, sent, server) => {
    if (path === "/ports/offer") return offer({ button: "Turn off" });
    server.doors = others([], [rule(1, { on: false, reason: "Turned off by Neura." })]);
    return { result: "done", message: "The rule is off.", ports: overview() };
  } });
  await p.open();
  await p.press("Turn off: Rule 1");
  await p.press("Turn off");
  assert.match(p.text(), /Rule 1offTurned off by Neura\./);
});

test("nothing else open, not readable and Linux each say so", async (t) => {
  const none = await page(t);
  await none.open();
  assert.match(none.text(), /Nothing else is open to other devices\./);
  assert.equal(none.panel.querySelector(".ports-tools").hidden, true, "nothing to search");
  none.panel.remove();
  const bad = await page(t, { doors: refusal(409, "not_readable", "Could not be read.") });
  await bad.open();
  assert.match(bad.text(), /Could not be read\.Try again/);
  bad.panel.remove();
  const linux = await page(t, { data: overview([here, port("wireguard", "not_checked")], { platform: "other", can_open_settings: false }), doors: { ...others(), notes: ["Not checked on Linux."] } });
  await linux.open();
  assert.match(linux.text(), /Not checked on Linux\./);
  assert.doesNotMatch(linux.text(), /Open firewall settings|Nothing else is open/);
});

// ---- text only, addresses ----

test("names, paths and rules of other programs are text", async (t) => {
  const evil = "<img src=x onerror=alert(1)>";
  const p = await page(t, { data: overview([port("wireguard", "blocked", { message: evil, rule: { name: evil, neura: false }, actions: ["settings", "allow"] })], { changes: [{ id: "c", at: null, text: evil, note: evil, actions: ["undo"] }], rules: [{ id: "r", name: evil, text: evil, note: null, actions: [] }] }),
    doors: others([program(evil, { folder: evil, service: evil })], [rule(1, { name: evil, program: evil, from: evil, why_not: evil })]), answer: () => offer({ title: evil, details: [[evil, evil]], warning: evil }) });
  await p.open();
  await p.press("Allow: Name of wireguard");
  assert.ok(p.panel.textContent.split(evil).length > 10);
  assert.ok(p.dialog().textContent.split(evil).length > 4);
  for (const root of [p.panel, p.dialog()]) assert.equal(elements(root).filter((node) => node.localName === "img").length, 0);
});

test("#ports/<row> opens that row, also when the page is still being read", async (t) => {
  const p = await page(t, { place: "wireguard" });
  assert.equal(document.activeElement.dataset.key, "port:wireguard");
  assert.equal(document.activeElement.parentElement.open, true);
  p.tab.go("dashboard");
  assert.equal(document.activeElement.dataset.key, "port:dashboard");
  const before = document.activeElement;
  p.tab.go("nothing-of-that-name");
  assert.ok(document.activeElement === before);
});
