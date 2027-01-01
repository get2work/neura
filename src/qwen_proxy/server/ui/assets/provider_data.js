// A local model can have a Qwen name, but never uses the Qwen routes or their limits.
export function isLocal(id) {
  if (typeof id !== "string") return false;
  // Match providers.scope.local_model: validate a literal @project before decoding the model.
  const at = id.indexOf("@");
  if (at > 0 && /[^\p{White_Space}\x1c-\x1f]/u.test(id.slice(0, at))) {
    const name = id.slice(at + 1);
    const invalid = /^\p{White_Space}|\p{White_Space}$|[=;,@/\\?#%\x00-\x1f\x7f-\x9f]|\.\./u;
    if (name && !invalid.test(name) && [...name].length <= 150) id = id.slice(0, at);
  }
  if (id.includes("%")) {
    const decoder = new TextDecoder("utf-8", { ignoreBOM: true });
    id = id.replace(/(?:%[\da-f]{2})+/gi, (part) => {
      const bytes = Uint8Array.from(part.slice(1).split("%"), (hex) => parseInt(hex, 16));
      return decoder.decode(bytes);
    });
  }
  return /(?:^|[/\\:])[\p{White_Space}\x1c-\x1f]*local(?:$|[^a-z0-9_\u0130\u0131])/iu.test(id);
}

export function localRequest(req) {
  return req?.provider === "local" || req?.backend === "local" || isLocal(req?.model);
}

export const isFreebuff = (id) => typeof id === "string" && id.startsWith("freebuff/");

/** Which source a request went to: "qwen", "local" or "freebuff". */
export function sourceOf(req) {
  if (req?.provider === "freebuff" || req?.backend === "freebuff" || isFreebuff(req?.model)) return "freebuff";
  return localRequest(req) ? "local" : "qwen";
}

// Usage and timing shared by Providers and Requests.
export function usageKind(usage) {
  return ["measured", "estimated"].includes(usage?.kind) ? usage.kind : "unavailable";
}

// End to end, including queueing. Never divide the last token count by a different turn's duration.
export function throughput(req) {
  const out = req.tokens?.completion;
  if (req.endpoint !== "/v1/chat/completions" || !(req.status >= 200 && req.status < 300) || req.error || req.error_status
      || !Number.isFinite(out) || out < 0 || !(req.duration_ms > 0) || usageKind(req.usage) === "unavailable") return null;
  return `${+(1000 * out / req.duration_ms).toFixed(1)} tok/s (${req.usage.kind})`;
}
