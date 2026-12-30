# Neura local models: tuning, measurements and devices

[Connect or start a model](PROVIDERS.md#local-inference) first. Open **Local models** (`/ui#local`) on the proxy that will run it. Start with 8,192 tokens, one request at a time and a short [chat request](PROVIDERS.md#local-requests). With **Connect**, the proxy enforces request limits but you configure the engine yourself. The startup checks, runtime options and benchmarks below are for **Managed**.

## Choose a context

A conversation uses one slot. Leave room for the reply as well as the history, tool definitions, images and current input. More slots can multiply cache costs. Don't set the context to a model's advertised maximum just to handle occasional long messages.

| Number | What it tells you |
|---|---|
| Model maximum (native) | The known built-in Muse Glimmer, Qwen4 and NemoChonk layouts list **1,048,576 tokens per sequence** (1M). That's model metadata, not a tested prompt size. An unknown repository can have no known limit. The form's 16,777,216 ceiling is not a model capability. |
| Auto (estimated) | The planner estimates what fits at the selected concurrency and precision. It accounts for full and sliding attention, recurrent state, index data, weights, working buffers, vision and host reserves where known. Free memory, GPU allocation limits and other workloads matter. Unknown does not mean unlimited. |
| Requested | The saved context per slot. For llama.cpp the total pool scales with concurrency and context shifting is disabled. A known native limit still applies with memory override. |
| Effective | Check **Requested and effective settings** after launch. Only reported values are evidence. A managed runtime that cannot confirm the requested context fails verification. An external server's real capacity may be lower than your setting. |
| Verified context | An actual prompt token count from a successful retrieval trial, not the configured window. The benchmark summary can include another tested setting: check the trial's context, accelerator and concurrency before using it. No result means unmeasured. |

**Inference verified** means a short generation succeeded, not that long prompts, tools, JSON or pictures work. For normal requests the proxy estimates prompt tokens; it doesn't promise exact tokenizer accounting or detect silent loss of context. See [limits and errors](SPEC.md#local-inference).

## Profiles and runtime options

Choose a **Performance profile**, then **Preview plan**. Auto can suggest a smaller selection for a tight fit. Balanced favors moderate batches; Faster replies favors cache reuse; Higher quality favors precision; Long conversations favors context; More simultaneous chats favors batching and concurrency; Lower power use favors lighter settings. Custom keeps manual choices. Suggestions depend on the backend and available evidence. They are not measurements of speed, quality or energy use.

**Apply suggestions** changes the draft. Review it, save, then start. Managed saves remember the profile's limits, sampling, GPU layers, tuning and request timers for the selected model and runtime configuration. **Restore saved profile** loads those values into the draft, not the worker. It is different from **Restore last setup**.

In **Advanced tuning**, preview the intended engine and accelerator. Leave runtime options blank for Auto. Only llama.cpp supports manual GPU layer placement. The plan's `tuning_schema` lists valid choices and ranges. Send only those keys in `settings.tuning`; `{}` clears overrides. There is no free-form command line. Clear incompatible choices before switching engines.

- **llama.cpp:** key and value cache (`f16`, `q8_0`, `q4_0`), flash attention, GPU KV offload, generation and prompt threads, decimal CPU affinity mask, logical and physical batch, memory mapping and locking, prompt cache and continuous batching. Physical batch cannot exceed logical. Quantized values need flash attention. Lower precision can reduce accuracy. Linux has NUMA options; CUDA graphs can be disabled on CUDA. On supported GPUs choose automatic placement with a free-memory target (MiB, not a hard cap) **or** CPU placement for expert layers on suitable models. Reasoning budget needs a compatible template; `ngram-simple` speculative decoding uses prompt repetitions, not a downloaded draft model.
- **MLX:** prefix caching or 4/8-bit KV cache, not both. Qwen4 does not support quantized KV cache on MLX; leave `kv_bits` unset. Managed prefix caching does not enable disk persistence.
- **vLLM:** prefix caching, GPU memory percentage and `auto` or `fp8` KV cache. FP8 requires compatible hardware.

## Large downloads and long requests

For reproducibility you can pin a full 40-character lowercase Hugging Face commit. Otherwise the manager records the resolved revision for reuse. For llama.cpp you can specify a repository-relative `.gguf` file and, with pictures enabled, a matching vision projector precision. Check the exact repository, quant and revision before changing formats.

**Download weights** stops the managed worker, downloads and checks model files and leaves it stopped. It does not install a runtime or verify generation. Check the inventory for partial files. Retry the same selection to reuse checked files and resume eligible downloads. A complete cache under the configuration directory's `local-inference/<engine>` can avoid downloading weights again. Normal starts can still install or update software or fetch missing files. Offline benchmark restarts require the installed runtime and verified cached files; they don't fetch replacements.

- **Queue** defaults to 0 (reject when full). Set a positive wait in seconds to admit up to 32 waiting requests in arrival order. Wait for both active and queued requests to finish before changing the server.
- **Total request** defaults to four hours for upstream inference, separate from queuing. For streams, **Prompt** allows one hour for response headers, **First token** one hour after headers, then **Idle** five minutes between generation events. The total deadline still wins if earlier. JSON responses use the total, not the streaming timers. Allow enough time in the client and any intermediary too.
- Installation, downloads, startup, model loading and upgrades have [separate timers](DASHBOARD.md#local-inference-api). Raising the chat timeout won't fix a failed load.

## Run and interpret a benchmark

1. Start a managed model, wait for verified inference and an idle server, and save other work. **Detect hardware** refreshes the host probe. **Host activity** shows available counters, not necessarily usage by this worker alone. Missing readings are unknown, not zero.
2. In **Benchmarks**, select an objective and **Run benchmark**. **Find Maximum Performance** selects generation speed; **Find Maximum Context** selects context retention. These are bounded trials, not exhaustive searches. Confirm before running. The proxy uses synthetic prompts offline and can stop and restart the worker. Local chat is unavailable during trials.
3. Compare the trial settings and results. A generation trial can compare eligible llama.cpp GPU placements and CPU. Throughput can compare the current setting and 1, 2 or 4 concurrent requests. Short prompts request up to 128 output tokens. Sustained performance requires extended consent and ranks the slowest of three consecutive workloads per trial. **Quality** reports nominal weight bits where known; **Model size** estimates weight size. Neither measures answer quality or compares different checkpoints.
4. **Apply recommendation** is separate consent. It tries the settings offline and saves only after startup checks pass. It attempts to restore the previous worker on failure. Stale rows are not recommendations: rerun after hardware, driver, runtime, revision or settings changes.

Time to first token and generation speed are per-stream averages. Generation speed excludes the initial wait; throughput divides total output tokens by elapsed batch time. Prompt speed and cache hits need runtime evidence. Power efficiency divides throughput by mean reported watts, not necessarily whole-machine power. Sampled peaks can miss spikes. **Recent performance** instead measures ordinary requests, including the initial wait in output speed. No hardware result is implied by these examples.

### Test retrieval

For llama.cpp or vLLM, an extended test tries eligible windows from 8K, 32K, 64K, 128K, 256K, 512K and 1M within the known native limit. The dashboard asks for extended consent. A non-extended API check tests only the configured window up to 8,192 tokens. MLX has no supported tokenizer for this test.

The test reserves reply space, calibrates a synthetic prompt with the runtime tokenizer and asks for random codes from the beginning, middle and end. Success requires matching prompt usage, a completed answer and the exact codes in order. It stops on failed retention rather than assuming larger windows work. One pass shows retrieval on that prompt, not reliable reasoning across every position or a guarantee that a full 1M-token input fits.

### Cancel and recover

Use **Cancel benchmark**, not a page reload. Wait for cleanup and check the original worker's state. Already recorded trials can remain. The monitor can stop trials on critical memory pressure or temperature, or swap growth of at least 1 GiB. This is not protection against every out-of-memory event. Extended trials can make the host unresponsive.

If restoration fails, check disk, cached files, drivers and free memory. **Restart server** retries saved settings; **Restore last setup** replaces them with the last verified managed configuration and starts it with autostart, automatic updates and memory override disabled. This is not a backup of binaries or weights. For an interrupted install or download use **Stop server** and review [installation recovery](PROVIDERS.md#install-update-and-recover).

## Private devices

Optional. Without a roster there is no peer discovery. For independent hosts you can simply [connect to each proxy](PROVIDERS.md#local-inference). To manage or use several from one dashboard, run Neura with the dashboard enabled on each host. Call the proxy your clients use the **hub**. Each **peer** owns its own model, files, hardware, queue and settings. A trusted hub user can exercise the permissions you grant; management includes installing software.

### Provision a peer

1. Keep the peer's Neura on loopback. On the same host configure a TLS reverse proxy on a private VPN address, restricted to the hub. Forward **only** exact `POST /ui/local-peer`, with no query, to `http://127.0.0.1:8090/ui/local-peer` (substitute the actual port). Reject other paths and methods. Never publish the dashboard, `/v1`, `/mcp` or model server this way.
2. Rewrite `Host` to the loopback listener including its port. Pass the hub's single `X-QP-Local-Peer` unchanged; don't inject a credential for arbitrary callers. Strip `Forwarded`, `X-Forwarded-*`, cookies, `Authorization` and extra headers. Besides Host and the peer header, the handler accepts only `Accept`, `Accept-Encoding`, `Content-Type`, `Content-Length`, `Connection`, `User-Agent` and `Transfer-Encoding`. Preserve the peer's `X-QP-Local-Allow` response header, uncompressed JSON and streaming responses; disable buffering and logging of secrets and bodies. Don't redirect.
3. Generate a **different random token for each destination** with a secure generator (e.g. `secrets.token_hex(32)`, 64 lowercase hex digits). Supply the same secret privately as `QWEN_PROXY_LOCAL_PEER_TOKEN` on that peer and `QWEN_PROXY_LOCAL_DEVICE_STUDIO` on the hub for this example. Never reuse a hub's own inbound token. Don't put values in the roster, dashboard, client requests or source control.
4. A valid token alone allows status. Set `QWEN_PROXY_LOCAL_PEER_ALLOW` on the peer to the minimum required comma-separated scopes, without spaces. `inference` permits explicit chat; `inference,automatic` also permits automatic placement. Add `management` only for trusted remote administration. Restart processes to pick up environment changes.
5. On the **hub only**, create `local-devices.json` in its configuration directory. Replace the example endpoint and placeholder with the **SHA-256 of the DER leaf certificate**, 64 hex digits without separators, verified independently. Update the pin when the certificate changes. This example enables explicit inference, not management or automatic placement:

```json
{
  "devices": [{
    "id": "studio",
    "name": "Studio",
    "endpoint": "https://10.0.0.2:8443",
    "sha256": "<replace with verified leaf certificate fingerprint>",
    "token_env": "QWEN_PROXY_LOCAL_DEVICE_STUDIO",
    "allow_inference": true,
    "allow_automatic": false,
    "allow_management": false
  }]
}
```

Use up to 32 unique IDs, endpoints and tokens. IDs use lowercase letters and digits with single separating hyphens, up to 64 characters; `here`, `auto`, `self` and `local` are reserved. Use HTTPS with a literal RFC 1918 IPv4 address and explicit port, no path. Token variable names start with `QWEN_PROXY_LOCAL_DEVICE_` followed by 1–64 uppercase letters, digits or underscores. All flags default false. Both the hub flag and corresponding peer scope must permit an operation.

### Select a device

In **Local models → Devices**, **Refresh devices** contacts configured peers for status, including hardware and workload. Online is not the same as verified inference. **Setup and server actions** selects the management target for this tab. Save other work before switching: the dashboard reloads. Check the target before confirming any action. Remote setup supports Managed or Off, not Connect. It does not change ordinary Chat or the default destination of API requests.

**Device chat** sends one reviewed prompt without history or a Qwen key. Select a ready managed device and model, or choose automatically and check each device you authorize for that prompt. The dashboard includes bindings for remote devices automatically.

**API clients** can omit `X-Local-Bindings` to trust the administrator's current roster, even if an ID has been reassigned. To pin the selection you reviewed, call `GET /ui/api/local/devices` on the trusted hub dashboard and match each remote `id` in `devices` to its `binding`. This public value covers the ID, name, endpoint, certificate pin and hub grants. It is not the peer token or the certificate fingerprint.

Send one `X-Local-Bindings` header with comma-separated `id:binding` pairs, exactly one for every selected remote ID and none for `here`. Omit the header for `here` alone. If any binding is stale, the hub rejects the request (`409 local_stale`). Refresh the list and reconfirm the destinations before retrying; don't silently drop or replace bindings.

Send this request to the **hub**, substituting the destination's exact managed model ID and replacing `<studio-binding>` with the returned 64 lowercase hex digits:

```http
POST /v1/chat/completions HTTP/1.1
Host: 127.0.0.1:8090
Content-Type: application/json
X-Local-Device: studio
X-Local-Bindings: studio:<studio-binding>

{"model":"local/qwen4-35b-a3b","messages":[{"role":"user","content":"Name a garden."}],"max_tokens":64}
```

For automatic placement, first enable `allow_automatic` and the `automatic` scope alongside inference. Run matching benchmarks on the intended devices. Replace the device selection headers with these: This authorizes either the hub (`here`) or `studio` for this request only:

```http
X-Local-Route: latency
X-Local-Allow: here,studio
X-Local-Bindings: studio:<studio-binding>
```

`auto` estimates completion time from latency, first token and generation speed. Other goals are `latency` (first response), `generation`, `throughput`, `context` (verified retrieval covering the estimated prompt), `power` and `quality` (nominal GGUF weight precision, **not** accuracy). Automatic selection checks compatibility, current trial evidence, host pressure, capacity and load. Use matching model builds; only the precision goal can compare different GGUF quants. Explicit selection needs no benchmark. Neither mode splits a prompt across devices.

The hub can check status across the roster, but sends the inference payload, including any history and tool data, to one selected destination only. No automatic retry elsewhere. For `local_devices` check the file and environment; for `forbidden` check both grants. For `local_device` check readiness, available slots, builds and measurements. For `local_peer` check the VPN, certificate pin, headers and peer state. A broken stream or timeout doesn't prove non-delivery: check before retrying.
