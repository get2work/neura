// Accounts tab: the Qwen accounts with their state and limits, adding, signing in and removing them, the groups that let
// them stand in for each other, and the recent moves. An account of another computer is a row like the others, with `device`.
// An older server cannot add or sign in (its accounts have no `signin`): the page then gives the exact command.

import { KINDS, TERMS, accountState, isLink, limitText, limitsOf, listOf, rowsOf, unusedCode } from "./account_state.js";
import { get, post, put, patch, del, seg } from "./api.js";
import { MODES } from "./code.js";
import { el, setText, stateBox, badge, none, toggle, copyButton, poller, fmtTime, fmtFull, fill, plural } from "./dom.js";
import { openDialog, field } from "./dialog.js";
import { shareOf } from "./estimate.js";
import { icon } from "./icons.js";
import { createLink, numberNode, sameQuestion } from "./link.js";
import { createPairedQwen } from "./paired_qwen.js";
import { clockText, liveText, pauseLive, resumeLive } from "./limits.js";
import { createNodes } from "./nodes.js";
import { DEFAULT, ROTATE, eventText, learn, nameOf, noteText } from "./rotation.js";
import { askedText, failureText, fromCodeLogin, isWaiting, signinSteps, stateText, where } from "./signin.js";
import { CAPTCHA_WAIT, CODE_MODE, createSwap } from "./swap.js";

export { accountState, limitText };

const POLL_MS = 15000;
const WAITING_MS = 2000;
const REMOVE_MS = 60000; // it ends the account's turns and closes its Chrome first
const MOVE_KEPT_MS = 600000; // a request that ended this long ago and is not in the log will not turn up there
// accounts._LABEL, for accounts and groups.
const LABEL = /^[A-Za-z0-9](?:[A-Za-z0-9 ._-]{0,38}[A-Za-z0-9._-])?$/;
const LABEL_RULE = "1 to 40 letters, digits, spaces, dots, dashes or underscores, starting with a letter or digit.";
const ORDER_TITLE = { browser: "Web chats, in order of use", code: "Qwen Code, in order of use" };
const CAPTCHA = {
  __proto__: null, never: "On a captcha a turn does not move, it waits for you.",
  now: "On a captcha a turn moves at once.",
};

// Why an account of another computer cannot be used, when the server has no sentence of its own.
const AWAY = {
  __proto__: null,
  waiting: (name) => `Waiting for ${name}: choose Allow there.`,
  missing: (name) => `It is not there yet on ${name}.`,
  offline: (name) => `${name} does not answer. Wake it and start Neura there.`,
  not_granted: (name) => `${name} no longer lets this computer use this account.`,
  unsupported: (name) => `Update Neura on ${name}.`,
  unpaired: (name) => `${name} does not know this computer any more.`,
  denied: (name) => `${name} did not allow it. Ask the person there, then choose Ask again.`,
  expired: (name) => `No answer from ${name}.`,
};

/**
 * Which requests a linked Qwen Code account gets, for each QWEN_CODE_MODE but off. `known`: whether its weekly Agent limit is; an account
 * without it is passed over for everything but code/ models.
 */
const CODE_USE = {
  __proto__: null,
  explicit: () => "Used only for code/ models. Other requests go to the web chat.",
  prefer: (known) => (known ? "Requests go to Qwen Code before the web chat, in the order of its list. This account stops taking them when its weekly Agent limit is down to the reserve; code/ models still use it."
    : "Qwen Code goes first, but the weekly Agent limit of this account is not known now, so only code/ models use it."),
  fallback: (known) => (known ? "Used for code/ models, and for other requests only while the web chat is blocked or waits for a captcha."
    : "Used only for code/ models now. It can stand in for a blocked web chat once its weekly Agent limit is known."),
};

/** The order of requests in no group; the server only lists it once an account of another computer is in it. */
const looseOf = (data) => (data.loose ? { name: "", browser: listOf(data.loose.browser), code: listOf(data.loose.code), projects: [] } : null);
const can = (account, action) => listOf(account.actions).includes(action);
const groupBody = (group) => ({ browser: listOf(group.browser), code: listOf(group.code), projects: listOf(group.projects), other_projects: Boolean(group.other_projects) });
const quoted = (name) => (/\s/.test(name) ? `"${name}"` : name);

/** `base`, or "base 2" and so on when that name is taken. */
function freeName(base, taken) {
  const used = new Set(taken.map((name) => String(name).toLowerCase()));
  for (let n = 1; ; n++) {
    const name = n === 1 ? base : `${base} ${n}`;
    if (!used.has(name.toLowerCase())) return name;
  }
}

/** The group a new account joins: that of the default account, else the one for all other projects. */
const homeGroup = (groups) => groups.find((group) => KINDS.some((kind) => listOf(group[kind]).includes(DEFAULT))) ?? groups.find((group) => group.other_projects) ?? null;

/** Why Qwen's answer to who is signed in there is missing, or null. The default account's chats go on without it. */
export function problemText(account) {
  if (account.enabled === false || !account.login_problem) return null;
  if (account.default) return `${account.login_problem}. Its chats go on; an added account with the same login goes unnoticed until this works.`;
  return `${account.login_problem}.${account.signed_in === false ? "" : " Its sign-in may be fine: the next request asks again."}`;
}

/** What is known about whose Qwen login a Qwen Code account has, in one sentence. */
export function loginText(account) {
  const open = account.logged_in && account.verified === false;
  if (!account.linked_browser) return `Not linked to a browser account${open ? "; Qwen has not confirmed yet whose login it is" : ""}`;
  const twin = nameOf(account.linked_browser);
  return account.verified ? `Same Qwen login as ${twin}` : `Added as the same Qwen login as ${twin}${open ? ", which Qwen has not confirmed yet" : ""}`;
}

function command(text, label = "Copy the command") {
  return el("div", { class: "mlx-command" }, el("code", { class: "mono", text }), copyButton(text, label));
}

/** The commands for a new account, for the label typed in; the browser one first, since most need nothing else. */
function addSteps() {
  const name = el("input", { class: "input", autocomplete: "off", spellcheck: "false", value: "work", "data-key": "new-name" });
  const f = field("Name of the new account", name, LABEL_RULE);
  const steps = el("div", { class: "account-steps" });
  let shown = "";
  function update() {
    const label = name.value.trim();
    const ok = LABEL.test(label) && label.toLowerCase() !== DEFAULT;
    f.set(ok ? "" : label.toLowerCase() === DEFAULT ? "default is the name of the account you already have." : `A name has ${LABEL_RULE}`);
    if (!ok || label === shown) return;
    shown = label;
    const code = quoted(`${label.slice(0, 35)}-code`);
    fill(steps,
      el("p", { text: "Opens a new Chrome window. Sign in there to the other Qwen account:" }),
      command(`neura accounts add browser ${quoted(label)}`),
      el("p", { text: "Only if you also want Qwen Code on that account:" }),
      command(`neura accounts add code ${code} --link ${quoted(label)}`),
      command(`neura accounts login ${code}`));
  }
  name.addEventListener("input", update);
  update();
  return { node: el("div", { class: "account-add" }, f.node, steps), focus: name };
}

/** `link`: what link.js made for the whole page. `codeChanged()`: QWEN_CODE_MODE was changed here. */
export function createAccounts(panel, { openSettings = null, link = createLink(), codeChanged = () => {} } = {}) {
  const updated = el("span", { class: "muted small num" });
  const paired = createPairedQwen({ changed: () => nodes.redraw() });
  const refresh = el("button", { class: "btn", type: "button", text: "Refresh", onclick() {
    load({ asked: true });
    paired.refresh();
    nodes.refresh();
    link.load();
  } });
  const add = el("button", { class: "btn", type: "button", text: "Add account", hidden: true, "data-key": "add", "aria-haspopup": "dialog", onclick: openAdd });
  const message = el("div", { class: "inline-note toolbar-gap", role: "status" });
  const notice = el("div", { class: "callout", role: "status", tabindex: "-1", hidden: true });
  const state = stateBox();
  const lead = el("div");
  const mine = el("div");
  const rest = el("div");
  const content = el("div", { hidden: true });
  panel.append(
    el("div", { class: "panel-head" },
      el("div", { class: "panel-title" }, el("h2", { text: "Accounts" }),
        el("p", { class: "panel-sub", text: "Your Qwen accounts, and which of them stand in for each other." })),
      el("span", { class: "spacer" }), updated, el("div", { class: "toolbar" }, add, refresh)),
    message, notice, state.node, content, paired.node);

  const nodes = createNodes({ link, drawn: () => paired.learn(nodes.permitted()), mode: () => codeMode ?? swap.value(CODE_MODE), chats: paired.shared });
  const swap = createSwap({ saved: load, loaded: redraw, backup: nodes.backup, openSettings });
  content.append(nodes.top, lead, swap.node, mine, rest, nodes.permits);
  link.watch((wrote) => wrote && polling.now());

  let data = null;
  let drawn = "";
  let saving = 0; // changes under way
  let answered = 0; // changes that were answered, also with a refusal
  let reads = 0;
  let shownRead = 0; // the latest read that is drawn
  let problem = null; // { key, text }: a refused change, shown where it was made
  let codeLogin = null; // GET /code `login`: the default Qwen Code login under way
  let codeMode = null; // QWEN_CODE_MODE as GET /code has it; null: not known
  let progress = null; // the open dialog that follows a new account: { draw, focusOn }
  let waits = false; // whether the last answer, drawn or not, has a sign-in or a link under way
  let visible = false;
  const arrived = new Set(); // accounts of other computers that came while this page was open
  const wantsCode = new Set(); // new browser accounts that get Qwen Code once they are signed in
  const projects = new Map(); // request id -> its project, for the moves

  // ---- pieces ----

  const all = (kind) => rowsOf(data[kind]).filter((account) => account.id);
  const groups = () => rowsOf(data.groups).filter((group) => group.name);
  const everyone = () => KINDS.flatMap(all);
  // Whether this server can add, sign in and remove, and whether it lets this device do so.
  const byButton = () => everyone().some((account) => "signin" in account);
  const untrusted = () => Boolean(data.error) && !data.configured;
  // The server keeps how a sign-in ended for 10 minutes only.
  const underWay = (account) => isWaiting(account) || ["waiting", "confirm"].includes(account.device?.state);
  const signedIn = (account) => account.signin?.state === "confirmed" || (account.signed_in === true && !isWaiting(account));
  const twinOf = (account) => all("code").find((code) => code.linked_browser === account.id);
  const linking = () => everyone().some(isLink);
  const alone = () => !groups().length && !everyone().some((account) => !account.default && !isLink(account));
  const accountOf = (kind, id) => all(kind).find((account) => account.id === id);
  // Whether a group has a second account that is on, as rotation.moving_groups says it.
  const canMove = () => [...groups(), looseOf(data)].some((group) => group && KINDS.some((kind) => listOf(group[kind]).filter((id) => accountOf(kind, id)?.enabled).length > 1));
  const errorFor = (key) => (problem?.key === key ? el("div", { class: "inline-error", role: "alert", text: problem.text }) : null);

  const act = (text, key, onclick, { primary = false, label = null } = {}) => el("button", { class: `btn btn-small${primary ? " btn-primary" : ""}`, type: "button", text,
    "aria-label": label, "data-key": key, disabled: saving > 0, onclick });

  /** The same for an account of another computer, where the window opens and a person has to be. */
  function signinAfar(kind, account) {
    const key = `${kind}:${account.id}`;
    const there = account.device.name;
    if (isWaiting(account)) {
      return [el("p", { text: `A sign-in window is open on ${there}. Sign in there.` }),
        can(account, "signin_cancel") && el("div", { class: "toolbar" }, act("Cancel", `${key}:cancel`, () => stopSignIn(kind, account), { label: `Cancel the sign-in to ${nameOf(account.id)}` }))];
    }
    const [words] = accountState(account);
    if (words === "Chrome not running") return el("p", { text: `Its Chrome opens by itself on ${there} when a request needs it.` });
    if (words !== "needs sign-in" && words !== "sign-in not confirmed") return null;
    const why = account.signin?.state === "failed" ? `On ${there}: ${failureText(kind, { ...account, signin: { ...account.signin, message: null, asked_by: there } })[0]} ` : "";
    if (!can(account, "signin")) return el("p", { text: `${why}${kind === "code" ? `Log in to Qwen Code on ${there}: Overview → Log in to Qwen Code.` : `Sign in to Qwen on ${there}.`}` });
    return [el("p", { text: `${why}The sign-in window opens on ${there}, so somebody has to be there.` }),
      el("div", { class: "toolbar" }, act(`Sign in on ${there}`, `${key}:start`, () => signIn(kind, account), { primary: true, label: `Sign in to ${nameOf(account.id)} on ${there}` }))];
  }

  const takesCode = (kind, account) => kind === "code" && account.enabled !== false && !isLink(account) && (!account.device || account.device.state === "online")
    && !isWaiting(account) && !["not logged in", "needs sign-in", "sign-in not confirmed"].includes(accountState(account)[0]);
  /** A Qwen Code account with nothing in its way but that Qwen Code is off on this computer, as it is at first. */
  const isIdle = (kind, account) => codeMode === "off" && takesCode(kind, account);

  function idlePart(kind, account) {
    const key = `${kind}:${account.id}:mode`;
    const [name, means] = MODES.prefer;
    return el("div", { class: "account-join" }, el("p", { text: "Qwen Code is off on this computer, so this account is not used yet." }),
      (account.device ? can(account, "toggle") : byButton() && !untrusted()) && [
        el("p", { text: `This button sets “${name}”: ${means[0].toLowerCase()}${means.slice(1)} You can choose something else in Overview.` }),
        el("div", { class: "toolbar" }, act("Switch it on", key, () => switchCodeOn(key), { primary: Boolean(account.device), label: `Switch Qwen Code on, to use ${nameOf(account.id)}` }))],
      errorFor(key));
  }

  /** When a linked Qwen Code account is used, or nothing where something else on its card says why it is not. */
  function codeUse(account) {
    const listed = account.group || listOf(data.loose?.code).includes(account.id);
    if (!takesCode("code", account) || codeMode === "off" || !listed) return "";
    return `${CODE_USE[codeMode]?.(typeof account.weekly_left_pct === "number") ?? "When it is used is set in Overview, under Qwen Code."} `;
  }

  /** What an account of another computer needs, and where: one sentence and at most one thing to press first. */
  function afarPart(kind, account) {
    const { name, state, number, seen, note } = account.device;
    const key = `${kind}:${account.id}`;
    const sentence = note ?? AWAY[state]?.(name);
    if (state === "confirm") return [sameQuestion(account.device, (same) => confirmLink(kind, account, same), { key, off: saving > 0 }),
      can(account, "cancel") && el("p", {}, el("button", { class: "btn-link", type: "button", text: "Cancel the link", "aria-label": `Cancel the link with ${name}`, "data-key": `${key}:cancel`, disabled: saving > 0, onclick: () => dropLink(kind, account) })), errorFor(key)];
    if (state !== "online") {
      const buttons = [can(account, "ask_again") && act("Ask again", `${key}:again`, () => askAgain(kind, account), { primary: true, label: `Ask ${name} again` }),
        can(account, "cancel") && act("Cancel the link", `${key}:cancel`, () => dropLink(kind, account), { label: `Cancel the link with ${name}` }),
        isLink(account) && can(account, "remove") && act("Remove", `${key}:remove`, () => dropLink(kind, account), { label: `Remove ${account.label ?? name}` })].filter(Boolean);
      return [el("p", { class: "account-away", text: sentence ?? `${name} cannot be used now.` }),
        state === "waiting" && number && el("div", { class: "link-same" }, numberNode(number), el("p", { text: `Neura asks at the top of its page on ${name}. Check that it shows this number.` })),
        state === "offline" && seen && el("p", { text: `Last seen ${clockText(seen)}.` }),
        buttons.length > 0 && el("div", { class: "toolbar" }, buttons)];
    }
    const shares = rowsOf(account.estimate).map((item) => [item.model, shareOf(item)]).filter(([, share]) => share);
    return [arrived.has(account.id) && el("p", { class: "signin-ok" }, icon("check", { size: 16 }), "Added."),
      note && el("p", { class: "account-away", text: note }),
      limitsOf(account).some((limit) => limit.kind === "captcha") && el("p", { class: "account-away", text: `A captcha waits on ${name}. Solve it there, or on your phone from ${name}'s own address.` }),
      account.enabled !== false && signinAfar(kind, account),
      isIdle(kind, account) ? idlePart(kind, account) : arrived.has(account.id) ? standPart(kind, account) : joinPart(kind, account),
      shares.length > 0 && el("p", { class: "inline-note", text: `Chat limit used, estimated there from what Neura sent: ${shares.map(([model, share]) => `${model} ${share.words}`).join(", ")}.` }),
      el("p", { class: "inline-note", text: kind === "code" ? `${codeUse(account)}Its login stays on ${name}.`
        : `Its login and its chats stay on ${name}. Projects with files are not sent to it.` })];
  }

  /** The sign-in of an account: its steps, why it failed, or the button that starts it. The same on its card and in the dialog. */
  function signinPart(kind, account) {
    const key = `${kind}:${account.id}`;
    const name = account.label ?? account.id;
    const start = (text, more) => act(text, `${key}:start`, () => signIn(kind, account), { label: `${text}: ${name}`, ...more });
    const twin = kind === "code" && account.linked_browser && !account.default ? nameOf(account.linked_browser) : null;
    const asked = account.signin && askedText(account) && el("p", { class: "signin-asked", text: askedText(account) });
    if (isWaiting(account)) {
      return el("div", { class: "code-login" }, asked, signinSteps(kind, account, twin),
        el("div", { class: "toolbar" },
          account.signin.state === "waiting" && (kind === "browser" || twin) ? start(kind === "browser" ? "Show that window" : "Show the page again") : null,
          act("Cancel", `${key}:cancel`, () => stopSignIn(kind, account), { label: `Cancel the sign-in to ${name}` })));
    }
    if (account.enabled === false) return null;
    const [words] = accountState(account);
    if (account.signin?.state === "failed" && words !== "ready") {
      const [what, next] = failureText(kind, account);
      return el("div", { class: "code-login is-bad" }, asked, el("strong", { text: what }), el("p", { text: next }),
        el("div", { class: "toolbar" }, start("Try again", { primary: true })));
    }
    const ask = (text, button) => [el("p", { text }), el("div", { class: "toolbar" }, button)];
    if (words === "needs sign-in") {
      return ask(kind === "code" ? "It is not logged in to Qwen Code." : "It is used again once you are signed in to Qwen in its Chrome.", start("Sign in", { primary: true }));
    }
    if (words === "not logged in") return ask("Only needed to use Qwen Code through Neura.", start("Log in to Qwen Code"));
    if (words === "sign-in not confirmed") return ask("You can also check it now.", start("Open its Chrome and check"));
    if (words === "Chrome not running") return ask("It opens by itself when a request needs it.", start("Open Chrome"));
    if (account.signin?.state === "confirmed") {
      return [el("p", { class: "signin-ok" }, icon("check", { size: 16 }), kind === "code" ? "Logged in to Qwen Code." : "Signed in. Leave its Chrome window open: Neura works through it."),
        account.signin.message ? el("p", { text: account.signin.message }) : null];
    }
    return null;
  }

  /** Whom the accounts of a group stand in for, seen from a further one. */
  function others(group, id = null, kind = "browser") {
    const rest = listOf(group?.[kind]).filter((other) => other !== id);
    return !group ? DEFAULT : rest.length === 1 ? nameOf(rest[0]) : group.name ? `another account of group ${group.name}` : "another account";
  }

  /** For an account that no group uses yet: the one step that is left. */
  function joinPart(kind, account) {
    if (account.default || account.group || listOf(data.loose?.[kind]).includes(account.id) || account.enabled === false || accountState(account)[0] === "needs sign-in") return null;
    if (account.device && !can(account, "toggle")) return null; // somebody who may only look
    const key = `${kind}:${account.id}`;
    return el("div", { class: "account-join" },
      el("p", { text: `Let it take over when ${others(homeGroup(groups()))} meets a limit? Until then only requests that name it use it. ${TERMS}` }),
      el("div", { class: "toolbar" }, act("Let it take over", `${key}:join`, () => direct(key, `${key}:join`, () => takeOver(account),
        () => `${nameOf(account.id)} is in group ${accountOf(kind, account.id)?.group}.`), { label: `Let ${nameOf(account.id)} take over at a limit` })));
  }

  function todo(kind, account) {
    if (account.device) return afarPart(kind, account);
    const [words] = accountState(account);
    if (untrusted()) return words === "needs sign-in" ? [el("p", { text: "Sign in from the computer where Neura runs." })] : null;
    if (byButton()) {
      const parts = [signinPart(kind, account), kind === "browser" && !isWaiting(account) ? joinPart(kind, account) : null, isIdle(kind, account) ? idlePart(kind, account) : null].filter(Boolean);
      return parts.length ? parts : null;
    }
    if (words === "needs sign-in") {
      return [el("p", { text: "Sign in from a terminal:" }),
        command(account.default ? "neura warmup" : `neura accounts login ${account.id}`)];
    }
    if (words === "not logged in") return [el("p", { text: "Only needed to use Qwen Code through Neura:" }), command("neura code login")];
    if (words === "Chrome not running") {
      return [el("p", { text: "To open it from a terminal:" }),
        command(account.default ? "neura warmup" : `neura accounts login ${account.id}`)];
    }
    return null;
  }

  function accountCard(kind, account) {
    const key = `${kind}:${account.id}`;
    const name = account.label ?? account.id;
    const isDefault = Boolean(account.default);
    const { device } = account;
    const may = (action) => (device ? can(account, action) && !isLink(account) : !isDefault);
    const enabled = !may("toggle") ? null : toggle(`Use ${name}`, account.enabled !== false, () => switchAccount(kind, account, enabled.checked), { "data-key": `${key}:on`, disabled: saving > 0 });
    const facts = [
      account.group ? `Group ${account.group}` : groups().length && !(device && isLink(account)) ? "In no group" : null,
      isDefault && !alone() ? "Your first login, always on" : null,
      kind === "code" && !isDefault && !device ? loginText(account) : null,
      typeof account.weekly_left_pct === "number" ? `Weekly Agent limit: ${Math.round(account.weekly_left_pct)}% left, as Qwen reports it` : kind === "code" && device?.state === "online" ? "Weekly Agent limit: not known" : null,
    ];
    const limits = limitsOf(account);
    const steps = todo(kind, account);
    const doubt = problemText(account);
    const error = errorFor(key);
    return el("article", { class: `server${account.enabled === false ? " is-disabled" : ""}`, tabindex: "-1", "aria-label": `Account ${name}`, "data-card": key },
      el("div", { class: "server-head" },
        el("div", { class: "server-title" }, el("h4", { class: "server-name", text: name }), badge(...accountState(account)),
          device && el("span", { class: "badge badge-outline device-badge" }, icon("monitor", { size: 12 }), el("span", { class: "visually-hidden", text: "on the computer " }), el("bdi", { text: device.name }))),
        isDefault || device && !["toggle", "rename", "remove"].some(may) ? null : el("div", { class: "server-side" },
          enabled && el("label", { class: "check" }, enabled, el("span", { class: "small", text: account.enabled === false ? "Off" : "On" })),
          !device && accountState(account)[0] === "not checked yet" ? el("button", { class: "btn btn-small", type: "button", text: "Sign in", "aria-label": `Sign in to ${name}`, "data-key": `${key}:start`, disabled: saving > 0,
            onclick: () => (byButton() ? signIn(kind, account) : openLogin(account)) }) : null,
          may("rename") && el("button", { class: "btn btn-small", type: "button", text: "Rename", "aria-label": `Rename ${name}`, "data-key": `${key}:rename`, onclick: () => openRename(kind, account) }),
          may("remove") && el("button", { class: "btn btn-small", type: "button", text: "Remove", "aria-label": `Remove ${name}`, "data-key": `${key}:remove`, onclick: () => (device ? openRemoveAfar : byButton() ? openRemove : openRemoveCommands)(kind, account) })),
        el("div", { class: "server-meta" }, facts.map((fact) => fact && el("span", { text: fact })),
          isDefault || device ? null : el("span", { class: "mono", text: account.id }))),
      limits.length || doubt || steps || error ? el("div", { class: "server-body account-body" },
        doubt && el("p", { text: doubt[0].toUpperCase() + doubt.slice(1) }),
        limitList(account), steps, device?.state === "confirm" ? null : error) : null);
  }

  function limitList(account) {
    const limits = limitsOf(account).filter((limit) => !(account.device && limit.kind === "captcha")); // said with where it waits
    return limits.length ? el("ul", { class: "account-limits" }, limits.map((limit) => el("li", {}, liveText((now) => limitText(limit, now))))) : null;
  }

  function accountColumn(kind, title, list) {
    return el("section", { "aria-label": title }, el("h3", { class: "account-heading", text: title }),
      list.length ? el("div", { class: "servers" }, list.map((account) => accountCard(kind, account))) : el("p", { class: "muted small", text: "None reported." }),
      kind === "code" && byButton() && !data.error ? codeOffers() : null);
  }

  /** Qwen Code for the browser accounts that have none yet. */
  function codeOffers() {
    const free = all("browser").filter((account) => !account.default && !account.device && account.enabled !== false && !isWaiting(account) && accountState(account)[0] !== "needs sign-in" && !twinOf(account));
    return free.length ? el("div", { class: "toolbar account-after" }, free.map((account) => act(`Use Qwen Code with ${nameOf(account.id)}`, `browser:${account.id}:code`, () => addCode(account, `browser:${account.id}:code`)))) : null;
  }

  function orderList(group, kind) {
    const list = listOf(group[kind]);
    if (!list.length) return el("div", {}, el("h5", { class: "subhead", text: ORDER_TITLE[kind] }), none("no account"));
    return el("div", {}, el("h5", { class: "subhead", text: ORDER_TITLE[kind] }), el("ol", { class: "order-list" }, list.map((id, index) => {
      const account = accountOf(kind, id);
      const name = nameOf(id);
      const button = (step, word, iconName, off) => el("button", { class: "icon-btn icon-btn-sm", type: "button", disabled: off || saving > 0, "data-key": `${group.name}:${kind}:${id}:${word}`,
        "aria-label": `Move ${name} ${word}`, title: `Move ${word}`, onclick: () => reorder(group, kind, index, step) }, icon(iconName, { size: 16 }));
      return el("li", {}, el("span", { class: "order-n num", "aria-hidden": "true", text: index + 1 }), el("span", { class: "order-name", text: name }),
        account ? badge(...accountState(account)) : badge("removed", "outline"),
        list.length > 1 ? el("span", { class: "order-move" }, button(-1, "up", "up", index === 0), button(1, "down", "down", index === list.length - 1)) : null);
    })));
  }

  function looseCard() {
    const loose = looseOf(data);
    const kinds = KINDS.filter((kind) => loose?.[kind].some((id) => accountOf(kind, id)?.device));
    if (!kinds.length) return null;
    const taker = groups().find((group) => group.other_projects);
    return el("article", { class: "server", tabindex: "-1", "aria-label": "Requests in no group", "data-card": "group:" },
      el("div", { class: "server-head" }, el("div", { class: "server-title" }, el("h4", { class: "server-name", text: "Requests in no group" }))),
      el("div", { class: "server-body" }, errorFor("group:"),
        taker ? el("p", { class: "inline-note", text: `Group ${taker.name} takes every request that is in no other group, so nothing comes here now.` }) : null,
        el("div", { class: "group-orders" }, kinds.map((kind) => orderList(loose, kind)))));
  }

  function groupCard(group) {
    const key = `group:${group.name}`;
    const names = listOf(group.projects);
    return el("article", { class: "server", tabindex: "-1", "aria-label": `Group ${group.name}`, "data-card": key },
      el("div", { class: "server-head" },
        el("div", { class: "server-title" }, el("h4", { class: "server-name", text: group.name })),
        el("div", { class: "server-side" },
          el("button", { class: "btn btn-small", type: "button", text: "Edit", "aria-label": `Edit group ${group.name}`, "data-key": `${key}:edit`, onclick: () => openGroup(group) }),
          el("button", { class: "btn btn-small btn-danger", type: "button", text: "Delete", "aria-label": `Delete group ${group.name}`, "data-key": `${key}:delete`, onclick: () => openDelete(group) }))),
      el("div", { class: "server-body" },
        errorFor(key),
        el("div", { class: "group-orders" }, KINDS.map((kind) => orderList(group, kind))),
        el("h5", { class: "subhead", text: "Projects" }),
        names.length || group.other_projects
          ? el("div", { class: "chips" }, names.map((name) => badge(name, "outline")),
            group.other_projects ? badge("every project in no other group", "accent") : null)
          : none("No project uses this group yet.")));
  }

  function captchaText(way) {
    if (way !== "wait") return CAPTCHA[way];
    const seconds = swap.value(CAPTCHA_WAIT); // null until the settings are read
    const time = seconds === null ? "3 minutes, or as set" : seconds === "180" ? "3 minutes" : `${seconds} seconds`;
    return `On a captcha a turn waits for you, up to ${time}, then moves.${seconds === "180" ? "" : " One that no other account can take waits 3 minutes."}`;
  }

  function rotationLine() {
    const rules = data.rotation;
    if (!rules || typeof rules !== "object") return null;
    const events = listOf(rules.events).map(eventText);
    const words = !rules.on ? "A turn that meets a limit fails there, even when another account of its group is free."
      : !canMove() ? "No group has a second account that is on, so no turn moves."
      : [`A turn goes to the next account of its group at: ${events.join(", ") || "nothing yet"}.`, captchaText(rules.captcha),
        rules.order === "least_used" ? "New conversations start on the least used account." : null,
        rules.return ? "A conversation goes back to the group's first account once that works again." : null,
        "Using several accounts to get past limits may break Qwen's terms."].filter(Boolean).join(" ");
    return el("div", { class: "rotation-line card" },
      el("label", { class: "check rotation-head" }, toggle("Moving at a limit", Boolean(rules.on), (event) => setMoving(event.target.checked), { "data-key": "rotate", disabled: saving > 0 }),
        el("strong", { text: "Moving at a limit" }), rules.on ? badge("on", "ok") : badge("off", "outline")),
      el("p", { text: words }),
      openSettings ? el("button", { class: "btn-link", type: "button", text: "When it moves", "data-key": "settings", onclick: () => openSettings(ROTATE) }) : null,
      errorFor("rotate"));
  }

  function solo() {
    if (byButton()) {
      inline ??= addParts({ dialog: panel, setBusy() {}, close() {} });
      if (visible) inline.find.start();
      return el("section", { class: "card section", "aria-labelledby": "second-account" },
        el("h3", { id: "second-account", text: "Add a second account" }),
        el("p", { class: "lead", text: "One account is all you need. With a second one you can keep projects apart, or let it take over when the other meets a limit." }),
        el("div", { class: "account-add" }, inline.node));
    }
    return el("section", { class: "card section", "aria-labelledby": "second-account" },
      el("h3", { id: "second-account", text: "One account is all you need" }),
      el("p", { class: "lead", text: "Everything runs on it, and nothing here needs setting up. With a second Qwen account you can keep projects apart, or let one account take over when the other meets a limit." }),
      el("p", { class: "callout", role: "note", text: TERMS }),
      el("h4", { class: "account-heading", text: "Add a second account from a terminal" }),
      steps.node,
      el("p", { class: "muted small account-after", text: "It then shows up here, and you can put both accounts in a group." }));
  }
  const steps = addSteps(); // once: a poll must not clear what is typed
  let inline = null; // the same for the form

  function moveItem(entry) {
    const what = entry.project ?? projects.get(entry.request_id) ?? entry.model ?? "A turn";
    return el("li", {},
      el("time", { class: "num muted", datetime: entry.time ?? "", title: fmtFull(entry.time), text: clockText(entry.time) || "time unknown" }),
      el("span", {}, el("strong", { text: what }), ` moved from ${nameOf(entry.from)} to ${nameOf(entry.to)}: ${eventText(entry.reason ?? entry.event)}`,
        entry.note ? el("span", { class: "cell-sub", text: noteText(entry.note) }) : null));
  }

  function heading() {
    if (data.error && !data.configured) {
      // Not about the file: this caller may not see the added accounts.
      return [el("div", { class: "callout", role: "note", text: `${String(data.error).charAt(0).toUpperCase()}${String(data.error).slice(1)}` })];
    }
    if (data.error) {
      return [el("div", { class: "state state-error", role: "alert" },
        el("div", { class: "state-title" }, icon("alert", { size: 16 }), " accounts.json cannot be used"),
        el("div", { class: "state-text", text: data.error }),
        el("div", { class: "state-text", text: "Fix the file, or delete it and restart Neura to go on without added accounts. Nothing can be changed here until then." }))];
    }
    return [data.devices_error && el("div", { class: "callout", role: "note", text: data.devices_error }), alone() ? null : rotationLine()];
  }

  function sections() {
    if (data.error) return [];
    const moves = rowsOf(data.moves);
    add.hidden = alone() && !linking();
    const terminal = byButton() ? el("p", { class: "muted small section" }, "If you prefer a terminal, ", el("code", { text: "neura accounts --help" }), " lists the same as commands.") : null;
    const recent = moves.length || !alone() ? el("section", { class: "section", "aria-labelledby": "account-moves" },
      el("h3", { id: "account-moves", text: "Recent moves" }),
      moves.length ? el("ul", { class: "move-list card" }, moves.map(moveItem)) : el("p", { class: "muted small", text: "None since Neura started." })) : null;
    // While a link waits, its card is the one thing to look at.
    if (alone()) return [linking() ? null : solo(), recent, terminal];
    const loose = looseCard();
    return [el("section", { class: "section", "aria-labelledby": "account-groups" },
        el("div", { class: "section-head" }, el("h3", { id: "account-groups", text: "Groups" }), el("span", { class: "spacer" }),
          el("button", { class: "btn btn-small btn-primary", type: "button", text: "New group", "data-key": "new-group", onclick: () => openGroup(null) })),
        el("p", { class: "lead small", text: "What a project sends goes only to the accounts of its group, the first one first." }),
        groups().length || loose ? el("div", { class: "servers" }, loose, groups().map(groupCard))
          : el("div", { class: "state" }, el("div", { class: "state-title", text: "No groups yet" }),
            el("div", { class: "state-text", text: "Until you make one, an added account answers only requests that name it (X-Qwen-Account), and nothing moves to it." }))),
      recent, terminal];
  }

  function columns() {
    const code = alone() ? all("code").filter((account) => !unusedCode(account) || isWaiting(account)) : all("code");
    return el("div", { class: `account-columns${code.length ? "" : " is-single"}` },
      accountColumn("browser", "Browser accounts", all("browser")),
      code.length ? accountColumn("code", "Qwen Code accounts", code) : null);
  }

  // ---- drawing ----

  function render() {
    learn(data);
    const shape = JSON.stringify([data, problem, saving > 0, rowsOf(data.moves).map((entry) => projects.get(entry.request_id) ?? null), [...arrived], swap.value(CAPTCHA_WAIT), codeMode]);
    if (shape === drawn) return;
    drawn = shape;
    // The rows are rebuilt: the control that had the focus gets it back.
    const key = [lead, mine, rest].some((part) => part.contains(document.activeElement)) ? document.activeElement.dataset.key : null;
    add.hidden = Boolean(data.error);
    fill(lead, heading());
    swap.node.hidden = Boolean(data.error) || alone() || !data.rotation;
    fill(mine, columns());
    fill(rest, sections());
    if (key) focusOn(key);
  }

  function focusOn(key) {
    if (progress) return progress.focusOn(key);
    const node = [...content.querySelectorAll("[data-key]")].find((item) => item.dataset.key === key);
    // Gone, like Cancel once the sign-in is confirmed: its card keeps the place.
    if (!node) return [...content.querySelectorAll("[data-card]")].find((item) => key.startsWith(`${item.dataset.card}:`))?.focus({ preventScroll: true });
    if (!node.disabled) return node.focus();
    // At the end of the order one of the two buttons is off: the other one keeps the place. While a change is saved
    // every control is: then their card does.
    const other = [...node.parentElement.querySelectorAll("button")].find((button) => !button.disabled);
    (other ?? node.closest("article")).focus({ preventScroll: true });
  }

  function show(next) {
    const before = new Map(data ? KINDS.flatMap((kind) => all(kind).map((account) => [`${kind}:${account.id}`, account.signin?.state])) : []);
    data = next;
    const own = all("code").find((account) => account.default);
    if (own && "signin" in own) own.signin ??= fromCodeLogin(codeLogin);
    waits = everyone().some(underWay);
    for (const account of everyone()) if (account.device && !isLink(account) && before.size && !KINDS.some((kind) => before.has(`${kind}:${account.id}`))) arrived.add(account.id);
    if (!asked && everyone().some((account) => account.device)) {
      asked = true;
      swap.load(); // the order in words depends on two settings
    }
    nodes.learn(next);
    render();
    progress?.draw();
    state.hide();
    content.hidden = false;
    setText(updated, `Updated ${fmtTime(new Date())}`);
    for (const kind of KINDS) {
      for (const account of all(kind)) {
        const at = account.signin?.state;
        // One that was asked for here was said by its button.
        const news = ["confirmed", "failed"].includes(at) || isWaiting(account) && account.signin.asked_by && !isWaiting({ signin: { state: before.get(`${kind}:${account.id}`) } });
        if (news && before.has(`${kind}:${account.id}`) && before.get(`${kind}:${account.id}`) !== at) setText(message, account.device ? afarText(account) : stateText(kind, account));
        if (arrived.has(account.id) && !before.has(`${kind}:${account.id}`)) setText(message, `${account.device.name} is added.`);
      }
    }
    continueWithCode();
  }

  let asked = false; // whether the settings were read for the order in words

  /** How a sign-in on another computer stands, for a screen reader. */
  function afarText(account) {
    const there = account.device.name;
    if (isWaiting(account)) return `A sign-in window is open on ${there}.`;
    return account.signin?.state === "confirmed" ? `${nameOf(account.id)} is signed in.` : `The sign-in on ${there} did not work.`;
  }

  function redraw() {
    nodes.redraw();
    if (data && !saving && !document.querySelector("dialog[open]")) render();
  }

  /** Reads which projects the moves were about; the page does not wait for it. */
  async function findProjects(moves) {
    const wanted = moves.filter((entry) => !entry.project && entry.request_id && !projects.has(entry.request_id));
    if (!wanted.length) return;
    try {
      const rows = new Map(listOf((await get("/requests?limit=200")).requests).map((req) => [req.id, req.project ?? null]));
      for (const entry of wanted) {
        if (rows.has(entry.request_id)) projects.set(entry.request_id, rows.get(entry.request_id));
        else if (!(Date.now() - Date.parse(entry.time) < MOVE_KEPT_MS)) projects.set(entry.request_id, null);
      }
      if (!saving && !document.querySelector("dialog[open]")) render();
    } catch {
      // the model is named instead
    }
  }

  /** `asked`: with the Refresh button, which also takes an old refusal away. */
  async function load({ asked = false } = {}) {
    const read = ++reads;
    const began = answered;
    // Only the newest state is drawn: neither one from before a change nor one a later read has overtaken.
    const old = () => began !== answered || read < shownRead;
    if (asked || !data) refresh.disabled = true; // not for a poll: it would take the focus off the button
    if (!data) state.loading("Loading the accounts");
    try {
      const next = await get("/accounts");
      // Whether Qwen Code is on, and the default login, which matters only while the page offers to log in.
      const own = rowsOf(next.code).find((account) => account.default && "signin" in account && account.logged_in === false);
      const route = rowsOf(next.code).some((account) => "signin" in account || account.device) ? await get("/code").catch(() => null) : null;
      const login = own ? route?.login ?? null : null;
      // A change that is on its way, or a dialog over these rows, brings its own answer.
      if (old() || saving) return;
      waits = KINDS.some((kind) => rowsOf(next[kind]).some(underWay)) || isWaiting({ signin: fromCodeLogin(login) });
      if (document.querySelector("dialog[open]") && !progress) return;
      shownRead = read;
      codeLogin = login;
      if (typeof route?.mode === "string") codeMode = route.mode;
      if (asked) problem = null;
      show(next);
      findProjects(rowsOf(next.moves));
    } catch (error) {
      if (old()) return;
      if (data) setText(updated, `Not updated: ${error.message}`);
      else if (error.status === 404) {
        state.empty("Accounts are not available yet", "The running version of Neura is older than this page. Restart it to finish the update.");
      } else state.error(error.message, () => load());
    } finally {
      refresh.disabled = false;
    }
  }

  // ---- changes ----

  /** Sends one change. Its answer is the newest state only when no other change was answered in the meantime. */
  async function send(work) {
    const began = answered;
    saving++;
    try {
      const result = await work();
      return { result, newest: began === answered };
    } finally {
      saving--;
      answered++;
    }
  }

  function tell(text) {
    notice.hidden = !text;
    setText(notice, text ?? "");
  }

  async function changed({ result, newest }, text) {
    problem = null;
    tell(result.notice);
    if (newest) show(result);
    else await load();
    setText(message, typeof text === "function" ? text() : text);
    if (waits) polling.now();
  }

  /** A change made on a card itself: `work` gives the new body; a refusal is shown on the card `key`. */
  async function direct(key, focusKey, work, text, failed = "Not saved") {
    if (saving) return;
    problem = null;
    setText(message, "Saving");
    const sent = send(work);
    render();
    progress?.draw();
    try {
      await changed(await sent, text);
    } catch (error) {
      problem = { key, text: `${failed}: ${error.message}` };
      setText(message, "");
      render();
      progress?.draw();
    }
    if (focusKey) focusOn(focusKey);
  }

  /** The group as the server has it now. A PUT replaces the whole group, so one changed elsewhere is not overwritten. */
  async function unchanged(group) {
    const fresh = await get("/accounts");
    const now = group.name ? rowsOf(fresh.groups).find((item) => item.name === group.name) : looseOf(fresh);
    if (!now || JSON.stringify(groupBody(now)) !== JSON.stringify(groupBody(group))) {
      throw new Error("the group was changed somewhere else in the meantime. Use Refresh and try again.");
    }
    return groupBody(now);
  }

  function switchAccount(kind, account, enabled) {
    direct(`${kind}:${account.id}`, `${kind}:${account.id}:on`, () => patch(`/accounts/${seg(account.id)}`, { enabled }),
      enabled ? `${nameOf(account.id)} is on.` : `${nameOf(account.id)} is off${account.device ? " on this computer" : ""}: it refuses requests${account.group ? ", and its group uses the next account" : ""}.`);
  }

  function reorder(group, kind, index, step) {
    const list = listOf(group[kind]);
    const [id, other] = [list[index], list[index + step]];
    const where = group.name || "requests in no group";
    direct(`group:${group.name}`, `${group.name}:${kind}:${id}:${step < 0 ? "up" : "down"}`, async () => {
      const body = await unchanged(group);
      const [from, to] = [body[kind].indexOf(id), body[kind].indexOf(other)];
      body[kind].splice(to, 0, ...body[kind].splice(from, 1));
      return group.name ? put(`/accounts/groups/${seg(group.name)}`, body) : put("/accounts/loose", { browser: body.browser, code: body.code });
    }, `${nameOf(id)} is now number ${index + step + 1} of ${list.length} in ${where}.`);
  }

  function setMoving(on) {
    direct("rotate", "rotate", async () => {
      const saved = await post("/settings", { key: ROTATE, value: on ? "true" : "false" });
      if (saved.applied === false) throw new Error(saved.note ?? "Neura did not apply it.");
      return get("/accounts");
    }, on ? "A turn now moves at a limit." : "Nothing moves at a limit any more.");
  }

  /** As Save in the Qwen Code card of the Overview. */
  function switchCodeOn(key) {
    direct(key, key, async () => {
      const saved = await post("/settings", { key: CODE_MODE, value: "prefer" });
      if (saved.applied === false) throw new Error(String(saved.note ?? "Neura did not apply it.").replace(/^note: /, ""));
      codeMode = "prefer";
      codeChanged();
      return get("/accounts").catch(() => data);
    }, "Qwen Code is on. It goes first from the next turn on.", "Not switched on");
  }

  // ---- signing in ----

  /** Opens the account's Chrome, or its approval page, and has the server wait; pressed again it brings that window back. */
  function signIn(kind, account) {
    const key = `${kind}:${account.id}`;
    const work = kind === "code" && account.default ? () => codeFlow("/code/login") : () => post(`/accounts/${seg(account.id)}/login`);
    direct(key, `${key}:cancel`, work, () => (account.device ? afarText : stateText.bind(null, kind))(accountOf(kind, account.id) ?? account), "Not started");
  }

  function stopSignIn(kind, account) {
    const key = `${kind}:${account.id}`;
    const work = kind === "code" && account.default ? () => codeFlow("/code/login/cancel") : () => post(`/accounts/${seg(account.id)}/login/cancel`);
    direct(key, `${key}:start`, work, () => (account.device ? `The sign-in on ${account.device.name} is cancelled.` : stateText(kind, accountOf(kind, account.id) ?? account)), "Not cancelled");
  }

  // ---- a link with another computer ----

  function confirmLink(kind, account, same) {
    const key = `${kind}:${account.id}`;
    direct(key, key, async () => {
      const body = await link.sameAnswer(account.id, same);
      link.load(); // the question on the other tabs is answered too
      return body;
    }, () => (same ? `${account.device.name} is among your accounts now.` : "Not linked. Nothing was sent or shared."));
  }

  function askAgain(kind, account) {
    const key = `${kind}:${account.id}`;
    direct(key, `${key}:cancel`, () => post(`/link/${seg(account.id)}/again`, {}, { timeout: REMOVE_MS }), `Asked ${account.device.name} again.`, "Not asked");
  }

  function dropLink(kind, account) {
    const key = `${kind}:${account.id}`;
    direct(key, "add", () => del(`/link/${seg(account.id)}`), `Removed ${account.label ?? account.device.name}.`, "Not removed");
  }

  async function codeFlow(path) {
    codeLogin = await post(path);
    return get("/accounts");
  }

  /** Puts a browser account, and its Qwen Code account, last in homeGroup; the server makes one if there is none. */
  async function takeOver(account) {
    const body = await patch(`/accounts/${seg(account.id)}`, { take_over: true });
    const code = account.device ? null : twinOf(account);
    return code && !code.group ? patch(`/accounts/${seg(code.id)}`, { take_over: true }) : body;
  }

  /** Adds an account and puts it in its group (`group`: a name, "" for homeGroup, null for none). That is safe before
   *  the sign-in: until Qwen confirmed it, nothing is sent there. So a page closed meanwhile leaves nothing undone. */
  async function create(fields, group) {
    const made = await post("/accounts", { ...fields, take_over: group === "" });
    if (!group) return made;
    try {
      const own = rowsOf(made.groups).find((item) => item.name === group);
      if (!own) throw new Error(`there is no group ${group} any more.`);
      const body = groupBody(own);
      body[fields.kind].push(made.added);
      return { ...await put(`/accounts/groups/${seg(group)}`, body), added: made.added };
    } catch (error) {
      return { ...made, notice: `${fields.label} is added, but is in no group yet: ${error.message}` };
    }
  }

  function addCode(account, focusKey = null) {
    const key = `browser:${account.id}`;
    const label = freeName(`${nameOf(account.id).slice(0, 32)}-code`, everyone().map((other) => other.label));
    direct(key, focusKey, () => create({ kind: "code", label, browser: account.id }, account.group ? "" : null),
      () => stateText("code", twinOf(account) ?? account), "Qwen Code was not added");
  }

  /** Qwen Code was chosen with a new account: it can only follow once somebody is signed in to approve it. */
  function continueWithCode() {
    for (const id of wantsCode) {
      const account = accountOf("browser", id);
      if (account && !twinOf(account) && !signedIn(account)) continue;
      if (saving) return;
      wantsCode.delete(id);
      if (account && !twinOf(account)) addCode(account);
    }
  }

  /** The buttons of a dialog that saves: `work` gives the new body, `refused(error)` shows why not and returns the node
   *  that then gets the focus. `busy`: the button's words meanwhile. `after(body)`: once it is shown. */
  function saver(dlg, label, { work, refused, text, danger = false, busy = label, after = null }) {
    const cancel = el("button", { class: "btn", type: "button", text: "Cancel", onclick: () => dlg.close() });
    const save = el("button", { class: `btn btn-primary${danger ? " btn-danger" : ""}`, type: "button", text: label, onclick: submit });
    async function submit() {
      if (save.disabled) return;
      const request = work();
      if (!request) return;
      save.disabled = cancel.disabled = true;
      dlg.setBusy(true);
      setText(save, busy);
      dlg.dialog.focus(); // the button that had it is off now
      try {
        const sent = await send(request);
        dlg.setBusy(false);
        dlg.close();
        await changed(sent, text());
        if (after) after(sent.result);
        else if (document.activeElement === document.body) focusOn("new-group"); // the button that opened it is gone
        if (document.activeElement === document.body) (add.hidden ? refresh : add).focus(); // and that one too
      } catch (error) {
        save.disabled = cancel.disabled = false;
        setText(save, label);
        dlg.setBusy(false);
        refused(error).focus();
      }
    }
    return { cancel, save, submit };
  }

  /** Why a dialog's change was refused; `say` returns the line, which can take the focus. */
  function alertLine() {
    const node = el("div", { class: "inline-error", role: "alert", tabindex: "-1" });
    return { node, say(text) {
      setText(node, text);
      return node;
    } };
  }

  function onEnter(input, submit) {
    input.addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      event.preventDefault();
      submit();
    });
  }

  // ---- dialogs ----

  /** The form for a new account; `dlg`: the dialog around it, or what stands for one when it is on the page itself. */
  function addForm(dlg) {
    const name = el("input", { class: "input", autocomplete: "off", spellcheck: "false", value: freeName("spare", everyone().map((account) => account.label)), "data-key": "new-name" });
    const fName = field("Name", name, "Only for you, to tell your accounts apart.");
    const option = (box, title, hint) => el("div", { class: "field" }, el("label", { class: "check account-check" }, box, el("span", {}, title, el("span", { class: "setting-hint", text: hint }))));
    const several = groups().length > 1;
    const home = homeGroup(groups());
    const takesOver = el("input", { type: "checkbox", checked: true, "data-key": "new-over" });
    // Groups keep projects apart: with several, the person says which one sees this account.
    const pick = el("select", { class: "select", "data-key": "new-group-of" }, groups().map((group) => el("option", { value: group.name, text: `Group ${group.name}` })), el("option", { value: "", text: "No group for now" }));
    if (several) pick.value = home?.name ?? "";
    const wants = el("input", { type: "checkbox", "data-key": "new-code" });
    const error = alertLine();
    const refuse = (text) => {
      fName.set(text);
      return name;
    };
    const chosen = () => {
      if (!several) return takesOver.checked ? "" : null;
      return pick.value === home?.name ? "" : pick.value || null;
    };
    const { cancel, save, submit } = saver(dlg, "Add and open Chrome", {
      busy: "Opening Chrome",
      work() {
        const label = name.value.trim();
        fName.set("");
        error.say("");
        if (label.toLowerCase() === DEFAULT) return void refuse("default is the name of the account you already have.").focus();
        if (!LABEL.test(label)) return void refuse(`A name has ${LABEL_RULE}`).focus();
        if (everyone().some((other) => String(other.label).toLowerCase() === label.toLowerCase())) return void refuse("Another account already has this name.").focus();
        return () => create({ kind: "browser", label }, chosen());
      },
      refused: (failure) => (failure.fields?.label ? refuse(failure.fields.label) : error.say(failure.message)),
      text: () => `Added ${name.value.trim()}.`,
      after(body) {
        inline = null; // the next one gets a name of its own
        if (wants.checked) wantsCode.add(body.added);
        openProgress(body.added);
      },
    });
    onEnter(name, submit);
    const node = el("div", {},
      el("p", { text: `You need a second Qwen login. A Chrome window of its own opens${where()}: sign in there, and that is all.` }),
      fName.node,
      several ? field("Stands in for the accounts of", pick, "The projects of that group may then use this account too, after the ones that are in it.").node
        : option(takesOver, `Let it take over when ${others(home)} meets a limit`, "Work goes on with this account until the other one is free again."),
      option(wants, "Also use Qwen Code with it", "Only if you use Qwen Code through Neura. It asks for one more approval after the sign-in."),
      el("p", { class: "callout", role: "note", text: TERMS }), error.node);
    const filled = () => JSON.stringify([name.value, takesOver.checked, pick.value, wants.checked]);
    const offered = filled();
    return { node, name, cancel, save, edited: () => filled() !== offered };
  }

  /** Both ways to a further account: one of another computer first, then a new login here. */
  function addParts(dlg) {
    const form = addForm(dlg);
    const find = link.createFinder({ send, leave: () => dlg.close(), setBusy: (busy) => dlg.setBusy(busy), async done({ result, newest }, name) {
      dlg.close();
      inline?.end();
      inline = null;
      await changed({ result, newest }, name ? `Asked ${name}.` : "Asked the other computer.");
      const added = everyone().find((account) => account.id === result.added);
      if (added && isLink(added)) return openLinking(added);
      if (added) arrived.add(added.id);
      render();
      setText(message, added ? `${nameOf(added.id)} is added.` : "");
      [...content.querySelectorAll("[data-card]")].find((item) => added && item.dataset.card.endsWith(`:${added.id}`))?.focus();
    } });
    const title = el("div", { class: "account-way" });
    // One obvious thing to press: with the other part there, that is its Link.
    const sync = () => {
      fill(title, link.data() && el("h4", { text: "New Qwen login on this computer" }));
      form.save.classList.toggle("btn-primary", !link.data());
    };
    const end = link.watch(sync);
    sync();
    return { ...form, find, end, node: el("div", { class: "account-ways" }, find.node, el("section", {}, title, form.node, el("div", { class: "toolbar" }, form.save))) };
  }

  function openAdd() {
    if (byButton()) {
      openDialog("Add an account", (dlg) => {
        const form = addParts(dlg);
        dlg.dialog.addEventListener("close", () => {
          form.find.stop();
          form.end();
        });
        form.find.start();
        return { body: form.node, actions: [form.cancel], focus: link.data() ? form.find.node : form.name };
      });
    } else openAddCommands();
  }

  /**
   * A dialog that follows what is under way, until it works. The polls go on behind it, and closing it ends nothing. `look()`: null when
   * there is nothing left to follow, else { shape, parts, said, done }. `card`: the card that gets the focus afterwards.
   */
  function openFollow(title, look, card) {
    openDialog(title, (dlg) => {
      const node = el("div", { class: "account-body" });
      const said = el("p", { class: "visually-hidden", role: "status" });
      const close = el("button", { class: "btn", type: "button", text: "Close", onclick: () => dlg.close() });
      let shape = "";

      function draw() {
        const now = look();
        if (!now) return dlg.close();
        const next = JSON.stringify([now.shape, problem, saving > 0, data.rotation, codeMode]);
        if (next === shape) return;
        shape = next;
        const key = node.contains(document.activeElement) ? document.activeElement.dataset.key : null;
        fill(node, now.parts());
        setText(said, now.said);
        setText(close, now.done ? "Done" : "Close");
        close.classList.toggle("btn-primary", now.done);
        if (key) focusOn(key);
      }

      progress = {
        draw,
        focusOn(key) {
          const found = [...node.querySelectorAll("[data-key]")].find((item) => item.dataset.key === key);
          (!found || found.disabled ? close : found).focus();
        },
      };
      dlg.dialog.addEventListener("close", () => {
        progress = null;
        [...content.querySelectorAll("[data-card]")].find((item) => item.dataset.card === card())?.focus();
      });
      draw();
      return { body: [node, said], actions: [close], focus: close };
    });
  }

  function openProgress(id) {
    if (!accountOf("browser", id)) return;
    openFollow(`Sign in to ${nameOf(id)}`, () => {
      const account = accountOf("browser", id);
      if (!account) return null;
      const code = twinOf(account);
      const ready = signedIn(account);
      return {
        shape: [account, code, wantsCode.has(id)], done: ready && !wantsCode.has(id) && !(code && isWaiting(code)),
        said: stateText(...(code?.signin ? ["code", code] : ["browser", account])),
        parts: () => [signinPart("browser", account), limitList(account),
          wantsCode.has(id) && !ready ? el("p", { text: "Qwen Code follows after this while this page is open: one approval in the same window." }) : null,
          code ? [signinPart("code", code), isIdle("code", code) && idlePart("code", code), errorFor(`code:${code.id}`)] : null,
          ready ? standPart("browser", account) : null, errorFor(`browser:${id}`)],
      };
    }, () => `browser:${id}`);
  }

  /** A new link, from the number to the account: the same steps as on its card. */
  function openLinking({ id, device: { name } }) {
    const had = new Set(everyone().map((account) => account.id));
    const made = () => KINDS.flatMap((kind) => all(kind).filter((account) => account.device?.name === name && !had.has(account.id)).map((account) => [kind, account]));
    openFollow(`Link ${name}`, () => {
      const row = accountOf("browser", id);
      const there = made();
      if (!row && !there.length) return null;
      if (!row) {
        const idle = there.filter(([kind, account]) => isIdle(kind, account));
        return { shape: there, done: !idle.length, said: `${name} is added.`, parts: () => [el("p", { class: "signin-ok" }, icon("check", { size: 16 }), `Added: ${there.filter(([, account]) => !isLink(account)).map(([, account]) => nameOf(account.id)).join(" and ") || name}.`),
          there.filter(([, account]) => !isLink(account)).slice(0, 1).map(([kind, account]) => !isIdle(kind, account) && standPart(kind, account)),
          idle.map(([kind, account]) => idlePart(kind, account)),
          there.filter(([, account]) => isLink(account)).map(([, account]) => el("p", { text: account.device.note ?? AWAY.missing(name) }))] };
      }
      const asks = row.device.state === "confirm";
      return { shape: row, done: false, said: asks ? `${name} allowed it. Does it show the same number, ${row.device.number}?` : row.device.note ?? AWAY[row.device.state]?.(name) ?? "",
        parts: () => [afarPart("browser", row), asks ? null : errorFor(`browser:${id}`), row.device.state === "waiting" && el("p", { class: "inline-note", text: "You can close this. The next question then waits on the card, and at the top of this page." })] };
    }, () => (accountOf("browser", id) ? `browser:${id}` : made().map(([kind, account]) => `${kind}:${account.id}`)[0]));
  }

  /** Whether a new account that is signed in will take over, or what is missing for that. */
  function standPart(kind, account) {
    const group = groups().find((item) => item.name === account.group) ?? [looseOf(data)].find((loose) => loose?.[kind].includes(account.id));
    if (!group) return joinPart(kind, account);
    if (!data.rotation?.on) {
      return el("div", { class: "account-join" }, el("p", { text: "Moving at a limit is switched off, so it does not take over yet." }),
        el("div", { class: "toolbar" }, act("Switch it on", "rotate-on", () => setMoving(true)), errorFor("rotate")));
    }
    // Its Qwen Code account, which came with it, can still need a press.
    const more = all("code").some((other) => isIdle("code", other) && (account.device ? other.device?.id === account.device.id : other.linked_browser === account.id));
    return listOf(group[kind]).indexOf(account.id) > 0 ? el("p", { text: `It takes over when ${others(group, account.id, kind)} meets a limit.${more ? "" : " There is nothing else to do."}` }) : null;
  }

  /** An older server: the commands. */
  function openAddCommands() {
    openDialog("Add an account", (dlg) => {
      const form = addSteps();
      return {
        body: [el("p", { class: "callout", role: "note", text: TERMS }), form.node,
          el("p", { class: "muted small", text: "It shows up here once the command has added it. Then put it in a group." })],
        actions: [el("button", { class: "btn btn-primary", type: "button", text: "Close", onclick: () => dlg.close() })],
        focus: form.focus,
      };
    });
  }

  function openLogin(account) {
    const name = account.label ?? account.id;
    openDialog(`Sign in to ${name}`, (dlg) => {
      const close = el("button", { class: "btn btn-primary", type: "button", text: "Close", onclick: () => dlg.close() });
      return {
        body: el("div", { class: "account-steps" },
          el("p", { text: "Whether it is signed in shows here after its first request. This opens its Chrome, where you can look or sign in:" }),
          command(`neura accounts login ${account.id}`)),
        actions: [close],
        focus: close,
      };
    });
  }

  /** Whether the account's Chrome is open, as far as anybody knows: `running` is null until a request used it. */
  function chromeOpen({ running, signin }) {
    if (typeof running === "boolean") return running;
    return Boolean(signin) && !["closed", "no_chrome", "refused"].includes(signin.reason);
  }

  function openRemove(kind, account) {
    const name = account.label ?? account.id;
    openDialog(`Remove ${name}`, (dlg) => {
      const input = el("input", { class: "input mono", id: "account-remove-confirm", autocomplete: "off", spellcheck: "false" });
      const error = alertLine();
      // `deletable` false: the person chose that folder or file, and it is never deleted for them.
      const choices = (kind === "code" ? [["delete_credentials", "Its Qwen Code login", account.deletable !== false]]
        : [["delete_profile", "Its Chrome profile, which is signed in to Qwen", account.deletable !== false],
          ["forget_chats", `Neura's list of its ${account.chats > 0 ? plural(account.chats, "chat") : "chats"}`, account.chats !== 0]]).filter(([, , offered]) => offered);
      const boxes = choices.map(([key]) => [key, el("input", { type: "checkbox", checked: true })]);
      const code = kind === "browser" ? twinOf(account) : null;
      const group = groups().find((item) => item.name === account.group);
      const both = code ? el("input", { type: "checkbox", checked: true }) : null;
      const does = ["forgets this account", kind === "browser" && chromeOpen(account) ? "closes its Chrome window" : null, group ? `takes it out of group ${group.name}` : null].filter(Boolean);
      const codeName = code ? nameOf(code.id) : null;
      let codeGone = false; // when the second removal is refused and tried again
      let codeSaid = null; // what the server says about the first one
      let gone = false;
      const { cancel, save, submit } = saver(dlg, "Remove account", {
        danger: true,
        busy: "Removing",
        work: () => async () => {
          if (both?.checked && !codeGone) {
            const first = await del(`/accounts/${seg(code.id)}`, { delete_credentials: code.deletable !== false }, { timeout: REMOVE_MS });
            codeGone = true;
            codeSaid = first.notice ? `${codeName}: ${first.notice}` : null;
          }
          const body = await del(`/accounts/${seg(account.id)}`, Object.fromEntries(boxes.map(([key, box]) => [key, box.checked])), { timeout: REMOVE_MS });
          gone = true;
          return { ...body, notice: [codeSaid, body.notice].filter(Boolean).join(" ") };
        },
        refused: (failure) => error.say(codeGone ? `${failure.message.replace(/[.\s]*$/, ".")} ${codeName} is removed already.` : failure.message),
        text: () => `Removed ${name}.`,
        // The card is gone and the page may be scrolled far below: the focus brings the server's words into view.
        after: () => (notice.hidden ? focusOn("new-group") : notice.focus()),
      });
      dlg.dialog.addEventListener("close", () => {
        if (gone || !codeGone) return;
        tell(codeSaid);
        load();
      });
      save.disabled = true;
      input.addEventListener("input", () => { save.disabled = input.value.trim() !== name; });
      onEnter(input, submit);
      return {
        body: el("div", { class: "account-remove" },
          el("p", { text: `Neura ${does.length > 1 ? `${does.slice(0, -1).join(", ")} and ${does.at(-1)}` : does[0]}. At Qwen nothing is deleted: the login, its chats and its projects stay on chat.qwen.ai.` }),
          group && listOf(group[kind]).length === 2 ? el("p", { text: `Group ${group.name} then has one ${kind === "code" ? "Qwen Code" : "browser"} account left, so nothing takes over at its limits.` }) : null,
          boxes.length || code ? el("div", { class: "field", role: "group", "aria-label": "Also delete on the computer" }, el("span", { class: "field-label", text: "Also delete on the computer" }),
            boxes.map(([, box], index) => el("label", { class: "check account-check" }, box, choices[index][1])),
            code ? el("label", { class: "check account-check" }, both, `Its Qwen Code account ${nameOf(code.id)}, with its login`) : null) : null,
          account.deletable === false ? el("p", { text: `Its ${kind === "code" ? "login file" : "Chrome profile folder"} is one you chose yourself, so it stays.` }) : null,
          el("div", { class: "field" }, el("label", { for: "account-remove-confirm" }, "Type ", el("strong", { class: "mono", text: name }), " to confirm"), input), error.node),
        actions: [cancel, save],
        focus: input,
      };
    });
  }

  function openRemoveAfar(kind, account) {
    const name = nameOf(account.id);
    const there = account.device.name;
    openDialog(`Remove ${name}`, (dlg) => {
      const error = alertLine();
      const { cancel, save } = saver(dlg, "Remove", {
        danger: true, busy: "Removing",
        work: () => () => del(`/accounts/${seg(account.id)}`, {}, { timeout: REMOVE_MS }),
        refused: (failure) => error.say(failure.message),
        text: () => `Removed ${name}.`,
      });
      return { body: el("div", {}, el("p", { text: `This computer stops using it. ${there} keeps its login. To take the permission back, do it on ${there}.` }), error.node), actions: [cancel, save], focus: cancel };
    });
  }

  function openRemoveCommands(kind, account) {
    const name = account.label ?? account.id;
    openDialog(`Remove ${name}`, (dlg) => {
      const close = el("button", { class: "btn btn-primary", type: "button", text: "Close", onclick: () => dlg.close() });
      const base = `neura accounts remove ${account.id}`;
      return {
        body: el("div", { class: "account-steps" },
          el("p", { text: "Removing is done from a terminal. It forgets the account and takes it out of its group; its chats stay at Qwen." }),
          command(base),
          el("p", { text: kind === "code" ? "To also sign out of Qwen Code and delete the login file:" : "To also delete its Chrome profile, which is signed in to Qwen:" }),
          command(`${base} ${kind === "code" ? "--delete-credentials" : "--delete-profile"}`)),
        actions: [close],
        focus: close,
      };
    });
  }

  function openRename(kind, account) {
    const old = account.label ?? "";
    openDialog(`Rename ${old || account.id}`, (dlg) => {
      const input = el("input", { class: "input", autocomplete: "off", spellcheck: "false", value: old });
      const f = field("Name", input, `${LABEL_RULE} ${account.device ? `Only on this computer: ${account.device.name} keeps its own name for it.` : "Clients that name the account by its old name must be changed too; its id stays."}`);
      const refuse = (text) => {
        f.set(text);
        return input;
      };
      const { cancel, save, submit } = saver(dlg, "Rename", {
        work() {
          const label = input.value.trim();
          if (!LABEL.test(label)) return void refuse(`A name has ${LABEL_RULE}`).focus();
          if (label === old) return dlg.close();
          if (KINDS.some((of) => all(of).some((other) => other.id !== account.id && String(other.label).toLowerCase() === label.toLowerCase()))) return void refuse("Another account already has this name.").focus();
          return () => patch(`/accounts/${seg(account.id)}`, { label });
        },
        refused: (error) => refuse(error.fields?.label ?? error.message),
        text: () => `Renamed ${old} to ${input.value.trim()}.`,
      });
      onEnter(input, submit);
      return { body: f.node, actions: [cancel, save], focus: input };
    });
  }

  function openDelete(group) {
    const rest = groups().find((item) => item.other_projects && item.name !== group.name);
    openDialog(`Delete group ${group.name}`, (dlg) => {
      const error = alertLine();
      const { cancel, save } = saver(dlg, "Delete group", {
        danger: true,
        work: () => () => del(`/accounts/groups/${seg(group.name)}`),
        refused: (failure) => error.say(failure.message),
        text: () => `Deleted group ${group.name}.`,
      });
      return {
        body: el("div", {},
          el("p", { text: "Its accounts and all chats stay." }),
          KINDS.some((kind) => listOf(group[kind]).some((id) => accountOf(kind, id)?.device)) ? el("p", { text: "Its accounts of other computers go on standing in for your default account." }) : null,
          !listOf(group.projects).length && !group.other_projects ? null : el("p", { text: `Its projects then use ${rest ? `group ${rest.name}` : "the default account"}, which from their next turn gets their whole history.` }),
          error.node),
        actions: [cancel, save],
        focus: cancel,
      };
    });
  }

  /** The other group an account is in, itself or through the account with the same login; those two may not be split. */
  function heldBy(kind, account, group) {
    const twin = kind === "code" ? (item) => item.id === (account.default ? DEFAULT : account.linked_browser)
      : (item) => (item.default ? DEFAULT : item.linked_browser) === account.id;
    const other = kind === "code" ? "browser" : "code";
    const twins = all(other).filter(twin).map((item) => item.id);
    return groups().find((item) => item.name !== group?.name
      && (listOf(item[kind]).includes(account.id) || listOf(item[other]).some((id) => twins.includes(id))))?.name ?? null;
  }

  function openGroup(group) {
    openDialog(group ? `Edit group ${group.name}` : "New group", (dlg) => {
      const name = el("input", { class: "input", autocomplete: "off", spellcheck: "false" });
      const fName = field("Name", name, LABEL_RULE);
      const boxes = [];
      const choices = KINDS.filter((kind) => all(kind).length).map((kind) => el("div", { class: "field", role: "group", "aria-label": kind === "code" ? "Qwen Code accounts" : "Browser accounts" },
        el("span", { class: "field-label", text: kind === "code" ? "Qwen Code accounts" : "Browser accounts" }),
        all(kind).filter((account) => !isLink(account)).map((account) => {
          const held = heldBy(kind, account, group);
          const box = el("input", { type: "checkbox", checked: listOf(group?.[kind]).includes(account.id), disabled: Boolean(held) });
          boxes.push([kind, account.id, box]);
          return el("label", { class: "check account-check" }, box, nameOf(account.id), held ? el("span", { class: "muted small", text: `in group ${held}` }) : null);
        })));
      const list = el("textarea", { class: "textarea", rows: "3", spellcheck: "false", value: listOf(group?.projects).join("\n") });
      const fProjects = field("Projects, one per line", list, "What these projects send goes only to the accounts of this group.");
      const known = el("div", { class: "chips known-projects", role: "group", "aria-label": "Add a project you have used" });
      const taker = groups().find((item) => item.other_projects && item.name !== group?.name);
      const other = el("input", { type: "checkbox", checked: Boolean(group?.other_projects), disabled: Boolean(taker) });
      const formError = alertLine();
      const typed = () => [...new Set(list.value.split(/[\n,;]/).map((line) => line.trim()).filter(Boolean))];

      get("/projects").then((found) => {
        const taken = new Set(groups().filter((item) => item.name !== group?.name).flatMap((item) => listOf(item.projects)).map((item) => item.toLowerCase()));
        const free = [...new Set([...listOf(found.entries), ...listOf(found.known)].map((item) => item.name).filter(Boolean))].filter((item) => !taken.has(item.toLowerCase()));
        const draw = () => fill(known, free.filter((item) => !typed().includes(item)).slice(0, 12).map((item) => el("button", { class: "btn btn-small", type: "button", "aria-label": `Add ${item}`,
          onclick: () => {
            list.value = [...typed(), item].join("\n");
            draw();
            list.focus();
          } }, icon("plus", { size: 13 }), item)));
        list.addEventListener("input", draw);
        draw();
      }).catch(() => {}); // the names can still be typed

      const { cancel, save, submit } = saver(dlg, group ? "Save" : "Create group", {
        work() {
          fName.set("");
          formError.say("");
          const label = group?.name ?? name.value.trim();
          if (!group && (!LABEL.test(label) || label.toLowerCase() === DEFAULT)) {
            fName.set(label.toLowerCase() === DEFAULT ? "default is taken: it names the account you started with." : `A name has ${LABEL_RULE}`);
            name.focus();
            return null;
          }
          return async () => {
            const body = group ? await unchanged(group) : await vacant(label);
            for (const kind of KINDS) {
              const chosen = boxes.filter(([of, , box]) => of === kind && box.checked).map(([, id]) => id);
              // Ids the page does not list keep their place; new ones go last.
              const listed = new Set(boxes.filter(([of]) => of === kind).map(([, id]) => id));
              body[kind] = [...body[kind].filter((id) => chosen.includes(id) || !listed.has(id)), ...chosen.filter((id) => !body[kind].includes(id))];
            }
            return put(`/accounts/groups/${seg(label)}`, { ...body, projects: typed(), other_projects: other.checked });
          };
        },
        refused: (error) => formError.say(error.fields?.name ?? error.message),
        text: () => `${group ? "Saved" : "Created"} group ${group?.name ?? name.value.trim()}.`,
      });
      onEnter(name, submit);
      return {
        body: el("div", {}, group ? null : fName.node, choices, fProjects.node, known,
          el("div", { class: "field" }, el("label", { class: "check account-check" }, other, "Also every project that is in no group, and requests without a project"),
            taker ? el("span", { class: "inline-note", text: `Group ${taker.name} already takes them.` }) : null),
          formError.node),
        actions: [cancel, save],
        focus: group ? boxes.find(([, , box]) => !box.disabled)?.[2] ?? list : name,
      };
    });
  }

  /** An empty group to fill; a PUT on a name that exists would replace that group. */
  async function vacant(label) {
    const fresh = await get("/accounts");
    if (rowsOf(fresh.groups).some((item) => String(item.name).toLowerCase() === label.toLowerCase())) throw new Error(`there is already a group ${label}.`);
    return groupBody({});
  }

  const polling = poller(load, () => (waits ? WAITING_MS : POLL_MS));
  return {
    show() {
      resumeLive(panel);
      polling.start();
      paired.show();
      nodes.show();
      link.load();
      visible = true;
      if (data && alone()) inline?.find.start();
    },
    /** Shows the sign-in of a default account, for the banner of a computer that asks for it. */
    async signIn(kind) {
      if (!data) await load();
      const account = data && accountOf(kind, DEFAULT);
      if (!account) return;
      if (isWaiting(account)) focusOn(`${kind}:${DEFAULT}:cancel`);
      else signIn(kind, account);
    },
    hide() {
      polling.stop();
      visible = false;
      inline?.find.stop();
      paired.hide();
      nodes.hide();
      pauseLive(panel);
    },
    /** What only this page knows, for the question before a reload. */
    unsaved: () => (!data ? [] // this tab was never opened
      : [alone() && inline?.edited() ? "the new account" : null, ...[...wantsCode].map((id) => `Qwen Code for ${nameOf(id)}`)].filter(Boolean)),
  };
}
