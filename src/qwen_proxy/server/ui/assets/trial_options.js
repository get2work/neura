import { el, fmtInt, setText } from "./dom.js";

const sizes = [32768, 65536];
const precision = "Compare KV cache pairs (K/V): f16/f16, q8_0/q8_0, q8_0/q4_0 and q4_0/q4_0. This can override pinned KV settings, enable flash attention and affect accuracy.";
const reuse = "Resume reuses only verified, completed trials that match exactly. Other trials run again.";

// Older peers reject unknown fields, even when set to false.
export function supportsOptions(bench, remote) {
  return !remote || Object.hasOwn(bench ?? {}, "quick_context");
}

export function trialPlan({ quick_context, tune_kv, resume }, reviewing = false) {
  const trials = quick_context ? `Screen up to 6 variants per model at ${fmtInt(quick_context)} tokens, then test the baseline and best challenger at the target or fitted window. `
    + "Screens are preliminary. If the fit is no larger than the screen, run up to 6 regular trials instead."
    : reviewing && "Test 1 to 6 eligible configurations per model.";
  return [trials, tune_kv && precision, resume && reuse].filter(Boolean);
}

export function optionSummary({ quick_context, resume, tune_kv }) {
  return `Quick screen: ${quick_context ? fmtInt(quick_context) + " tokens" : "Off"} · Resume: ${resume ? "On" : "Off"} · Tune KV: ${tune_kv ? "On" : "Off"}`;
}

export function sameTrials(choice, bench) {
  return (choice.quick_context ?? null) === (bench.quick_context ?? null) && (choice.tune_kv ?? false) === (bench.tune_kv ?? false);
}

export function createTrialOptions(changed, remote) {
  const hint = el("p", { class: "panel-sub", id: "local-options-hint", role: "status" });
  const attrs = { autocomplete: "off", onchange: changed, "aria-describedby": hint.id };
  const quick = el("select", { ...attrs, id: "local-quick_context", class: "select" }, el("option", { value: "", text: "Off" }),
    sizes.map((n) => el("option", { value: String(n), text: `${n / 1024}K` })));
  const resume = el("input", { ...attrs, type: "checkbox", id: "local-resume" });
  const tune = el("input", { ...attrs, type: "checkbox", id: "local-tune_kv" });
  const node = el("div", { class: "toolbar" }, el("label", { class: "check", for: quick.id }, "Quick screen", quick),
    el("label", { class: "check", for: resume.id, title: reuse }, resume, "Resume saved trials"),
    el("label", { class: "check", for: tune.id, title: precision }, tune, "Tune KV precision"));

  function read() {
    return { ...(quick.value && { quick_context: Number(quick.value) }), ...(resume.checked && { resume: true }), ...(tune.checked && { tune_kv: true }) };
  }
  function reset(bench) {
    quick.value = sizes.includes(bench?.quick_context) ? String(bench.quick_context) : "";
    resume.checked = bench?.resume === true;
    tune.checked = bench?.tune_kv === true;
  }
  function sync(data, blocked, target) {
    const supported = supportsOptions(data.benchmark, remote);
    const kvHold = data.engine !== "llama" ? "KV tuning requires llama.cpp."
      : data.settings.tuning?.flash_attention === "off" ? "Set Flash attention to Auto or On before tuning KV." : "";
    quick.disabled = resume.disabled = blocked || !supported;
    tune.disabled = blocked || !supported || Boolean(kvHold) && !tune.checked;
    const size = Number(quick.value);
    const error = !quick.value ? "" : !sizes.includes(size) || size >= target ? "Choose a quick screen smaller than the target, or turn it off."
      : size < data.settings.max_tokens ? "Choose a quick screen at least as large as Max output, or turn it off." : "";
    quick.setAttribute("aria-invalid", String(Boolean(error)));
    const choice = read();
    setText(hint, !supported ? "Update Neura on the host for quick screening, resume, KV tuning and MCP checks."
      : error || [kvHold, ...trialPlan(choice)].filter(Boolean).join(" "));
    hint.hidden = !hint.textContent;
    hint.className = error ? "inline-error" : "panel-sub";
    return Boolean(error || tune.checked && kvHold || !supported && Object.keys(choice).length);
  }
  return { node, hint, read, reset, sync };
}
