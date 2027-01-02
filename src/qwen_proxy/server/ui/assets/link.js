// Accounts of another computer: finding and linking it, the banner for one that asks for the accounts here, and the dialog that
// gives them away with a code. Only on the dashboard of this computer; a server without the routes shows nothing of it.

import { del, get, post, put, seg } from "./api.js";
import { field, openDialog } from "./dialog.js";
import { copyText, el, fill, setText, toggle } from "./dom.js";
import { icon } from "./icons.js";
import { clockText } from "./limits.js";
import { onThisComputer } from "./offline.js";

const PATH = "/link";
const SEARCH_MS = 30000; // up to 254 addresses, 32 at once
const LINK_MS = 30000;
const QWEN_MS = 45000; // Qwen has 20 s to say whose a login is
const FOUND_MS = 30000; // the server keeps what it found for as long
const DEFAULT = "default";
const KIND = { browser: "Qwen chat", code: "Qwen Code" };
const SIGN_IN = { browser: "Sign in", code: "Log in to Qwen Code" };
const ASKING = "Asking Qwen whose logins these are.";
const TRUST = "Link only a computer you trust: its answers become part of your conversations, and Qwen may act on them with your tools.";

const keyOf = ({ kind, id }) => `${kind}:${id}`;
const ready = (row) => !row.reason && Boolean(row.stamp);
const canText = (who) => `${who} can send chats on these accounts, switch added ones off and on, and open their sign-in window here. It never gets your password or login. You and Qwen see what it sends.`;
/** "10.77.0.0/24" as people know it. */
const range = (network) => String(network).replace(/\.0\/24$/, ".x");
const spinner = () => el("span", { class: "spinner", "aria-hidden": "true" });

/** The number that must be the same on both computers, in two groups of three. */
export const numberNode = (number) => el("strong", { class: "link-number num", text: String(number).replace(/^(\d{3})(\d{3})$/, "$1 $2") });

/**
 * The last step of a new link, on the computer that asked: that the other one allowed it is only its word, and somebody else on the
 * network could say it. The number tells. `answer(same)`.
 */
export function sameQuestion({ name, number }, answer, { key, off = false }) {
  const button = (text, same, style) => el("button", { class: style, type: "button", text, "data-key": `${key}:${same ? "yes" : "no"}`, disabled: off, onclick: () => answer(same) });
  return [el("p", { class: "link-ask" }, el("strong", {}, el("bdi", { text: name }), " allowed it. Does it show the same number?")),
    numberNode(number),
    el("div", { class: "toolbar" }, button("Yes, use it", true, "btn btn-primary"), button("No", false, "btn"))];
}

function valid(data) {
  return [data?.incoming, data?.computers, data?.blocked].every(Array.isArray);
}

/**
 * The accounts that can be ticked. One that cannot has its reason, and the default ones the button that signs in. `off` holds the keys
 * the person took the tick from, so an account that is signed in meanwhile comes ticked.
 */
function pickList(rows, off, { key, changed, signIn, busy = false }) {
  const several = (kind) => rows.filter((row) => row.kind === kind).length > 1;
  return el("div", { class: "link-accounts", role: "group", "aria-label": "Accounts it may use" }, rows.map((row) => {
    const name = several(row.kind) ? `${KIND[row.kind]}: ${row.label}` : KIND[row.kind];
    const box = el("input", { type: "checkbox", checked: ready(row) && !off.has(keyOf(row)), disabled: busy || !ready(row), "data-key": `${key}:${keyOf(row)}`, onchange() {
      off[box.checked ? "delete" : "add"](keyOf(row));
      changed();
    } });
    return el("div", { class: "link-account" },
      el("label", { class: "check account-check" }, box, el("span", {}, name, row.reason && el("span", { class: "setting-hint", text: row.reason }))),
      row.reason && row.id === DEFAULT && el("button", { class: "btn btn-small", type: "button", text: SIGN_IN[row.kind], "data-key": `${key}:${keyOf(row)}:signin`, disabled: busy, onclick: () => signIn(row.kind) }));
  }));
}

const chosen = (rows, off) => rows.filter((row) => ready(row) && !off.has(keyOf(row))).map(({ kind, id, stamp }) => ({ kind, id, stamp }));

/** Draws again inside `root` and gives the focus back to the control that had it. */
function redraw(root, draw) {
  const key = root.contains(document.activeElement) ? document.activeElement.dataset.key : null;
  draw();
  if (key) [...root.querySelectorAll("[data-key]")].find((node) => node.dataset.key === key && !node.disabled)?.focus({ preventScroll: true });
}

/**
 * `slot`: where the banners go. `signIn(kind)`: shows the sign-in of a default account. `ports()`: whether there is a page about ports and
 * the firewall now. `more` is the part under "Computers that use my accounts"; `watch(fn)` tells of new data, `fn(true)` after a change made here.
 */
export function createLink({ slot = el("div"), signIn = () => {}, ports = () => false } = {}) {
  const more = el("div", { class: "link-more" });
  const watchers = new Set();
  const banners = new Map();
  let allowed = []; // { number, name, id, text }: told here, while the other computer still has to compare the number
  let data = null;
  let reads = 0;
  let shape = "";
  let saving = false;
  let problem = "";

  // ---- what the server has ----

  function take(next, wrote = false) {
    reads++; // a read from before this is not drawn over it
    data = valid(next) ? next : null;
    drawAllowed();
    drawBanners();
    drawMore();
    for (const fn of watchers) fn(wrote);
  }

  async function load() {
    if (!onThisComputer()) return;
    const read = ++reads;
    try {
      const next = await get(PATH);
      if (read === reads) take(next);
    } catch (error) {
      if (read === reads && [403, 404].includes(error.status)) take(null);
    }
  }

  const portsLink = (leave, row = "") => ports() && [" ", el("a", { class: "btn-link", href: `#ports${row}`, text: "Check ports and firewall", onclick: leave })];

  /** A sentence of the server about what stops linking, with the page for it only where a port or the firewall can be the reason. */
  const why = (text, leave, row) => [text, /firewall|\bport\b/i.test(text) && portsLink(leave, row)];

  // ---- the banner: another computer asks ----

  function drawBanners() {
    const asked = [...(data?.confirm ?? []).map((item) => [item, createQuestion]), ...(data?.incoming ?? []).map((item) => [item, createBanner])];
    for (const [id, banner] of banners) {
      if (banner.busy() || asked.some(([item]) => item.id === id)) continue;
      banner.node.remove();
      banners.delete(id);
    }
    for (const [item, create] of asked) {
      if (!banners.has(item.id)) {
        banners.set(item.id, create(item.id));
        slot.append(banners.get(item.id).node);
      }
      banners.get(item.id).update(item);
    }
  }

  const sameAnswer = (id, same) => post(`${PATH}/${seg(id)}/confirm`, { same }, { timeout: LINK_MS });

  /** This computer asked and the other one allowed it: the question of the card, on every tab. */
  function createQuestion(id) {
    const node = el("section", { class: "banner banner-plain link-banner", "aria-label": "Finish the link" });
    let item = null;
    let busy = false;
    let drawn = "";
    let error = "";

    async function answer(same) {
      if (busy) return;
      busy = true;
      error = "";
      draw();
      try {
        await sameAnswer(id, same);
        told(node, el("strong", {}, same ? ["Done. ", el("bdi", { text: item.name }), " is among your accounts now."] : "Not linked. Nothing was sent or shared."),
          same && [" ", el("a", { class: "btn-link", href: "#accounts", text: "See the accounts" })]);
        banners.delete(id);
        busy = false;
        for (const fn of watchers) fn(true);
      } catch (failure) {
        busy = false;
        error = failure.message;
        draw();
      }
      load();
    }

    function draw() {
      const next = JSON.stringify([item, busy, error]);
      if (next === drawn) return;
      drawn = next;
      redraw(node, () => fill(node, el("span", { class: "banner-icon" }, icon("accounts", { size: 18 })),
        el("div", { class: "banner-text" }, sameQuestion(item, answer, { key: id, off: busy }), error && el("p", { class: "inline-error", role: "alert", text: error }))));
    }

    return { node, busy: () => busy, update(next) {
      if (busy) return;
      item = next;
      draw();
    } };
  }

  const undo = () => [" Take it back in ", el("a", { class: "btn-link", href: "#accounts", text: "Accounts" }), ", under “Computers that use my accounts”."];
  const finished = (name) => [el("strong", {}, "Done. ", el("bdi", { text: name }), " can use these accounts."), undo()];

  /** The number goes once the other computer has compared it, and with it the words that send somebody there. */
  function drawAllowed() {
    allowed = allowed.filter((one) => {
      if (!one.text.isConnected || !data) return one.text.isConnected;
      const row = data.computers.find((other) => (one.id ? other.id === one.id : other.number === one.number));
      one.id ??= row?.id;
      if (!one.id || row?.number) return true;
      fill(one.text, row?.use?.length ? finished(one.name) : [el("strong", { text: "Not linked." }), " ", el("bdi", { text: one.name }), " cannot use your accounts."]);
      return false;
    });
  }

  /** What became of a request, in its place until it is read. Gives the node with the words. */
  function told(node, ...words) {
    const ok = el("button", { class: "btn btn-sm", type: "button", text: "OK", onclick: () => note.remove() });
    const text = el("div", { class: "banner-text" }, words);
    const note = el("div", { class: "banner banner-plain" }, el("span", { class: "banner-icon" }, icon("check", { size: 18 })), text, ok);
    const here = node.contains(document.activeElement) || document.activeElement === document.body;
    node.replaceWith(note);
    if (here) ok.focus({ preventScroll: true });
    return text;
  }

  function createBanner(id) {
    const node = el("section", { class: "banner banner-plain link-banner" });
    const off = new Set();
    const seen = new Set(); // for which reasons Qwen was asked: once each, however often the page looks
    const back = el("input", { type: "checkbox", "data-key": `${id}:back` });
    let item = null;
    let drawn = "";
    let busy = false;
    let asking = false;
    let error = "";

    /** The accounts that are asked for; of an addition only the new ones. */
    function rows() {
      const has = item.add_to ? data.computers.find((row) => row.id === item.add_to)?.use ?? [] : [];
      return item.accounts.filter((row) => !has.some((own) => keyOf(own) === keyOf(row)) && !(item.add_to && !ready(row)));
    }

    async function open() {
      const reasons = JSON.stringify(item.accounts.map((row) => [keyOf(row), row.reason]));
      if (asking || seen.has(reasons)) return;
      seen.add(reasons);
      asking = true;
      draw();
      try {
        const next = await post(`${PATH}/requests/${seg(id)}/open`, {}, { timeout: QWEN_MS });
        if (Array.isArray(next?.accounts)) item = next;
        seen.add(JSON.stringify(item.accounts.map((row) => [keyOf(row), row.reason])));
      } catch (failure) {
        if (failure.status === 404) load();
      }
      asking = false;
      draw();
    }

    async function answer(word) {
      if (busy) return;
      const accounts = word === "allow" ? chosen(rows(), off) : [];
      busy = true;
      error = "";
      draw();
      try {
        const next = await post(`${PATH}/requests/${seg(id)}`, { answer: word, accounts, manage: true, back: word === "allow" && back.checked, confirm: true }, { timeout: QWEN_MS });
        const who = el("bdi", { text: item.name });
        // The other computer asks for the number next, so it stays to be seen here.
        const text = told(node, ...(word === "allow"
          ? item.number ? [el("strong", {}, "Allowed. Now go to ", who, " and choose “Yes, use it”."), el("div", { class: "link-same" }, numberNode(item.number), el("p", { text: "It must show this number there." })), undo()]
            : finished(item.name)
          : word === "deny" ? [el("strong", { text: "Not allowed." }), " ", who, " cannot ask again for 24 hours."]
            : [el("strong", { text: "Not allowed." }), " ", who, " cannot ask again until you unblock it in Accounts, under “Computers that use my accounts”."]));
        if (word === "allow" && item.number) allowed.push({ number: item.number, name: item.name, id: null, text });
        banners.delete(id);
        busy = false;
        take(next, true);
      } catch (failure) {
        busy = false;
        if (failure.code === "link_gone") {
          told(node, failure.message);
          banners.delete(id);
          return void load();
        }
        error = failure.message;
        if (failure.code === "local_stale") seen.clear();
        draw();
        load();
      }
    }

    function draw() {
      const next = JSON.stringify([{ ...item, expires_at: 0 }, rows(), busy, asking, error]);
      if (next === drawn) return;
      drawn = next;
      redraw(node, () => {
        const list = rows();
        const title = el("strong", { id: `link-${id}` });
        const added = list.length === 1 ? KIND[list[0].kind] : "Another account";
        if (item.add_to) title.append(`${added} is signed in now. `, "Let ", el("bdi", { text: item.name }), " use it too?");
        else title.append(el("bdi", { text: item.name }), " wants to use your Qwen accounts.");
        const none = el("span", { class: "banner-sub" });
        const allow = el("button", { class: "btn btn-primary", type: "button", text: item.add_to ? "Allow it too" : "Allow", "data-key": `${id}:allow`, onclick: () => answer("allow") });
        const sync = () => {
          allow.disabled = busy || asking || !chosen(list, off).length;
          setText(none, asking ? "" : item.blocked_reason ?? (list.some(ready) && allow.disabled && !busy ? "Tick at least one account." : ""));
        };
        const button = (text, word, style) => el("button", { class: style, type: "button", text, "data-key": `${id}:${word}`, disabled: busy, onclick: () => answer(word) });
        back.disabled = busy;
        node.setAttribute("aria-labelledby", title.id);
        fill(node, el("span", { class: "banner-icon" }, icon("accounts", { size: 18 })),
          el("div", { class: "banner-text" }, el("p", {}, title),
            item.number && el("div", { class: "link-same" }, numberNode(item.number), el("p", {}, "Allow only if ", el("bdi", { text: item.name }), " shows the same number. Numbers differ? Choose Don't allow.")),
            !(item.add_to && list.length === 1) && pickList(list, off, { key: id, changed: sync, signIn, busy }),
            asking && el("p", { class: "banner-sub" }, spinner(), ` ${ASKING}`),
            el("p", { class: "banner-sub", text: canText(item.name) }),
            !item.add_to && el("label", { class: "check account-check" }, back, el("span", {}, `Also use ${item.name}'s accounts from here`, !item.wants_back && el("span", { class: "setting-hint", text: `${item.name} is asked first.` }))),
            error && el("p", { class: "inline-error", role: "alert", text: error }),
            el("div", { class: "banner-actions" }, allow, button("Don't allow", "deny", "btn"), button("Don't ask again", "block", "btn-link"), none)));
        sync();
      });
    }

    return {
      node, busy: () => busy,
      update(next) {
        if (busy) return;
        item = next;
        draw();
        open();
      },
    };
  }

  // ---- "From another computer" ----

  /**
   * The part of "Add account" that finds and links. `send(work)`: makes the change; `done(sent, name)`: it was accepted; `leave()`: before
   * the page goes somewhere else; `setBusy`: of the dialog around it.
   */
  function createFinder({ send, done, leave = () => {}, setBusy = () => {} }) {
    const node = el("section", { class: "link-find", tabindex: "-1", "aria-label": "From another computer", hidden: true });
    const state = el("div", { role: "status" });
    const list = el("ul", { class: "link-found" });
    const error = el("p", { class: "inline-error", role: "alert", tabindex: "-1" });
    const share = el("input", { type: "checkbox", "data-key": "link-share" });
    const shareText = el("span");
    const shareRow = el("label", { class: "check account-check" }, share, shareText);
    const search = el("button", { class: "btn btn-small", type: "button", text: "Search again", "data-key": "link-search", onclick: () => look(true) });
    const choices = el("div", { class: "toolbar" });
    const form = el("div", { class: "link-form" });
    let found = null; // { devices, problem }
    let at = 0;
    let old = false; // the server does not know these rows any more
    let searching = false;
    let active = false;
    let busy = null; // what is being linked
    let way = null;

    const ways = { __proto__: null,
      code: { open: "Enter a code", label: "Code from the other computer", hint: "On the other computer: Accounts → Let another computer use my accounts → Show a code.",
        wrong: (text) => (text.startsWith("N1-") ? "" : "Paste the whole code. It starts with N1-."), input: el("textarea", { class: "textarea mono", rows: 2, autocomplete: "off", autocapitalize: "none", spellcheck: "false", "data-key": "link-code" }) },
      address: { open: "Type an address", label: "WireGuard address of the other computer", hint: "For example 10.77.0.6.", wrong: () => "", input: el("input", { class: "input", autocomplete: "off", spellcheck: "false", "data-key": "link-address" }) } };
    for (const [name, one] of Object.entries(ways)) {
      one.field = field(one.label, one.input, one.hint);
      one.go = el("button", { class: "btn btn-primary", type: "button", text: "Link", "aria-label": `Link with this ${name}`, onclick: () => submit(name) });
      one.toggle = el("button", { class: "btn-link", type: "button", text: one.open, "aria-expanded": "false", "data-key": `link-${name}-open`, onclick: () => show(way === name ? null : name) });
      one.input.addEventListener("keydown", (event) => {
        if (event.key !== "Enter") return;
        event.preventDefault();
        submit(name);
      });
    }

    function show(name) {
      way = name;
      fail("");
      draw();
      ways[way]?.input.focus();
    }

    function submit(name) {
      const text = ways[name].input.value.trim();
      const wrong = text ? ways[name].wrong(text) : name === "code" ? "Paste the code first." : "Type the address first.";
      ways[name].field.set(wrong);
      if (wrong) return ways[name].input.focus();
      link({ [name]: text }, name, null);
    }

    function fail(text, code = null) {
      fill(error, text, code === "link_unreachable" && portsLink(leave),
        ["link_rate", "link_not_routed"].includes(code) && [" ", el("button", { class: "btn-link", type: "button", text: "Enter a code", onclick: () => show("code") })]);
    }

    async function link(body, key, name) {
      if (busy) return;
      busy = key;
      fail("");
      setBusy(true);
      draw();
      try {
        const sent = await send(() => post(PATH, { ...body, share_back: share.checked }, { timeout: LINK_MS }));
        busy = null;
        setBusy(false);
        ways.code.input.value = ways.address.input.value = "";
        way = null;
        found = null;
        done(sent, name);
      } catch (failure) {
        busy = null;
        setBusy(false);
        fail(failure.message, failure.code);
        old = failure.code === "local_stale";
        draw();
        error.focus();
      }
    }

    async function look(again = false) {
      if (searching || busy || !active) return;
      if (!data) await load();
      if (!active || !data) return draw();
      if (!data.network || !again && found && Date.now() - at < FOUND_MS) return draw();
      searching = true;
      old = false;
      fail("");
      draw();
      try {
        found = await post(`${PATH}/search`, {}, { timeout: SEARCH_MS });
        if (!Array.isArray(found?.devices)) found = { devices: [], problem: null };
      } catch (failure) {
        found = { devices: [], problem: failure.message };
      }
      at = Date.now();
      searching = false;
      if (active) draw();
    }

    async function useNetwork(choice) {
      if (await change(() => put(`${PATH}/settings`, choice))) look(true);
      else fail(problem);
    }

    const row = (device) => {
      const word = { allowed: "already allowed", linked: "already among your accounts" }[device.status];
      const go = ["new", "paired", "allowed"].includes(device.status) && el("button", { class: "btn btn-primary", type: "button", text: busy === device.key ? "Linking" : "Link", "aria-label": `Link ${device.name}`, disabled: Boolean(busy), "data-key": `link:${device.key}`,
        onclick: () => link({ key: device.key }, device.key, device.name) });
      return el("li", {}, icon("monitor"), el("div", {}, el("strong", {}, el("bdi", { text: device.name })), el("span", { class: "muted small", text: [device.address, word].filter(Boolean).join(" · ") }),
        device.note && el("span", { class: "small link-note", text: device.note })), go);
    };

    function words() {
      if (searching) return el("p", {}, spinner(), " Looking for your computers…");
      if (!data.network) {
        const some = data.network_choices ?? [];
        if (some.length) return el("p", {}, data.problem && `${data.problem} `, some.length === 1 ? `Is ${range(some[0].network)} on “${some[0].interface}” your own WireGuard network?` : "Which of these is your own WireGuard network?", " Confirm it only if it is yours: Neura then looks for your computers there, and they can find this one. Or use a code.");
        return el("p", {}, "Neura does not know your WireGuard network yet. ", ["Set it in ", el("a", { class: "btn-link", href: "#settings/phone", text: "Settings → WireGuard address", onclick: leave }), ", or use a code."]);
      }
      if (found?.problem) return el("p", {}, why(found.problem, leave));
      if (found && !found.devices.length) {
        return el("p", {}, "No other computer found. On the other computer: start Neura, update it, connect WireGuard, and let it through the firewall. Or use a code.", portsLink(leave));
      }
      return found ? el("p", { class: "visually-hidden", text: `Found: ${found.devices.map((device) => device.name).join(", ")}.` }) : null;
    }

    function draw() {
      if (node.hidden !== !data) fill(node, data && parts);
      node.hidden = !data;
      if (!data) return;
      redraw(node, () => {
        const devices = searching ? [] : found?.devices ?? [];
        const open = devices.filter((device) => ["new", "paired", "allowed"].includes(device.status));
        fill(state, words());
        fill(list, devices.map(row));
        list.hidden = !devices.length;
        fill(choices, data.network ? null : (data.network_choices ?? []).map((choice, index, every) => el("button", { class: "btn btn-primary", type: "button", text: `Search ${range(choice.network)}${every.length > 1 ? ` (${choice.interface})` : ""}`, "data-key": `link-net:${choice.network}:${choice.interface}`, disabled: saving, onclick: () => useNetwork(choice) })));
        choices.hidden = !choices.childElementCount;
        search.hidden = searching || !found || open.length > 0 && !old;
        setText(shareText, `Let ${open.length === 1 && !way ? open[0].name : "it"} use my accounts too, if it asks`);
        shareRow.hidden = !open.length && !way;
        share.disabled = Boolean(busy);
        for (const [name, one] of Object.entries(ways)) {
          one.toggle.setAttribute("aria-expanded", String(way === name));
          one.go.disabled = Boolean(busy);
          setText(one.go, busy === name ? "Linking" : "Link");
        }
        fill(form, way && [ways[way].field.node, ways[way].go]);
        form.hidden = !way;
      });
    }

    const parts = [el("h4", { text: "From another computer" }), state, choices, list, el("div", { class: "toolbar" }, search), shareRow,
      el("p", { class: "small link-ways" }, el("span", { class: "muted", text: "Not listed?" }), " ", ways.code.toggle, " · ", ways.address.toggle), form, error,
      el("p", { class: "inline-note", text: TRUST })];
    draw();
    return {
      node,
      start() {
        active = true;
        draw();
        look();
      },
      stop() { active = false; },
      edited: () => Object.values(ways).some((one) => one.input.value.trim() !== ""),
    };
  }

  // ---- "Computers that use my accounts" ----

  /** Sends one change; its answer is GET /link. True when it was accepted. */
  async function change(work) {
    if (saving) return false;
    saving = true;
    problem = "";
    drawMore();
    let done = false;
    try {
      const next = await work();
      saving = false;
      take(next, true);
      done = true;
    } catch (error) {
      saving = false;
      problem = `Not saved: ${error.message}`;
      drawMore();
      if (error.code === "local_stale") load(); // what there is to choose from now
    }
    return done;
  }

  function foundPart() {
    const title = "Let my other computers find this one";
    const stops = data.problem && el("p", { class: "inline-error" }, why(data.problem, undefined, "/linking"));
    if (data.network) {
      const box = toggle(title, Boolean(data.discoverable), () => change(() => put(`${PATH}/settings`, { discoverable: box.checked })), { "data-key": "link-discoverable", disabled: saving });
      return el("div", {}, el("label", { class: "check" }, box, el("span", { text: title })),
        el("p", { class: "inline-note", text: `Only on your WireGuard network (${range(data.network)}). It says its name and nothing else.` }),
        stops);
    }
    if (data.network_choices?.length) {
      return el("div", {}, stops, el("div", { class: "toolbar" }, data.network_choices.map((choice, index, all) => el("button", { class: "btn btn-small", type: "button", text: all.length > 1 ? `${title} on ${range(choice.network)} (${choice.interface})` : title, "data-key": `link-find:${choice.network}:${choice.interface}`, disabled: saving,
        onclick: () => change(() => put(`${PATH}/settings`, choice)) }))),
      el("p", { class: "inline-note", text: `Only if ${data.network_choices.length === 1 ? `${range(data.network_choices[0].network)} on “${data.network_choices[0].interface}”` : "it"} is your own WireGuard network. This computer says its name there and nothing else.` }));
    }
    return el("p", { class: "inline-note" }, "Your other computers cannot find this one yet. Set its address in ", el("a", { class: "btn-link", href: "#settings/phone", text: "Settings → WireGuard address" }), ", or give them a code.");
  }

  function drawMore() {
    const next = JSON.stringify([data && { ...data, incoming: 0, confirm: 0 }, saving, problem, ports()]);
    if (next === shape) return;
    shape = next;
    redraw(more, () => fill(more, data && [
      el("div", { class: "toolbar" }, el("button", { class: "btn", type: "button", text: "Let another computer use my accounts", "data-key": "link-give", "aria-haspopup": "dialog", onclick: () => openShare() })),
      foundPart(),
      data.blocked.length > 0 && el("div", {}, el("h4", { class: "subhead", text: "Cannot ask" }), el("ul", { class: "link-found" }, data.blocked.map((row) => el("li", {}, icon("monitor"),
        el("div", {}, el("strong", {}, el("bdi", { text: row.name })), el("span", { class: "muted small", text: row.address })),
        el("button", { class: "btn btn-small", type: "button", text: "Unblock", "aria-label": `Unblock ${row.name}`, "data-key": `unblock:${row.id}`, disabled: saving, onclick: () => change(() => del(`${PATH}/blocked/${seg(row.id)}`)) }))))),
      problem && el("p", { class: "inline-error", role: "alert", text: problem }),
    ]));
  }

  /** Gives accounts without being asked: with a code, or at once to `to`, a computer that is paired already. */
  function openShare(to = null) {
    const who = to?.name ?? "The other computer";
    openDialog(to ? `Let ${to.name} use my accounts` : "Let another computer use my accounts", (dlg) => {
      const body = el("div", { class: "link-share" });
      const error = el("p", { class: "inline-error", role: "alert", tabindex: "-1" });
      const off = new Set();
      const close = el("button", { class: "btn", type: "button", text: "Cancel", onclick: () => dlg.close() });
      const go = el("button", { class: "btn btn-primary", type: "button", text: to ? "Allow" : "Show a code", onclick: submit });
      let rows = null;
      let busy = false;

      const sync = () => { go.disabled = busy || !rows || !chosen(rows, off).length; };

      function draw(reason = null) {
        redraw(body, () => fill(body, !rows ? el("p", { role: "status" }, spinner(), ` ${ASKING}`)
          : [reason && el("p", { text: reason }), pickList(rows, off, { key: "share", changed: sync, busy, signIn(kind) {
            dlg.close();
            signIn(kind);
          } }), el("p", { class: "muted small", text: canText(who) })], error));
        sync();
      }

      function refused(failure) {
        setText(error, failure.message);
        error.focus();
      }

      async function read() {
        try {
          const next = await post(`${PATH}/accounts`, {}, { timeout: QWEN_MS });
          rows = Array.isArray(next?.accounts) ? next.accounts : [];
          draw(next?.blocked_reason);
        } catch (failure) {
          rows = [];
          draw();
          refused(failure);
        }
      }

      function showCode({ code, expires_at: until }) {
        const text = el("textarea", { class: "textarea mono", readonly: true, rows: 3, spellcheck: "false", "aria-label": "Code", value: code });
        const said = el("p", { class: "inline-note", role: "status" });
        const copy = el("button", { class: "btn btn-primary", type: "button", text: "Copy", onclick: () => copyText(code, said, text) });
        const ends = clockText(new Date(until * 1000).toISOString());
        fill(body, el("p", {}, "On the other computer: ", el("strong", { text: "Accounts → Add account → Enter a code" }), ". Paste it there and choose Link below it."), text, el("div", { class: "toolbar" }, copy, said),
          el("p", { class: "muted small", text: `It works once${ends ? `, until ${ends}` : ""}. Whoever has it can use these accounts, so give it to nobody else.` }));
        go.remove();
        setText(close, "Done");
        copy.focus();
      }

      async function submit() {
        if (go.disabled) return;
        const accounts = chosen(rows, off);
        busy = true;
        dlg.setBusy(true);
        setText(error, "");
        draw();
        dlg.dialog.focus();
        try {
          const next = await post(`${PATH}/${to ? "allow" : "code"}`, { ...(to && { device: to.id }), accounts, manage: true, confirm: true }, { timeout: QWEN_MS });
          dlg.setBusy(false);
          if (!to) return showCode(next);
          dlg.close();
          take(valid(next) ? next : data, true);
        } catch (failure) {
          busy = false;
          dlg.setBusy(false);
          draw();
          refused(failure);
        }
      }

      draw();
      read();
      return { body, actions: [close, go], focus: close };
    });
  }

  return {
    more, load, createFinder, openShare, sameAnswer,
    data: () => data,
    /** The status was read: while a click is waited for here, what it is about is read along. */
    beat(health) {
      if (health?.link_requests || health?.link_confirms || data?.incoming.length || data?.confirm?.length || allowed.some((one) => one.id && one.text.isConnected)) return load();
    },
    /** Returns a function that ends it. */
    watch(fn) {
      watchers.add(fn);
      return () => watchers.delete(fn);
    },
  };
}
