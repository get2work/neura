// The Accounts tab's part about paired devices: which computer is the main node, the Qwen accounts that other devices let it
// use, and what this computer lets its paired mains use. Only on the dashboard of this computer; a server without the
// routes shows nothing of it.

import { accountState, limitText, limitsOf, listOf, rowsOf, TERMS, unusedCode, wholeLimits } from "./account_state.js";
import { get, post, put } from "./api.js";
import { ask } from "./asking.js";
import { openDialog } from "./dialog.js";
import { badge, el, fill, poller, setText, toggle } from "./dom.js";
import { shareOf } from "./estimate.js";
import { icon } from "./icons.js";
import { clockText, liveText } from "./limits.js";
import { onThisComputer } from "./offline.js";
import { peerID } from "./pairing.js";
import { DEFAULT, learnAfar } from "./rotation.js";
import { failureText, isWaiting } from "./signin.js";
import { choice } from "./swap.js";

const PATH = "/nodes";
const POLL_MS = 15000;
const BUSY_MS = 5000; // while a turn, a captcha or a sign-in waits at a device
const SLOW_MS = 30000; // a device is asked for each write
const CONFIRM_MS = 45000; // Qwen has 20 s to say whose a login is, then the devices are asked
const SELF = "self";
const MODEL = "qwen4-max";
const BACKUP = "qwen3.8-max";
const RIGHTS = ["use", "manage", "tools"];
const ASKING = "Asking Qwen whose Qwen Code login this computer has. The permissions open after that.";
const SHOWN_MODELS = 4;
const TRUST = "Answers from other devices become part of your conversations, and Qwen on this computer reads them later and may act on them with your tools, so use only devices and people you trust.";

const KIND = { browser: "Web chat", code: "Qwen Code" };
const STATE = {
  __proto__: null, online: ["online", "ok"], offline: ["offline", "warn"], not_granted: ["nothing allowed yet", "outline"], unsupported: ["needs an update", "warn"],
  unpaired: ["refuses this computer", "warn"], gone: ["not paired any more", "warn"], error: ["not reachable", "warn"], not_asked: ["not asked", "outline"],
};

// A device whose dashboard is switched off refuses everything, so a refusal does not say that the pairing is gone.
const refused = (name) => [`${name} refuses this computer. Either the dashboard is switched off there, or the pairing was removed there.`,
  `Look on ${name} whether the Neura dashboard opens. If it does not, set QWEN_PROXY_UI to true there and restart Neura.`,
  `If it opens, look under Local models → Devices there. If this computer is not listed, create a pairing code on ${name} and enter it here.`];

const upper = (text) => `${text.charAt(0).toUpperCase()}${text.slice(1)}`;
const line = (...words) => el("p", { class: "panel-sub" }, words);
const same = (row) => (other) => other.kind === row.kind && (other.account ?? other.id) === (row.account ?? row.id);
const isoOf = (seconds) => (typeof seconds === "number" ? new Date(seconds * 1000).toISOString() : null);

// ---- the order in a group ----

/** An order list: the accounts of this computer in their order, and those of other devices at their `position`, or behind them. */
export function merged(ids, members) {
  const list = ids.map((id) => ({ id, member: null }));
  const at = members.filter((member) => member.position !== null).sort((a, b) => a.position - b.position);
  for (const member of at) list.splice(Math.min(member.position, list.length), 0, { id: member.id, member });
  return [...list, ...members.filter((member) => member.position === null).map((member) => ({ id: member.id, member }))];
}

/** All `members`, those in `list` with the positions they have in it. */
export function placed(list, members) {
  const last = list.findLastIndex((item) => !item.member);
  const own = list.map(({ member }, index) => member && { ...member, position: index > last ? null : index }).filter(Boolean);
  return [...members.filter((member) => !own.some((item) => item.id === member.id)), ...own];
}

const bodyOf = (members) => ({ members: members.map(({ device, kind, account, group, position }) => ({ device, kind, account, group, position })) });

// ---- what an account of a device is up to ----

/** An account in the status of a device, as one of GET /accounts: times as text, and the captcha as a limit. */
function asLocal(account) {
  return { ...account, default: false, signed_in: account.signed_in ?? undefined,
    limits: [...rowsOf(account.limits).map((limit) => ({ ...limit, until: isoOf(limit.until) })), ...(account.captcha ? [{ kind: "captcha", until: null }] : [])] };
}

/** Whether the device could not read the state of the account (`enabled` is null); its other fields say nothing then. */
const unreadable = (account) => account?.enabled === null;

/** [words, badge kind] for an account of a device. */
export function farState(account, device) {
  if (device.state !== "online") return [STATE[device.state]?.[0] ?? "unknown", "outline"];
  if (unreadable(account)) return ["state not known", "warn"];
  if (account.enabled === false) return ["switched off there", "outline"];
  if (account.captcha) return ["captcha waiting there", "warn"];
  if (isWaiting(account)) return ["sign-in open there", "warn"];
  return accountState(asLocal(account));
}

/** Why an account does not take this model now, or null. */
function away(account, model) {
  if (account.enabled === false) return "switched off";
  const [words] = accountState(account);
  if (unusedCode(account) || words === "needs sign-in" || isWaiting(account)) return "not signed in";
  const limit = wholeLimits(account)[0] ?? limitsOf(account).find((own) => own.kind === "model" && String(own.model).toLowerCase() === model.toLowerCase());
  if (!limit) return null;
  if (limit.kind === "captcha") return "waiting for a captcha";
  const until = clockText(limit.until);
  return `at its limit${until ? ` until ${until}` : ""}`;
}

const awayThere = (device, account, model) => {
  if (!device) return "not paired any more";
  if (device.state !== "online") return STATE[device.state]?.[0] ?? "not reachable";
  if (unreadable(account)) return "its state is not known right now";
  if (!account?.use) return "not allowed there";
  return away(asLocal(account), model);
};

/** The models that stand in for qwen4-max, in their order. A server without `models` only says whether it is the one of the switch. */
const backupModels = (fallback) => (Array.isArray(fallback?.models) ? fallback.models.filter((model) => typeof model === "string" && model) : fallback?.on ? [BACKUP] : []);
// A message beside a switch that can be changed says that backup models are off for limits; any other leaves the backup working.
const atLimits = (fallback) => (fallback?.can_change && fallback.message ? [] : backupModels(fallback));
const modelName = (model) => model.replace(/^qwen/i, "Qwen");
const joined = (models, word = "and") => models.map(modelName).join(", ").replace(/, ([^,]*)$/, ` ${word} $1`);

/**
 * What happens to a qwen4-max turn now, in words: [{ title, text, skipped }], one for each order list with an account of another device, or
 * for the first list when none has one. `mode`: QWEN_CODE_MODE; `accounts`: GET /accounts.
 */
export function orderText({ name, members, outbound, fallback }, accounts, mode = null) {
  const rules = accounts.rotation ?? {};
  const groups = rowsOf(accounts.groups);
  const taker = groups.find((group) => group.other_projects);
  const loose = { name: null, browser: [DEFAULT], code: [DEFAULT] };
  const lists = [...(taker ? [] : [loose]), ...groups];
  const far = lists.filter((group) => members.some((member) => member.group === group.name));
  const here = (kind, id) => rowsOf(accounts[kind]).find((account) => account.id === id);
  const models = atLimits(fallback);
  return (far.length ? far : lists.slice(0, 1)).map((group) => {
    const kinds = mode === "prefer" ? ["code", "browser"] : ["browser"];
    const list = kinds.flatMap((kind) => merged(listOf(group[kind]), members.filter((member) => member.kind === kind && member.group === group.name)).map(({ id, member }) => {
      const device = member && outbound.find((row) => row.id === member.device);
      const account = member ? rowsOf(device?.status?.accounts).find(same(member)) : here(kind, id);
      const where = member ? device?.name ?? "a removed device" : name ?? "This computer";
      const why = (model) => (member ? awayThere(device, account, model) : account ? away(account, model) : "removed");
      return { kind, far: Boolean(member), where, label: account?.label ?? id, whole: !member && Boolean(account) && wholeLimits(account).some((limit) => limit.kind !== "captcha"), why: why(MODEL), later: models.map(why),
        unused: !member && Boolean(account) && unusedCode(account) };
    })).filter((item) => !item.unused);
    const nameOf = (item) => {
      const twins = list.filter((other) => other.kind === item.kind && other.where === item.where && other.far === item.far);
      const more = [twins.length > 1 ? item.label : null, item.kind === "code" ? "Qwen Code" : null].filter(Boolean).join(", ");
      return `${item.where}${more ? ` (${more})` : ""}`;
    };
    const names = (rules.on ? list : list.slice(0, 1)).map(nameOf);
    const first = !names.length ? "Qwen4-max: no account." : rules.order === "least_used" && names.length > 1
      ? `Qwen4-max: ${names.slice(0, -1).join(", ")} or ${names.at(-1)}, the least used first.` : `Qwen4-max: ${names.join(", then ")}.`;
    const backup = models.length ? list.find((item) => !item.far && item.kind === "browser" && item.why !== "switched off") : null;
    const web = list.filter((item) => item.kind === "browser");
    // With an account of a device in the list, all its web accounts take the backup, those of this computer too.
    const onward = models.length && fallback.devices === true && rules.on && web.some((item) => item.far) ? web.filter((item) => item !== backup) : [];
    const backups = [backup, ...onward].filter(Boolean);
    // An account goes through all the models before the next account is asked.
    const each = models.length > 1 && backups.length > 1 ? `, ${models.length > 2 ? "all" : "both"} on one account before the next` : "";
    const then = backups.length ? ` Then ${models.map(modelName).join(", then ")}${each}: ${backups.map(nameOf).join(", then ")}.` : " After that you get the limit as an error.";
    const skips = (item) => {
      // When the backup stays here, the reasons are those for Qwen4-max alone.
      if (!onward.length || !backups.includes(item) || item.later.every((why) => why === item.why)) return item.why ? [`${nameOf(item)} is skipped now: ${item.why}.`] : [];
      const reasons = [[MODEL, item.why], ...models.map((model, at) => [model, item.later[at]])].filter(([, why]) => why);
      return [...new Set(reasons.map(([, why]) => why))].map((why) => `${nameOf(item)} is skipped for ${joined(reasons.filter(([, own]) => own === why).map(([model]) => model))} now: ${why}.`);
    };
    const full = !onward.length ? `, so ${joined(models)} ${models.length > 1 ? "do" : "does"} not answer there now either.`
      : onward.some((item) => item.later.includes(null)) ? `, so ${joined(models)} ${models.length > 1 ? "go" : "goes"} on to the other accounts.`
        : `, and no other account can take ${joined(models, "or")} now, so you get the limit as an error.`;
    const notes = [backup?.whole ? `${nameOf(backup)} is at a limit for all its models${full}` : null, !rules.on ? "Moving at a limit is off, so nothing else is tried." : !listOf(rules.events).includes("model_limit") ? "The switch for the limit of one model is off, so that limit does not move a turn." : null];
    return { title: group.name === null ? "Requests in no group" : `Group ${group.name}`, text: first + then,
      skipped: [...(rules.on ? list.flatMap(skips) : []), ...notes.filter(Boolean)] };
  });
}

// ---- consent ----

const useText = (main) => [
  `${main} can send chats and agent turns to Qwen on the accounts you tick. You and Qwen receive their full text: system prompt, history, tool definitions and results, attached files. They appear in that Qwen account's history and in your Qwen chats list, and use your limits.`,
  `What ${main} sends for a project runs only in a separate project that this computer makes for it, named like “app (${main})”. ${main} cannot enter, read or change your own projects and does not learn of them. What it sends without a project becomes a chat outside your projects. These projects and chats stay in your Qwen account until you delete them, also after a revoke.`,
  `${main} sees the account's name, whether it is signed in, running or waiting for a captcha, its limits and reset times, its models, the replies, and errors. It does not get your login, cookies, your own chats or files. Qwen's memory and personalization can show up in replies.`,
  "You solve any captcha here. Your phone only hears of it when phone alerts are set up in Settings on this computer. Revoking stops it at once, also mid-answer; what Qwen already has stays."];
const manageText = (main) => [
  `${main} can turn these accounts off and on and ask for a sign-in window, which then opens on this computer. It can cancel only a sign-in that it asked for itself. It cannot remove accounts, see passwords, or grant itself more.`];
const toolsText = (main, names) => [
  `Turns that ${main} sends here may run these MCP servers on this computer: ${names.join(", ") || "none ticked"}. Only tools you set to Always allow, with arguments Qwen chooses from what ${main} wrote. Their results, which can contain files and other data from this computer, go back to ${main} and into the chats of the Qwen accounts that continue the conversation.`];

const keyOf = (row) => `${row.kind}:${row.id}`;
const itemsOf = (right) => rowsOf(right?.accounts).map(keyOf).concat(listOf(right?.servers));
const voidOf = (right) => listOf(right?.void).map((item) => (typeof item === "string" ? item : keyOf(item)));

/**
 * `drawn()`: what other devices offer or where it is used is another now. `mode()`: QWEN_CODE_MODE, or null.
 * The nodes are `top`, `remote`, `permits`, and `backup` for the card with the switches.
 */
export function createNodes({ drawn, mode }) {
  const top = el("div");
  const remote = el("div");
  const permits = el("div");
  const backup = el("section", { "aria-label": "Backup model", tabindex: "-1", "data-card": "backups", hidden: true });
  const slots = [top, remote, permits, backup];
  const message = el("p", { class: "inline-note", role: "status" });
  let data = null;
  let accounts = {};
  let shape = "";
  let saving = false;
  let revision = 0; // of what the server has: a read from before a change is not drawn over it
  let asking = null; // { id }: the device whose permissions open once Qwen was asked whose the default Qwen Code login is
  let problem = null; // { key, text }: a refused change, shown where it was made
  const drafts = new Map(); // member id -> the group chosen for it and not saved

  const members = () => data?.members ?? [];
  const isMain = () => data?.main === SELF;
  const deviceOf = (id) => data.outbound.find((device) => device.id === id);
  const groupNames = () => rowsOf(accounts.groups).map((group) => group.name);
  const errorFor = (key) => (problem?.key === key ? el("p", { class: "inline-error", role: "alert", text: problem.text }) : null);
  const act = (text, key, onclick, { label = null, style = "", off = false } = {}) => el("button", { class: `btn btn-small ${style}`.trim(), type: "button", text,
    "aria-label": label, "data-key": key, disabled: saving || off, onclick });

  // ---- changes ----

  function take(next) {
    data = { ...next, members: rowsOf(next.members), inbound: rowsOf(next.inbound), outbound: rowsOf(next.outbound), local: rowsOf(next.local), servers: rowsOf(next.servers) };
    learnAfar(data.outbound.flatMap((device) => rowsOf(device.status?.accounts).map((account) => [
      members().find((member) => member.device === device.id && same(account)(member))?.id, `${account.label} on ${device.name}`])).filter(([id]) => id));
    for (const member of members()) if (!deviceOf(member.device)?.status) learnAfar([[member.id, `${member.account === DEFAULT ? DEFAULT : "an account"} on ${deviceOf(member.device)?.name ?? "a removed device"}`]]);
  }

  /** Sends one change; its answer is the newest state. True when it was accepted. */
  async function change(key, work, said, failed = "Not saved") {
    if (saving) return false;
    const pressed = focused();
    asking = null;
    saving = true;
    problem = null;
    revision++;
    setText(message, "Saving");
    render();
    let done = false;
    try {
      take(await work());
      done = true;
      setText(message, said);
    } catch (error) {
      problem = { key, text: `${failed}: ${error.message}` };
      setText(message, "");
    }
    saving = false;
    revision++;
    render();
    if (pressed && focused(true)) focusOn(pressed);
    drawn();
    if (!done) load(); // what is there now, below the refusal
    return done;
  }

  const saveMembers = (key, next, said) => change(key, () => put(`${PATH}/members`, bodyOf(next)), said);

  async function setMain(value) {
    if (value === data.main) return;
    const text = ["Conversations may be sent to the devices that allow it, whose users and Qwen accounts can read them. This computer can also manage their accounts where they allow that. "
      + "Nothing changes on the other devices: each one decides there what this computer may use.", TRUST, TERMS];
    if (value === SELF && !await ask("Make this computer the main node?", text, "Make it the main node")) return;
    change("main", () => put(`${PATH}/main`, { main: value }), value === SELF ? "This computer is the main node." : "Saved. Requests here use only this computer's accounts.");
  }

  // ---- the main node ----

  function mainNames() {
    // A device paired both ways is in both lists under two ids; the one that can reach this computer is the one that can be its main.
    const rows = [...data.inbound, ...data.outbound.filter((device) => !data.inbound.some((row) => row.name === device.name))];
    const twice = (name) => rows.filter((row) => row.name === name).length > 1;
    return rows.map((row) => [row.id, twice(row.name) ? `${row.name} (${peerID(row.id)})` : row.name]);
  }

  function mainText() {
    if (isMain()) return "This computer sends work to the accounts that other devices let it use, and manages them where they allow that.";
    const name = mainNames().find(([id]) => id === data.main)?.[1];
    if (data.main) return `Requests here use only this computer's accounts. ${name ?? "The main"} can use only what you allow below.`;
    return data.outbound.length ? "Nobody is the main node, so requests here use only this computer's accounts. Choose this computer to use the accounts of the others too."
      : "Nobody is the main node, so requests here use only this computer's accounts.";
  }

  function orders() {
    if (!isMain() || !accounts.browser) return null;
    const lists = orderText(data, accounts, mode());
    return el("div", { class: "node-order" }, lists.map((list) => el("div", {}, lists.length > 1 || list.title !== "Requests in no group" ? el("h4", { class: "subhead", text: list.title }) : null,
      el("p", { text: list.text }), list.skipped.map((text) => el("p", { class: "inline-note", text })))));
  }

  function topCard() {
    if (data.main === null && !data.damaged && !data.inbound.length && !data.outbound.length && !members().length) return null;
    const pick = choice("Main node", [[SELF, `This computer${data.name ? ` (${data.name})` : ""}`], ...mainNames(), [null, "Nobody"]], setMain, "main");
    pick.set(data.main, saving || data.damaged);
    const told = data.notice?.message ?? (data.damaged ? "nodes.json cannot be used, so nothing is sent to other devices." : null);
    const wrong = isMain() && data.notice?.code !== "wrong_way" ? data.inbound.map((row) => row.reverse).filter(Boolean) : [];
    return el("section", { class: "card nodes-main", "aria-labelledby": "nodes-title", tabindex: "-1", "data-card": "main" },
      el("h3", { id: "nodes-title", text: "Main node" }), pick.node,
      line(mainText(), " This choice is kept on this computer and changes nothing on the other device or in the text chat further below."),
      told && el("div", { class: "callout", role: "note" }, told, data.notice && data.notice.code !== "damaged" ? [" ", el("a", { class: "btn-link", href: "#local", text: "Open Devices" })] : null),
      wrong.map((text) => el("p", { class: "inline-note", text })),
      orders(), errorFor("main"), message);
  }

  // ---- accounts of other devices ----

  function placePart(row, device) {
    const id = row.member?.id ?? row.key;
    const now = row.member ? row.member.group ?? "" : null;
    const taker = rowsOf(accounts.groups).find((group) => group.other_projects)?.name;
    const names = groupNames();
    if (row.member?.group && !names.includes(row.member.group)) names.push(row.member.group);
    const wanted = drafts.has(id) ? drafts.get(id) : now;
    const select = el("select", { class: "select", "data-key": `${id}:place`, "aria-label": `Use ${row.name} for`, disabled: saving, onchange() {
      drafts.set(id, JSON.parse(select.value));
      sync();
    } },
    el("option", { value: "null", text: "Not used" }), el("option", { value: '""', text: "Requests in no group" }), names.map((name) => el("option", { value: JSON.stringify(name), text: `Group ${name}` })));
    select.value = JSON.stringify(wanted);
    const save = act("Save", `${id}:save`, async () => {
      const group = JSON.parse(select.value);
      const rest = members().filter((member) => member.id !== row.member?.id);
      const next = group === null ? rest : [...rest, { device: device.id, kind: row.kind, account: row.id, group: group || null, position: null }];
      if (await saveMembers(row.key, next, group === null ? `${row.name} is not used any more.` : `${row.name} is last in ${group ? `group ${group}` : "the order for requests in no group"}.`)) {
        drafts.delete(id);
        render();
      }
    }, { label: `Save where ${row.name} is used`, style: "btn-primary" });
    const note = el("span", { class: "inline-note" });
    const trust = el("p", { class: "node-trust", role: "status" });
    function sync() {
      const value = JSON.parse(select.value);
      save.hidden = value === now;
      if (value === now) drafts.delete(id);
      setText(note, value === "" && taker ? `Group ${taker} takes those requests, so it would get none.` : "");
      setText(trust, now === null && value !== null ? TRUST : "");
    }
    sync();
    return [el("div", { class: "toolbar" }, el("span", { class: "small", text: "Use it for" }), select, save, note), trust];
  }

  function managePart(row, device) {
    const { account } = row;
    if (!account || device.state !== "online") return null;
    if (unreadable(account)) return el("p", { text: "Its state is not known right now." });
    const manage = (action, said) => change(row.key, () => post(`${PATH}/manage`, { device: device.id, kind: row.kind, account: row.id, action }, { timeout: SLOW_MS }), said, "Not done");
    const only = row.kind === "code" && row.id === DEFAULT; // its login has a flow of its own, which starts only there
    const out = isWaiting(account) && !only;
    const needs = account.signed_in === false || account.signin?.state === "failed" && account.signed_in !== true;
    const parts = [
      account.captcha && el("p", { class: "node-captcha", text: `${device.name} waits for a captcha there. The person at that device has to solve it.` }),
      out && el("p", { text: `A sign-in window is open on ${device.name}. The person at that device has to sign in.${account.manage ? " You can cancel it from here only if this computer asked for it." : ""}` }),
      account.signin?.state === "failed" && needs && el("p", { text: `On ${device.name}: ${failureText(row.kind, { ...account, signin: { ...account.signin, message: null, asked_by: data.name } })[0]}` }),
      only && needs && el("p", { text: `Somebody has to log in to Qwen Code on ${device.name}. That can only be done there.` }),
      !only && !account.manage && needs && el("p", { text: `Somebody has to sign in on ${device.name}. It does not let this computer ask for that.` }),
      account.manage && !only && (out ? act("Cancel that sign-in", `${row.key}:cancel`, () => manage("cancel_signin", `The sign-in on ${device.name} is cancelled.`))
        : needs && act(`Open a sign-in window on ${device.name}`, `${row.key}:signin`, () => manage("signin", `Asked ${device.name} to open a sign-in window.`))),
    ].filter(Boolean);
    return parts.length ? parts : null;
  }

  function farFacts(account) {
    const models = rowsOf(account.models).map((model) => model.id);
    return [
      models.length ? el("span", { title: models.join(", "), text: `Models: ${models.slice(0, SHOWN_MODELS).join(", ")}${models.length > SHOWN_MODELS ? ` and ${models.length - SHOWN_MODELS} more` : ""}` }) : null,
      typeof account.weekly_left_pct === "number" ? el("span", { text: `Weekly Agent limit: ${Math.round(account.weekly_left_pct)}% left, as Qwen reports it` })
        : account.kind === "code" ? el("span", { text: "Weekly Agent limit: not known" }) : null,
    ];
  }

  function farRow(row, device) {
    const account = unreadable(row.account) ? null : row.account;
    const limits = account ? asLocal(account).limits.filter((limit) => limit.kind !== "captcha") : [];
    const shares = account ? rowsOf(account.estimate).map((item) => [item.model, shareOf(item)]).filter(([, share]) => share) : [];
    const box = account?.manage && account.id !== DEFAULT && device.state === "online"
      ? toggle(`Use ${row.name} at all`, account.enabled !== false, () => change(row.key, () => post(`${PATH}/manage`, { device: device.id, kind: row.kind, account: row.id, action: box.checked ? "enable" : "disable" }, { timeout: SLOW_MS }),
        `${row.name} is ${box.checked ? "on" : "off"} there.`, "Not done"), { "data-key": `${row.key}:on`, disabled: saving }) : null;
    return el("li", { class: "node-account" },
      el("div", { class: "server-title" }, el("strong", { text: row.label }), row.account ? badge(...farState(row.account, device)) : null, el("span", { class: "muted small", text: KIND[row.kind] }),
        box && el("label", { class: "check node-switch" }, box, el("span", { class: "small", text: account.enabled === false ? "Off there" : "On there" }))),
      el("div", { class: "account-body" },
        account && el("div", { class: "server-meta" }, farFacts(account)),
        limits.length > 0 && el("ul", { class: "account-limits" }, limits.map((limit) => el("li", {}, liveText((now) => limitText(limit, now))))),
        shares.length > 0 && el("p", { class: "inline-note", text: `Last known estimate of the chat limit used: ${shares.map(([model, share]) => `${model} ${share.words}`).join(", ")}. Estimate from messages sent through Neura there, not Qwen's meter.` }),
        managePart(row, device),
        account && !account.use ? el("p", { text: `${device.name} lets this computer manage it, not use it.` }) : placePart(row, device),
        row.member?.problem && el("p", { class: "inline-error", text: row.member.problem }), errorFor(row.key)));
  }

  function deviceCard(device) {
    const there = rowsOf(device.status?.accounts);
    const mine = members().filter((member) => member.device === device.id);
    const rowOf = (kind, id, account, member) => ({ kind, id, account, member, key: `${device.id}:${kind}:${id}`, label: account?.label ?? (id === DEFAULT ? DEFAULT : id), name: `${account?.label ?? (id === DEFAULT ? DEFAULT : id)} on ${device.name}` });
    const rows = [...there.map((account) => rowOf(account.kind, account.id, account, mine.find(same(account)))),
      ...mine.filter((member) => !there.some(same(member))).map((member) => rowOf(member.kind, member.account, null, member))];
    const [words, kind] = STATE[device.state] ?? [String(device.state), "outline"];
    return el("article", { class: "server", tabindex: "-1", "aria-label": device.name, "data-card": device.id },
      el("div", { class: "server-head" }, el("div", { class: "server-title" }, el("h4", { class: "server-name" }, el("bdi", { text: device.name })), badge(words, kind),
        device.status?.busy > 0 && device.state === "online" && badge(device.status.busy === 1 ? "1 turn from other devices runs" : `${device.status.busy} turns from other devices run`, "accent"))),
      el("div", { class: "server-body" },
        device.state === "unpaired" ? refused(device.name).map((text) => line(text)) : device.message && line(upper(device.message)),
        device.state === "offline" && there.length > 0 && typeof device.seen === "number" && el("p", { class: "inline-note", text: `What follows is from ${clockText(isoOf(device.seen))}.` }),
        rows.length > 0 && el("ul", { class: "node-accounts" }, rows.map((row) => farRow(row, device))),
        device.state === "online" && listOf(device.status?.servers).length > 0 && el("p", { class: "inline-note", text: `MCP servers that agent runs may use there: ${device.status.servers.join(", ")}.` })));
  }

  function remoteSection() {
    if (!isMain()) return null;
    const gone = members().filter((member) => !deviceOf(member.device));
    const devices = [...data.outbound, ...[...new Set(gone.map((member) => member.device))].map((id) => ({ id, name: "A device that is not paired any more", state: "gone", message: null, status: null }))];
    if (!devices.length) return null;
    return el("section", { class: "section", "aria-labelledby": "nodes-remote" },
      el("h3", { id: "nodes-remote", text: "Accounts on other devices" }),
      el("p", { class: "callout", role: "note", text: TERMS }),
      el("div", { class: "servers" }, devices.map(deviceCard)));
  }

  // ---- what others may use here ----

  const labelOf = (key) => {
    const account = data.local.find((row) => keyOf(row) === key);
    return account ? `${account.label}${account.kind === "code" ? " (Qwen Code)" : ""}` : "a removed account";
  };

  function setGrant(row, { use = [], manage = [], tools = [] } = {}) {
    const back = (key) => ({ kind: key.slice(0, key.indexOf(":")), id: key.slice(key.indexOf(":") + 1) });
    const logins = [...new Set([...use, ...manage])].map((key) => ({ ...back(key), stamp: data.local.find((account) => keyOf(account) === key)?.stamp ?? null }));
    return put(`${PATH}/grant`, { device: row.id, use: use.map(back), manage: manage.map(back), tools, logins, confirm: true,
      expected: Object.fromEntries(RIGHTS.map((right) => [right, row[right]?.rev ?? null])) }, { timeout: SLOW_MS });
  }

  function permitCard(row) {
    const some = RIGHTS.some((right) => itemsOf(row[right]).length || voidOf(row[right]).length);
    const fact = (right, title, words) => {
      const items = itemsOf(row[right]).map(words);
      return [el("dt", { text: title }), el("dd", {}, items.length ? items.join(", ") : el("span", { class: "muted", text: "nothing" }),
        voidOf(row[right]).map((key) => el("span", { class: "cell-sub", text: `${words(key)} was allowed. ${right === "tools" ? "What the server runs has changed" : "Its login has changed"} or it was removed, so it is not allowed now.` })))];
    };
    const name = `${row.name} (${peerID(row.id)})`;
    return el("article", { class: "server", tabindex: "-1", "aria-label": row.name, "data-card": row.id },
      el("div", { class: "server-head" }, el("div", { class: "server-title" }, el("h4", { class: "server-name" }, el("bdi", { text: row.name })),
        row.problem ? badge("cannot be read", "bad") : RIGHTS.some((right) => itemsOf(row[right]).length) ? badge("has permissions", "accent") : badge("nothing allowed", "outline")),
      el("div", { class: "server-side" }, row.problem ? null : act(some ? "Change" : "Allow something", `${row.id}:grant`, () => askGrant(row), { label: `${some ? "Change" : "Set"} what ${name} may use`, off: Boolean(asking) }),
        some && act("Revoke", `${row.id}:revoke`, () => change(row.id, () => setGrant(row), `These permissions of ${row.name} are revoked. A text chat shared further below stays.`, "Not revoked"), { label: `Revoke these permissions of ${name}`, style: "btn-danger" }))),
      el("div", { class: "server-body" }, some && !row.problem && el("p", { class: "inline-note", text: "Revoke ends all these permissions. It does not end a text chat shared further below." }),
        row.problem ? el("p", { class: "inline-error", text: upper(row.problem) }) : some && el("dl", { class: "kv node-rights" }, fact("use", "Use", labelOf), fact("manage", "Manage", labelOf), fact("tools", "MCP tools", (key) => key)),
        asking?.id === row.id && el("p", { class: "node-asking" }, el("span", { class: "spinner", "aria-hidden": "true" }), ASKING), errorFor(row.id)));
  }

  function permitSection() {
    if (!data.inbound.length) {
      return data.main !== null || data.outbound.length || members().length || data.damaged ? null
        : el("p", { class: "muted small section" }, "Qwen accounts on another computer can stand in too: pair it in ", el("a", { class: "btn-link", href: "#local", text: "Devices" }), ".");
    }
    return el("section", { class: "section", "aria-labelledby": "nodes-permits" },
      el("h3", { id: "nodes-permits", text: "What other computers may use here" }),
      el("p", { class: "lead small", text: "Nothing until you allow it. Pairing, and what you allow for local models or text chats, does not count here." }),
      el("div", { class: "servers" }, data.inbound.map(permitCard)));
  }

  /** Opens the permissions of a device. Before that, and at no other time, Qwen is asked whose the default Qwen Code login is. */
  async function askGrant(row) {
    if (!data.local.some((account) => account.manageable === false)) return openGrant(row); // an older server has no such question
    const mine = asking = { id: row.id };
    setText(message, ASKING);
    render();
    try {
      const next = await post(`${PATH}/confirm`, { device: row.id }, { timeout: CONFIRM_MS });
      if (asking !== mine) return; // revoked, or the tab was left, meanwhile
      revision++;
      take(next);
    } catch {
      // That login keeps the server's last word on it; everything else can be allowed all the same.
      if (asking !== mine) return;
    }
    asking = null;
    setText(message, "");
    render();
    drawn();
    const now = data?.inbound.find((other) => other.id === row.id);
    if (!now || now.problem || document.querySelector("dialog[open]")) return;
    focusOn(`${row.id}:grant`);
    openGrant(now);
  }

  function openGrant(row) {
    openDialog(`What ${row.name} may use here`, (dlg) => {
      const main = row.name;
      const before = Object.fromEntries(RIGHTS.map((right) => [right, itemsOf(row[right])]));
      const error = el("div", { class: "inline-error", role: "alert", tabindex: "-1" });
      const boxes = [];
      const consent = Object.fromEntries(RIGHTS.map((right) => [right, el("div", { class: "node-consent" })]));
      const chosen = (right) => boxes.filter((item) => item.right === right && item.box.checked && !(right === "tools" && !anyUse())).map((item) => item.key);
      const anyUse = () => boxes.some((item) => item.right === "use" && item.box.checked);

      function option(right, key, name, reason, off) {
        const box = el("input", { type: "checkbox", checked: before[right].includes(key), onchange: sync });
        const lost = voidOf(row[right]).includes(key);
        const why = [reason, off && "It is switched off now.", lost && (right === "tools" ? "It was allowed before; what it runs has changed." : "It was allowed before; its login has changed.")].filter(Boolean).join(" ");
        boxes.push({ right, key, box, locked: Boolean(reason) && !box.checked });
        return el("label", { class: "check account-check" }, box, el("span", {}, name, why ? el("span", { class: "setting-hint", text: why }) : null));
      }
      const local = (right) => (data.local.length ? data.local.map((account) => (right === "manage" && account.manageable === false
        ? el("p", { class: "inline-note", text: `${labelOf(keyOf(account))} can be used from another computer, but not managed from there.` })
        : option(right, keyOf(account), labelOf(keyOf(account)), account.reason, account.enabled === false))) : line("There is no account here."));
      const part = (right, title, rows, hint = null) => el("fieldset", { class: "node-right" }, el("legend", { text: title }), consent[right], rows, hint);
      const noUse = el("p", { class: "inline-note", text: "Allow the use of an account first." });
      const parts = [part("use", "Use accounts", local("use")), part("manage", "Manage accounts", local("manage")),
        part("tools", "Run MCP tools", data.servers.length ? data.servers.map((server) => option("tools", server.name, server.name, server.reason)) : line("There is no MCP server here. Add one in the MCP tab."), noUse)];

      const cancel = el("button", { class: "btn", type: "button", text: "Cancel", onclick: () => dlg.close() });
      const save = el("button", { class: "btn btn-primary", type: "button", text: "Allow this", onclick: submit });
      let busy = false;

      function sync() {
        noUse.hidden = anyUse() || !data.servers.length;
        for (const item of boxes) item.box.disabled = busy || item.locked || item.right === "tools" && !anyUse();
        const texts = { use: useText(main), manage: manageText(main), tools: toolsText(main, chosen("tools")) };
        for (const right of RIGHTS) fill(consent[right], texts[right].map((text) => el("p", { text })));
        save.disabled = busy || RIGHTS.every((right) => JSON.stringify([...chosen(right)].sort()) === JSON.stringify([...before[right]].sort()));
        cancel.disabled = busy;
        setText(save, busy ? "Saving" : save.disabled || RIGHTS.some((right) => chosen(right).length) ? "Allow this" : "Take everything away");
      }

      async function submit() {
        if (save.disabled) return;
        const wanted = Object.fromEntries(RIGHTS.map((right) => [right, chosen(right)]));
        busy = true;
        dlg.setBusy(true);
        setText(error, "");
        sync();
        dlg.dialog.focus();
        revision++;
        try {
          take(await setGrant(row, wanted));
          problem = null;
          setText(message, `Saved what ${main} may use.`);
          dlg.setBusy(false);
          dlg.close();
          revision++;
          render();
          focusOn(`${row.id}:grant`);
          drawn();
        } catch (failure) {
          busy = false;
          dlg.setBusy(false);
          revision++;
          sync();
          setText(error, `Not saved: ${failure.message}${failure.status === 409 ? " Close this and look at it again." : ""}`);
          error.focus();
          load();
        }
      }
      sync();
      return { body: el("div", { class: "node-grant" }, parts, error), actions: [cancel, save], focus: cancel };
    }, { wide: true });
  }

  // ---- the backup model ----

  function backupPart() {
    const { on = false, can_change: free = false, message: told = null } = data.fallback ?? {};
    const box = toggle(`Use Qwen3.8-max when Qwen4-max is used up everywhere`, on, () => change("backup", () => put(`${PATH}/fallback`, { on: box.checked }), box.checked ? "Qwen3.8-max is the backup now." : "No backup model for Qwen4-max any more."), { "data-key": "backup", disabled: saving || !free });
    return [el("h4", { class: "subhead", text: "Backup model" }), el("div", { class: "swap-part" }, el("label", { class: "check" }, box, el("span", { text: "When Qwen4-max is used up everywhere, use Qwen3.8-max on this computer" })),
      el("p", { class: "inline-note", text: "A backup model also answers when Qwen4-max fails in other ways: it is unavailable, too many requests, an error at Qwen, or a refusal." }),
      told && el("p", { class: "inline-note", text: told }), errorFor("backup")), backupDevicesPart()];
  }

  /** QWEN_PROXY_ROTATE_BACKUP_DEVICES; null for a server that does not know it. */
  function backupDevicesPart() {
    const { on = false, can_change: above = false, models: known, devices, devices_can_change: free } = data.fallback ?? {};
    if (typeof devices !== "boolean" || typeof free !== "boolean") return null;
    const key = "backup:devices";
    const models = backupModels(data.fallback);
    const names = joined(models.length ? models : [BACKUP]);
    const are = models.length > 1 ? "are" : "is";
    const text = `Then try ${names} on the other accounts and devices too`;
    const why = !free ? "Set outside the dashboard, which cannot change it." : !models.length ? (!known || above && !on ? "Only while the switch above is on." : "Only while Qwen4-max has a backup model that answers at a limit.")
      : !isMain() || !members().some((member) => member.kind === "browser") ? "Only when this computer is the main node and uses a web account of another device." : null;
    const box = toggle(text, devices, () => change(key, () => put(`${PATH}/fallback`, { devices: box.checked }),
      box.checked ? `${names} ${are} tried on the other accounts and devices too now.` : `${names} ${are} used only on this computer's own account now.`),
    { "data-key": key, disabled: saving || Boolean(why), "aria-describedby": why ? "backup-devices-why" : null });
    return el("div", { class: "swap-part" }, el("label", { class: "check" }, box, el("span", { text })),
      why && el("p", { class: "inline-note", id: "backup-devices-why", text: why }), errorFor(key));
  }

  // ---- drawing ----

  /** The key of the control that has the focus; `resting`: whether it is on a card, or nowhere, because that control is off. */
  function focused(resting = false) {
    const at = document.activeElement;
    if (resting) return at === document.body || slots.some((slot) => slot.contains(at)) && Boolean(at.dataset.card);
    return slots.some((slot) => slot.contains(at)) ? at.dataset.key ?? null : null;
  }

  function focusOn(key) {
    const all = (name) => slots.flatMap((slot) => [slot, ...slot.querySelectorAll(`[data-${name}]`)]);
    const found = all("key").find((node) => node.dataset.key === key);
    if (found && !found.disabled) return found.focus();
    (found?.closest("[data-card]") ?? all("card").find((card) => card.dataset.card && `${key}:`.startsWith(`${card.dataset.card}:`)))?.focus({ preventScroll: true });
  }

  function render() {
    if (!data) return;
    const next = JSON.stringify([data, accounts, mode(), problem, saving, asking]);
    if (next === shape) return;
    shape = next;
    const at = document.activeElement;
    const key = slots.some((slot) => slot.contains(at)) ? at.dataset.key ?? at.dataset.card : null;
    fill(top, topCard());
    fill(remote, remoteSection());
    fill(permits, permitSection());
    fill(backup, backupPart());
    backup.hidden = false;
    if (key) focusOn(key);
  }

  function hideAll() {
    data = asking = null;
    shape = "";
    for (const slot of slots) fill(slot);
    backup.hidden = true;
  }

  async function load() {
    if (!onThisComputer()) return;
    const before = ++revision;
    try {
      const next = await get(PATH, { timeout: SLOW_MS });
      if (before !== revision || saving) return;
      if (!Array.isArray(next?.inbound) || !Array.isArray(next.outbound)) return hideAll();
      take(next);
      if (!document.querySelector("dialog[open]")) render();
      drawn();
    } catch (error) {
      if (before !== revision) return;
      if ([403, 404].includes(error.status)) {
        hideAll();
        drawn();
      } else if (data) setText(message, `Not updated: ${error.message}`);
    }
  }

  const waits = () => Boolean(data) && isMain() && data.outbound.some((device) => device.status?.busy || rowsOf(device.status?.accounts).some((account) => account.captcha || isWaiting(account)));
  const polling = poller(load, () => (waits() ? BUSY_MS : POLL_MS));

  return {
    top, remote, permits, backup,
    show: polling.start,
    hide() {
      polling.stop();
      if (!asking) return;
      asking = null; // a dialog must not open over another tab
      setText(message, "");
      render();
    },
    refresh() {
      problem = null;
      polling.now();
    },
    /** GET /accounts, whenever it was read. */
    learn(next) {
      accounts = next;
      if (!document.querySelector("dialog[open]")) render();
    },
    redraw: render,
    /** Whether this computer is the main of devices, so the order lists matter even with one account here. */
    active: () => Boolean(data) && isMain() && (data.outbound.length > 0 || members().length > 0),
    /** The accounts of other devices in an order list; `group` null: for requests in no group. */
    members: (group, kind) => (isMain() ? members().filter((member) => member.group === group && member.kind === kind) : []),
    /** The names of devices with permissions here, and of those that gave this computer some. */
    permitted: () => ({ here: (data?.inbound ?? []).filter((row) => RIGHTS.some((right) => itemsOf(row[right]).length)).map((row) => row.name),
      there: isMain() ? data.outbound.filter((device) => Object.values(device.status?.grant ?? {}).some(Boolean)).map((device) => device.name) : [] }),
    /** [words, badge kind] of one of them. */
    stateOf(member) {
      const device = deviceOf(member.device);
      const account = rowsOf(device?.status?.accounts).find(same(member));
      return !device ? STATE.gone : account ? account.use || unreadable(account) || device.state !== "online" ? farState(account, device) : ["not allowed there", "outline"] : STATE[device.state] ?? ["unknown", "outline"];
    },
    /** Saves an order list with accounts of other devices in it. */
    async arrange(list) {
      revision++;
      try {
        take(await put(`${PATH}/members`, bodyOf(placed(list, members()))));
      } finally {
        revision++;
      }
      render();
    },
    /** What is chosen and not saved. */
    unsaved: () => (drafts.size ? ["where an account of another device is used"] : []),
  };
}
