// The Accounts tab's part about other computers: what each of them may use here, the backup model, and in words what happens to a turn
// now. Only on the dashboard of this computer; a server without the routes shows nothing of it. Their accounts are ordinary cards of accounts.js.

import { KINDS, accountState, isLink, limitsOf, listOf, rowsOf, unusedCode, wholeLimits } from "./account_state.js";
import { get, post, put } from "./api.js";
import { openDialog } from "./dialog.js";
import { badge, el, fill, poller, setText, toggle } from "./dom.js";
import { clockText } from "./limits.js";
import { numberNode } from "./link.js";
import { onThisComputer } from "./offline.js";
import { peerID } from "./pairing.js";
import { DEFAULT } from "./rotation.js";
import { isWaiting } from "./signin.js";

const PATH = "/nodes";
const POLL_MS = 15000;
const SLOW_MS = 30000; // a device is asked for each write
const CONFIRM_MS = 45000; // Qwen has 20 s to say whose a login is, then the devices are asked
const MODEL = "qwen4-max";
const BACKUP = "qwen3.8-max";
const RIGHTS = ["use", "manage", "tools"];
const ASKING = "Asking Qwen whose Qwen Code login this computer has. The permissions open after that.";

const upper = (text) => `${text.charAt(0).toUpperCase()}${text.slice(1)}`;
const line = (...words) => el("p", { class: "panel-sub" }, words);

/** Why an account does not take this model now, or null. */
function away(account, model) {
  if (account.enabled === false) return "switched off";
  const [words] = accountState(account);
  if (account.device && account.device.state !== "online") return words;
  if (unusedCode(account) || words === "needs sign-in" || isWaiting(account)) return "not signed in";
  const limit = wholeLimits(account)[0] ?? limitsOf(account).find((own) => own.kind === "model" && String(own.model).toLowerCase() === model.toLowerCase());
  if (!limit) return null;
  if (limit.kind === "captcha") return "waiting for a captcha";
  const until = clockText(limit.until);
  return `at its limit${until ? ` until ${until}` : ""}`;
}

/** The models that stand in for qwen4-max, in their order. A server without `models` only says whether it is the one of the switch. */
const backupModels = (fallback) => (Array.isArray(fallback?.models) ? fallback.models.filter((model) => typeof model === "string" && model) : fallback?.on ? [BACKUP] : []);
// A message beside a switch that can be changed says that backup models are off for limits; any other leaves the backup working.
const atLimits = (fallback) => (fallback?.can_change && fallback.message ? [] : backupModels(fallback));
const modelName = (model) => model.replace(/^qwen/i, "Qwen");
const joined = (models, word = "and") => models.map(modelName).join(", ").replace(/, ([^,]*)$/, ` ${word} $1`);

/**
 * What happens to a qwen4-max turn now, in words: [{ title, text, skipped }], one for each order list with an account of another computer, or
 * for the first list when none has one. `name`: of this computer; `mode`: QWEN_CODE_MODE; `accounts`: GET /accounts.
 */
export function orderText({ name, fallback }, accounts, mode = null) {
  const rules = accounts.rotation ?? {};
  const groups = rowsOf(accounts.groups);
  const taker = groups.find((group) => group.other_projects);
  const loose = { browser: [DEFAULT], code: [DEFAULT], ...accounts.loose, name: null };
  const lists = [...(taker ? [] : [loose]), ...groups];
  const here = (kind, id) => rowsOf(accounts[kind]).find((account) => account.id === id);
  const far = lists.filter((group) => KINDS.some((kind) => listOf(group[kind]).some((id) => here(kind, id)?.device)));
  const models = atLimits(fallback);
  return (far.length ? far : lists.slice(0, 1)).map((group) => {
    const kinds = mode === "prefer" ? ["code", "browser"] : ["browser"];
    const list = kinds.flatMap((kind) => listOf(group[kind]).map((id) => {
      const account = here(kind, id);
      const there = Boolean(account?.device);
      const why = (model) => (account ? away(account, model) : "removed");
      return { kind, far: there, where: name ?? "This computer", label: account?.label ?? id, whole: !there && Boolean(account) && wholeLimits(account).some((limit) => limit.kind !== "captcha"), why: why(MODEL), later: models.map(why),
        unused: Boolean(account) && unusedCode(account) };
    })).filter((item) => !item.unused);
    const nameOf = (item) => {
      if (item.far) return item.label;
      const twins = list.filter((other) => other.kind === item.kind && !other.far);
      const more = [twins.length > 1 ? item.label : null, item.kind === "code" ? "Qwen Code" : null].filter(Boolean).join(", ");
      return `${item.where}${more ? ` (${more})` : ""}`;
    };
    const names = (rules.on ? list : list.slice(0, 1)).map(nameOf);
    const first = !names.length ? "Qwen4-max: no account." : rules.order === "least_used" && names.length > 1
      ? `Qwen4-max: ${names.slice(0, -1).join(", ")} or ${names.at(-1)}, the least used first.` : `Qwen4-max: ${names.join(", then ")}.`;
    const backup = models.length ? list.find((item) => !item.far && item.kind === "browser" && item.why !== "switched off") : null;
    const web = list.filter((item) => item.kind === "browser");
    // With an account of another computer in the list, all its web accounts take the backup, those of this computer too.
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
 * `link`: what link.js made. `drawn()`: after each drawing. `mode()`: QWEN_CODE_MODE, or null. `chats()`: whether there is a text chat with its own permission.
 * The nodes are `top`, `permits`, and `backup` for the card with the switches.
 */
export function createNodes({ link, drawn, mode, chats }) {
  const top = el("div");
  const permits = el("div");
  const backup = el("section", { "aria-label": "Backup model", tabindex: "-1", "data-card": "backups", hidden: true });
  const slots = [top, permits, backup];
  const message = el("p", { class: "inline-note", role: "status" });
  const backupSaid = el("p", { class: "inline-note", role: "status" });
  let data = null;
  let accounts = {};
  let shape = "";
  let saving = false;
  let revision = 0; // of what the server has: a read from before a change is not drawn over it
  let asking = null; // { id }: the device whose permissions open once Qwen was asked whose the default Qwen Code login is
  let problem = null; // { key, text }: a refused change, shown where it was made

  const afar = (kind) => rowsOf(accounts[kind]).filter((account) => account.device && !isLink(account));
  const errorFor = (key) => (problem?.key === key ? el("p", { class: "inline-error", role: "alert", text: problem.text }) : null);
  const act = (text, key, onclick, { label = null, style = "", off = false } = {}) => el("button", { class: `btn btn-small ${style}`.trim(), type: "button", text,
    "aria-label": label, "data-key": key, disabled: saving || off, onclick });

  // ---- changes ----

  function take(next) {
    data = { ...next, inbound: rowsOf(next.inbound), local: rowsOf(next.local), servers: rowsOf(next.servers) };
  }

  /** Sends one change; its answer is the newest state. True when it was accepted. */
  async function change(key, work, said, failed = "Not saved") {
    if (saving) return false;
    const pressed = focused();
    const out = key.startsWith("backup") ? backupSaid : message;
    asking = null;
    saving = true;
    problem = null;
    revision++;
    setText(out, "Saving");
    render();
    let done = false;
    try {
      take(await work());
      done = true;
      setText(out, said);
    } catch (error) {
      problem = { key, text: `${failed}: ${error.message}` };
      setText(out, "");
    }
    saving = false;
    revision++;
    render();
    if (pressed && focused(true)) focusOn(pressed);
    if (!done) load(); // what is there now, below the refusal
    return done;
  }

  /** What is wrong with the file or the list of computers, which stops their accounts. */
  function topPart() {
    if (accounts.devices_error) return null; // said by the Accounts tab itself, also where this part is not shown
    const told = data.damaged || data.notice?.code === "roster" ? data.notice?.message ?? "The list of accounts on other computers cannot be used, so nothing is sent to them." : null;
    return told && el("div", { class: "callout", role: "note", text: told });
  }

  function orders() {
    if (!KINDS.some((kind) => afar(kind).length)) return null;
    const lists = orderText(data, accounts, mode());
    return [el("h4", { class: "subhead", text: "What happens to a Qwen4-max turn now" }), el("div", { class: "node-order" }, lists.map((list) => el("div", {}, lists.length > 1 || list.title !== "Requests in no group" ? el("h5", { class: "subhead", text: list.title }) : null,
      el("p", { text: list.text }), list.skipped.map((text) => el("p", { class: "inline-note", text })))))];
  }

  // ---- what others may use here ----

  const labelOf = (key) => {
    const account = data.local.find((row) => keyOf(row) === key);
    if (!account) return "a removed account";
    return account.id === DEFAULT ? `${account.kind === "code" ? "Qwen Code" : "Qwen chat"} (default)` : `${account.label}${account.kind === "code" ? " (Qwen Code)" : ""}`;
  };

  function setGrant(row, { use = [], manage = [], tools = [] } = {}) {
    const back = (key) => ({ kind: key.slice(0, key.indexOf(":")), id: key.slice(key.indexOf(":") + 1) });
    const logins = [...new Set([...use, ...manage])].map((key) => ({ ...back(key), stamp: data.local.find((account) => keyOf(account) === key)?.stamp ?? null }));
    return put(`${PATH}/grant`, { device: row.id, use: use.map(back), manage: manage.map(back), tools, logins, confirm: true,
      expected: Object.fromEntries(RIGHTS.map((right) => [right, row[right]?.rev ?? null])) }, { timeout: SLOW_MS });
  }

  /** Until the other computer has compared it. */
  const numberFor = (row) => link.data()?.computers.find((other) => other.id === row.id)?.number;

  function permitCard(row) {
    const some = RIGHTS.some((right) => itemsOf(row[right]).length || voidOf(row[right]).length);
    const fact = (right, title, words) => {
      const items = itemsOf(row[right]).map(words);
      const lost = voidOf(row[right]);
      return items.length + lost.length > 0 && [el("dt", { text: title }), el("dd", {}, items.length ? items.join(", ") : el("span", { class: "muted", text: "nothing" }),
        lost.map((key) => el("span", { class: "cell-sub", text: `${words(key)} was allowed. ${right === "tools" ? "What the server runs has changed" : "Its login has changed"} or it was removed, so it is not allowed now.` })))];
    };
    const name = `${row.name} (${peerID(row.id)})`;
    const number = numberFor(row);
    const uses = itemsOf(row.use).length > 0;
    return el("article", { class: "server", tabindex: "-1", "aria-label": row.name, "data-card": row.id },
      el("div", { class: "server-head" }, el("div", { class: "server-title" }, el("h4", { class: "server-name" }, el("bdi", { text: row.name })),
        row.problem ? badge("cannot be read", "bad") : RIGHTS.some((right) => itemsOf(row[right]).length) ? badge("allowed", "accent") : badge("nothing allowed", "outline")),
      el("div", { class: "server-side" }, row.problem ? null : some || !link.data() ? act(uses ? "Change" : "Let it use my accounts", `${row.id}:grant`, () => askGrant(row), { label: uses ? `Change what ${name} may use` : `Let ${name} use my accounts`, off: Boolean(asking) })
        : act("Let it use my accounts", `${row.id}:grant`, () => link.openShare(row), { label: `Let ${name} use my accounts` }),
        some && act("Revoke", `${row.id}:revoke`, () => change(row.id, () => setGrant(row), `${row.name} cannot use your accounts any more.${chats() ? " A text chat shared further below stays." : ""}`, "Not revoked"), { label: `Revoke what ${name} may use`, style: "btn-danger" }))),
      el("div", { class: "server-body" }, number && el("div", { class: "link-same" }, numberNode(number), el("p", { text: `Now go to ${row.name} and choose “Yes, use it”. It must show this number there.` })),
        some && !row.problem && chats() && el("p", { class: "inline-note", text: "Revoke ends all of this. It does not end a text chat shared further below." }),
        row.problem ? el("p", { class: "inline-error", text: upper(row.problem) }) : some && el("dl", { class: "kv node-rights" }, fact("use", "Uses", labelOf), fact("manage", "Manages", labelOf), fact("tools", "Runs MCP tools", (key) => key)),
        asking?.id === row.id && el("p", { class: "node-asking" }, el("span", { class: "spinner", "aria-hidden": "true" }), ASKING), errorFor(row.id)));
  }

  function permitSection() {
    if (!data.inbound.length && !link.data()) return null;
    const some = data.inbound.some((row) => RIGHTS.some((right) => itemsOf(row[right]).length || voidOf(row[right]).length) || row.problem);
    return el("section", { class: "section", "aria-labelledby": "nodes-permits" },
      el("h3", { id: "nodes-permits", text: "Computers that use my accounts" }),
      el("p", { class: "lead small", text: some ? "Change what you allowed, or take it back. It counts at once." : "None. A computer that wants to use them asks here first, and nothing happens until you allow it." }),
      message,
      data.inbound.length > 0 && el("div", { class: "servers" }, data.inbound.map(permitCard)),
      link.data() && link.more);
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
    return [orders(), el("h4", { class: "subhead", text: "Backup model" }), el("div", { class: "swap-part" }, el("label", { class: "check" }, box, el("span", { text: "When Qwen4-max is used up everywhere, use Qwen3.8-max on this computer" })),
      el("p", { class: "inline-note", text: "A backup model also answers when Qwen4-max fails in other ways: it is unavailable, too many requests, an error at Qwen, or a refusal." }),
      told && el("p", { class: "inline-note", text: told }), errorFor("backup")), backupDevicesPart(), backupSaid];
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
      : !afar("browser").length ? "Only while a web account of another computer is used here." : null;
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
    const next = JSON.stringify([data, accounts, mode(), problem, saving, asking, Boolean(link.data()), data.inbound.map(numberFor), chats()]);
    if (next === shape) return;
    shape = next;
    const at = document.activeElement;
    const key = slots.some((slot) => slot.contains(at)) ? at.dataset.key ?? at.dataset.card : null;
    fill(top, topPart());
    fill(permits, permitSection());
    fill(backup, backupPart());
    backup.hidden = false;
    if (key) focusOn(key);
    drawn();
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
    if (data?.inbound.some(numberFor)) link.load(); // the number goes once the other computer has compared it
    try {
      const next = await get(PATH, { timeout: SLOW_MS });
      if (before !== revision || saving) return;
      if (!Array.isArray(next?.inbound)) return hideAll();
      take(next);
      if (!document.querySelector("dialog[open]")) render();
    } catch (error) {
      if (before !== revision) return;
      if ([403, 404].includes(error.status)) hideAll();
      else if (data) setText(message, `Not updated: ${error.message}`);
    }
  }

  const polling = poller(load, POLL_MS);
  link.watch((wrote) => {
    if (wrote) polling.now();
    if (!document.querySelector("dialog[open]")) render();
  });

  return {
    top, permits, backup,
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
    /** The names of computers with permissions here. */
    permitted: () => (data?.inbound ?? []).filter((row) => RIGHTS.some((right) => itemsOf(row[right]).length)).map((row) => row.name),
  };
}
