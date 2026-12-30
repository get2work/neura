// A local model can have a Qwen name, but never uses the Qwen routes or their limits.
export function isLocal(id) {
  return /(?:^|[/\\:])\s*local(?:$|[^a-z0-9_])/i.test(id);
}

export function localRequest(req) {
  return req?.provider === "local" || req?.backend === "local" || isLocal(req?.model);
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
