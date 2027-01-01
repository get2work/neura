// What state a Qwen account is in, and its limits, in words: for the accounts of this computer and of paired devices.

import { clockText, untilText } from "./limits.js";
import { isWaiting } from "./signin.js";

export const KINDS = ["browser", "code"];
export const TERMS = "Using several accounts may be against Qwen's terms, and Qwen could restrict or close any of them, the default one included. "
  + "Neura cannot tell you whether it is allowed for you.";

// Limits that stop the whole account; the others leave it usable.
const WHOLE = new Set(["chat", "captcha", "block", "code_quota", "code_rate"]);
const LIMIT = {
  __proto__: null, chat: "Chat limit reached", upload: "Daily upload limit reached", block: "Blocked by Qwen",
  code_quota: "Weekly Qwen Code limit used up", code_rate: "Qwen Code rate limit reached",
  captcha: "A captcha waits for you in its Chrome", reserve: "Qwen Code reserve reached (code/ models still work)",
};

export const listOf = (value) => (Array.isArray(value) ? value.filter((item) => item !== null && item !== undefined) : []);
export const rowsOf = (value) => listOf(value).filter((item) => typeof item === "object");
// Most people never use Qwen Code: without a login the default account for it is not a problem to solve.
export const unusedCode = (account) => Boolean(account.default) && account.logged_in === false;
export const limitsOf = (account) => (unusedCode(account) ? [] : rowsOf(account.limits));
export const wholeLimits = (account) => limitsOf(account).filter((limit) => WHOLE.has(limit.kind));

/** [words, badge kind] for an account, the state that stops it first. */
export function accountState(account) {
  if (account.enabled === false) return ["off", "outline"];
  if (isWaiting(account)) return ["waiting for your sign-in", "warn"];
  if (account.running === false) return ["Chrome not running", "outline"];
  // Until its first request nothing else says that a new account is signed in.
  const signedIn = ("logged_in" in account ? account.logged_in : account.signed_in) ?? (account.signin?.state === "confirmed" ? true : null);
  if (unusedCode(account)) return ["not logged in", "outline"];
  if (signedIn === false) return ["needs sign-in", "warn"];
  if (signedIn !== true && (account.login_problem || account.signin?.reason === "no_answer")) return ["sign-in not confirmed", "warn"];
  if (signedIn !== true && account.signin?.state === "failed") return ["needs sign-in", "warn"];
  const whole = wholeLimits(account);
  if (whole.length) {
    if (whole.every((limit) => limit.kind === "captcha")) return ["captcha waiting", "warn"];
    const ends = whole.map((limit) => Date.parse(limit.until));
    return [ends.some(Number.isNaN) ? "limited" : `limited until ${clockText(Math.max(...ends))}`, "bad"];
  }
  if (limitsOf(account).length) return ["partly limited", "warn"];
  return signedIn === true ? ["ready", "ok"] : ["not checked yet", "outline"];
}

/** "qwen4-max limit reached, back at 20:00 (3h 10m)". */
export function limitText(limit, now = Date.now()) {
  const what = limit.kind === "model" ? `${limit.model ?? "A model's"} limit reached` : LIMIT[limit.kind] ?? `Limit: ${limit.kind ?? "unknown"}`;
  const until = untilText(limit.until, now);
  if (until === null) return limit.kind === "captcha" ? what : `${what}, back time unknown`;
  return until === "now" ? `${what}, over about now` : `${what}, back at ${clockText(limit.until, now)} (${until})`;
}
