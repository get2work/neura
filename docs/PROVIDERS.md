# Neura API: Qwen and local routes

For Qwen follow the [quick start](GUIDE.md#quick-start) to sign in. For [local inference](#local-inference) no Qwen login is needed. Only allow trusted clients and [WireGuard peers](GUIDE.md#wireguard). Prompts, history, tool descriptions and results can reach Qwen. Agent and project IDs are not credentials.

## Choose a route

Use `GET /v1/models` to list available models. `qwen4-max` and its explicit alias `qwen/qwen4-max` request the same model. See [model suffixes](GUIDE.md#models) for variants and [Qwen Projects](GUIDE.md#qwen-projects) for `@project` names.

Use `code/` to request the [Qwen Code route](GUIDE.md#qwen-code-route) explicitly. For bare IDs the configured Code policy can also route eligible turns to Code.

## Local inference

Open **Local models** (`/ui#local`) on the [running proxy](GUIDE.md#local-models). Choose one target. **Providers** controls Qwen concurrency; **Local assistance** in Settings helps repair and review web answers. Neither enables local chat.

Run **one Neura instance per inference host**. To use a managed model on a second computer, [pair the apps](LOCAL.md#pair-in-the-app) and choose its **Remote** model in **Chat → Local**. For independent hosts, point the client at the desired proxy. To open the full remote dashboard, use a [trusted WireGuard peer](GUIDE.md#wireguard) or forward the proxy's loopback port over SSH. For example, with port 8090 free locally, run `ssh -N -L 127.0.0.1:8090:127.0.0.1:8090 user@host` and open `http://127.0.0.1:8090/ui#local` while connected. Substitute your SSH destination and the printed port. Forward the proxy, not the engine. Hardware readings and setup actions belong to that host. Give access only to people you trust to install software there.

For a shared dashboard, see [private device setup and routing headers](LOCAL.md#private-devices). The usual local catalog describes this proxy, not all peers.

### Connect an existing server

1. On the **proxy computer**, start a trusted OpenAI-compatible server bound to loopback, on a different port from Neura. Load the model there. It must accept requests without credentials and serve `/v1/models` and `/v1/chat/completions`.
2. Choose **Connect**. Enter its HTTP or HTTPS base, e.g. `http://127.0.0.1:1234/v1`. Only `localhost`, `127.0.0.1` and `[::1]` are accepted. No user info, query, fragment or custom path. The proxy does not forward client credentials or follow redirects. Check what the server itself logs or forwards.
3. Choose **Find models**. Use the **exact** returned ID, including case and any owner prefix, as the model. Set **Model alias** to a name such as `desk` (1–64 lowercase letters or digits with single separating hyphens; don't reuse a built-in slug). Choose **Save changes**. The ID for clients is now `local/desk`, not the upstream ID.
4. [Send a short turn](#local-requests). Listing a configured external target does not prove it is running. If it fails, check the server, port, ID and context there. You manage its process and updates. Save Off to remove the route.

### Managed models

Choose Managed, a preset and an engine. Leave the repository and quantization blank for the defaults. The client ID is `local/` followed by the slug. These are **estimates**, not measured memory use or guaranteed compatibility:

| Preset | Slug | Default llama.cpp quant | GGUF weights, GB | Rough memory budget, GB (llama.cpp / MLX / vLLM) |
|---|---|---|---:|---|
| Muse Glimmer 1.5 30B | `muse-glimmer-1.5-30b` | `UD-Q4_K_XL` | 15.69 | 24 / 24 / 72 |
| Qwen4 35B-A3B | `qwen4-35b-a3b` | `UD-Q4_K_M` | 35.18 | 40 / 40 / 128 |
| Qwen4 35B Uncensored | `qwen4-35b-uncensored` | `AD-Q4_K_M` | 38.58 | 44 / — / — |
| NemoChonk Nano 95B | `nemochonk-nano-95b` | `UD-Q4_K_XL` | 53.38 | 64 / 72 / — |

A dash means no supported managed pairing. In particular the NemoChonk preview needs a different vLLM loader. Other formats and quants differ in size. Allow extra space for the runtime, cache and, with llama.cpp vision, a matching projector (about 3.85 GB for Muse). Check the original **and** conversion licences and access terms before downloading, especially [NemoChonk Nano Preview](https://huggingface.co/mistralai/NemoChonk-Nano-95B-A7B-Preview). Use only repositories and software you trust. Managed workers do not inherit your Hub login; for gated weights consider a server you administer.

**Preview plan** compares eligible builds for the selected model, not different models. Auto generally prefers these in order, subject to driver detection, format, available builds, disk and memory:

| Proxy host | Preference |
|---|---|
| Windows x64, NVIDIA | llama.cpp CUDA → Vulkan → CPU |
| Windows x64, AMD or Intel | llama.cpp Vulkan → CPU |
| Linux x64, NVIDIA | vLLM CUDA with headroom → llama.cpp CUDA → Vulkan → CPU |
| Linux x64, AMD | llama.cpp ROCm where supported → Vulkan → CPU |
| Apple silicon macOS | MLX-VLM → llama.cpp Metal → llama.cpp CPU |

Managed vLLM needs Python 3.11+, compatible wheels and drivers, CUDA compute capability at least 7.5 and enough VRAM on one GPU. A tight or unknown fit can move it down the list. Selecting a GGUF quant restricts Auto to llama.cpp.

The plan estimates **GiB** for weights, context cache per concurrent request, buffers and vision, using available memory where known and leaving room for the OS. Don't count unified RAM twice. Try one request at a time, shorter context or a smaller quant before overriding memory checks. An override risks freezing the host and cannot bypass disk or compatibility checks. CPU inference and partial offload can be slow.

- **ROG Flow Z13, Windows x64, 128 GB Ryzen integrated graphics:** update the Vulkan driver, try llama.cpp Vulkan with a default GGUF and check the running accelerator. GPU allocations can be limited well below 128 GB. Start with Muse or Qwen4 and monitor shared memory before increasing context.
- **Discrete NVIDIA, 12 GB VRAM:** even the smallest default GGUF above exceeds VRAM. Try partial offload with a modest positive GPU layer count and free RAM for the rest. Reduce layers on GPU allocation errors. `0` requests CPU; `-1` leaves placement automatic.

For a different build, select a listed GGUF quant or supply an `owner/model` Hugging Face repository compatible with the engine. Use Custom with a distinct alias for your own model. A repository override on a built-in preset keeps its slug. Match the quant to the GGUF files; MLX and vLLM use their own repositories. Check the engine version, chat template, native tool parser and vision support separately.

See [profiles, runtime tuning and context limits](LOCAL.md) before increasing concurrency or context. **Download weights** stages files without starting a model. [Benchmark trials](LOCAL.md#run-and-interpret-a-benchmark) use an already verified managed installation and can interrupt local chat.

#### Install, update and recover

The plan's minimum version depends on the checkpoint and enabled features. These are release floors, **not** proof of compatibility:

| Runtime | Minimum targeted by the manager |
|---|---|
| llama.cpp | `b13368` for text on Muse, Qwen4 and unknown custom models; `b13737` for NemoChonk; `b13810` for Muse with pictures, tools or structured JSON enabled |
| MLX-VLM | `0.8.6` |
| vLLM | `0.36.0` for Qwen4; otherwise `0.35.0` where supported |

**Save changes** and confirm the managed settings. Saving alone downloads nothing. Review and confirm the offered start, install, repair or update action separately. The proxy can install official llama.cpp builds from GitHub (including prereleases) or MLX-VLM or vLLM wheels from PyPI in a private environment. It downloads missing public weights from Hugging Face and starts the worker with local files. The [download timeout](DASHBOARD.md#local-inference-api) defaults to six hours. After an interruption, retry to resume eligible partial model downloads.

Wait for **Inference verified**. Installation, hardware detection and listing a model are not inference tests. A managed start checks the worker and runs a short text prompt; test vision, tools and JSON separately. On a retryable startup failure, Auto acceleration can try another backend for the same engine, repository and format. **Review alternative** asks before a different setup, which may require new weights. Accepting it is for this launch, not a change to the saved selection. No failed chat is rerouted.

Finish requests before changing settings. Saving a change stops the managed worker; start it again. **Stop server** also cancels setup but does not uninstall or clear weights. **Update and start** checks for a runtime update now and starts the model; check the version afterwards as a failed update can leave the previous runtime in use. Optional **automatic updates** check at start when a week has passed, not on a background timer. **Autostart** is separate: enable it only to start the worker on future proxy launches. Stop does not clear it. Both options default to off.

#### Mac smoke test: M5 Pro with 64 GB

1. On the Mac select **Managed → Qwen4 35B-A3B**, **MLX** and **Metal**. Leave the repository and GGUF quant blank. Start with context 8192, concurrency 1 and pictures, tools and structured output off. Close memory-heavy apps first.
2. Choose **Preview plan** and expand the MLX row. Check for `mlx-community/Qwen4-35B-A3B-4bit`, about 30 GiB of weights, and MLX-VLM **0.8.6 or newer** (targeting `qwen4_moe`). Review free disk and unified memory, save, then confirm installation or update and start.
3. Check the running version, Metal and **Inference verified**. In **Chat → Local** select `local/qwen4-35b-a3b`, send “What is 2 + 3?” and check for a completed answer and an entry in **Recent performance**. This is a test to run on your Mac, not a reported hardware result. If it fails, record the version and error code without credentials or private prompts. A successful GGUF alternative would not verify MLX.

### Local requests

Point clients at **Neura**, not the engine. For the `desk` example, check the local-only catalog and send one JSON turn:

```sh
curl 'http://127.0.0.1:8090/v1/models?provider=local'
curl http://127.0.0.1:8090/v1/chat/completions \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: desk-example-1' \
  -d '{"model":"local/desk","messages":[{"role":"user","content":"Name a garden."}],"max_tokens":64}'
```

For streaming, send a new turn with a fresh key:

```sh
curl -N http://127.0.0.1:8090/v1/chat/completions \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: desk-example-2' \
  -d '{"model":"local/desk","stream":true,"messages":[{"role":"user","content":"Suggest three herbs."}]}'
```

Read through `[DONE]`; an error can follow HTTP 200. Keep your transcript and send full history each turn. Don't supply Qwen credentials, account, group, project headers, conversation IDs, search or thinking suffixes. With **Allow pictures** enabled and a compatible model and engine, use `image_url` parts in user messages with inline base64 `data:image/…` URLs only. No remote images or file attachments. For llama.cpp, a matching vision projector must be available.

Under **Advanced tuning**, **Allow tool calls** defaults on. For native [function tools](#function-tools-and-mcp), wait for a complete validated batch before acting. **Allow structured JSON output** defaults off. Enable it to request `"response_format": {"type":"json_object"}` or a [strict named schema](SPEC.md#local-inference). Ask explicitly for JSON. Don't combine structured output with tools or tool history. These options permit requests but don't guarantee server support.

With [MCP](GUIDE.md#use-qwen-from-other-agents), call `list_qwen_models` and pass the exact ID to `ask_qwen`, e.g. `{"model":"local/desk","prompt":"Name a garden."}`. For approved tools use `qwen_agent`, e.g. `{"model":"local/desk","task":"Summarize the available tools.","max_steps":3}`. Omit `search` and `thinking`. Tools themselves may send data outside the computer.

To check budgeting, repeat the first example with `curl -i`, a fresh key and `max_tokens` one above your configured output cap (1025 at defaults). Expect HTTP 400 `local_context` on the ordinary local route. Restore 64 for normal use. See [device chat examples](LOCAL.md#select-a-device) for explicit per-request placement.

**No Qwen fallback:** if the local target is unavailable the request fails. Never strip the prefix or retry with the default model. The mixed catalog and other proxy features can still contact Qwen. Use [retry keys](#retries-and-recovery) for HTTP turns; replace the example keys for each new turn.

## OpenAI clients

Use the printed `/v1` base URL. Set a generous timeout and disable automatic retries. With the OpenAI Python client:

```python
from uuid import uuid4
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8090/v1", api_key="local",
                max_retries=0, timeout=600.0)
scope = {"agent_id": uuid4().hex, "project_id": "docs"}

def turn(messages, key):
    return client.chat.completions.create(
        model="qwen4-max", messages=messages, extra_body=scope,
        extra_headers={"Idempotency-Key": key},
    )

messages = [{"role": "user", "content": "Suggest a name for a garden."}]
first = turn(messages, uuid4().hex)
print(first.choices[0].message.content)
messages.append({"role": "assistant", "content": first.choices[0].message.content})
messages.append({"role": "user", "content": "Explain that name."})
second = turn(messages, uuid4().hex)
print(second.choices[0].message.content)
```

Each call is a new turn with a new key.

If you add `tools` and use [accounts of another device](ACCOUNTS.md#mcp-tools-on-two-computers): an `agent_id` of 32 hex characters in the body, as here, looks like a `qwen_agent` run that Neura does not know, so these requests go to no other device. Another form, such as `"docs-" + uuid4().hex`, or the header `X-Agent-Id` alone avoids that.

For one request without an SDK:

```sh
curl http://127.0.0.1:8090/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen4-max","messages":[{"role":"user","content":"Hello"}]}'
```

For `stream: true`, read through `[DONE]` and check for an error frame even after HTTP 200.

## Keep conversations apart

- Give each independent agent a distinct, stable `agent_id` (`X-Agent-Id`). Optionally add `project_id` (`X-Project-Id`). Use nonempty printable strings of up to 256 characters without outer whitespace. If sent both ways, values must match. A local project ID does **not** select or create a [Qwen Project](GUIDE.md#qwen-projects).
- Either scope field opts into scoped reuse and tool checks; omit both for legacy behavior. Reuse also depends on the account, native project, model, mode, instructions and tools. Keep system/developer messages stable. To continue a web chat explicitly, send its `conversation_id` and latest `parent_id`. A scoped chat must still be known and idle with a matching scope and current parent if supplied. Prefer [full-history reuse](GUIDE.md#chat-reuse) for rotation and rollover. A local project shared without an agent does not separate callers.

Keep your own transcript for [account handoff](ACCOUNTS.md) and recovery.

## Function tools and MCP

Example first `POST /v1/chat/completions` body:

```json
{
  "model": "qwen4-max", "agent_id": "garden-7", "project_id": "docs",
  "messages": [{"role":"user","content":"Look up the opening hour of Rose Garden."}],
  "tools": [{"type":"function","function":{
    "name":"hours", "description":"Read public opening hours", "strict":true,
    "parameters":{"type":"object","properties":{"garden":{"type":"string"}},
                  "required":["garden"],"additionalProperties":false}
  }}]
}
```

`finish_reason: "tool_calls"` asks **your client** to act. For example, a returned `message.tool_calls` item might be:

```json
{"id":"call_example","type":"function","function":{"name":"hours","arguments":"{\"garden\":\"Rose Garden\"}"}}
```

Check the entire batch, decode `arguments` as a JSON object and authorize each operation before running it. Never execute prose or partial deltas. Keep the same model, scope and `tools`. Append the assistant message including its calls to `messages`, then exactly one result per call before any other message. For example, append this result using the **actual** call ID:

```json
{"role":"tool","tool_call_id":"call_example","content":"Opens at 09:00."}
```

Continue until `stop` or your step limit. Track executed IDs yourself: a repeated answer is not permission to run its tools again.

- Use unique names (1–64 letters A–Z, a–z, digits, `_` or `-`) and object JSON Schemas (draft 7, 2019-09 or 2020-12, local references only). For `strict: true` require every property and set `additionalProperties: false` on each object. Scoped Qwen checks declarations and generated arguments.
- Normal installs include `jsonschema>=4.23` and `referencing>=0.35`. If validation is unavailable after a tray update (`--no-deps`), quit the app and repeat the [installation](GUIDE.md#menu-bar-and-notification-area) with dependencies in the same environment. For a terminal install use `python -m pip install "jsonschema>=4.23" "referencing>=0.35"` there, then restart.
- For a managed loop, [connect over MCP](GUIDE.md#use-qwen-from-other-agents) with the `[mcp]` extra. `list_qwen_models` lists models; use `ask_qwen` for one question or `qwen_agent` for a task. `qwen_agent` uses a fresh agent ID per run, returns tool results to the selected model and repeats up to `max_steps` (default 10, range 1–50). `servers` narrows the selection. Within a run, replayed calls can reuse a result; a new turn with new IDs can run a successful operation again. Only runnable tools approved in advance (`autoApprove`) are offered; `allowedTools` alone does not grant approval. Tools run with your permissions. Review what each can read, send or change before approving it.

## Retries and recovery

Send `Idempotency-Key` as a **header**, 1–255 visible ASCII characters without spaces. Generate a unique key per logical turn, not per conversation. Keep the key and exact request until resolved. Protection is **per server process**, not durable or shared between workers. It does not cover a new key, changed scope, independent tool executions or provider-side retries.

Local inference and Qwen have separate ledgers. Within each, after admission, reusing a key for the same agent and local project (case-folded) returns 409 even after failure or with a different model, account or body. The proxy does not replay the reply. Claims last two hours from admission (4,096 slots).

**Don't retry blindly.** A timeout, disconnect, stopped stream or uncertain delivery can mean the website received the prompt. Check **Requests**, the browser and any external tool effects first. If you cannot establish the outcome, don't submit a replacement automatically.

| Symptom | Next step |
|---|---|
| 400 unsupported input, invalid tools/history | Remove unsupported fields; check schemas, names and complete call/result pairs. |
| Login or model unavailable | Check the signed-in account, refresh the catalog and choose a listed model. |
| Stale parent, expired chat or changed scope | Recover the latest IDs or start a new chat with reviewed history; don't drop a parent just to force a write. |
| 429 busy or usage limit | Wait for active turns or the provider's reset. Raising concurrency does not raise quota. |
| Context limit | Shorten the history, tool definitions or results. Start a new conversation with an explicit handoff if necessary. |
| Invalid generated calls, browser or stream error | Execute nothing from a failed batch. Inspect the error and delivery state before deciding on a new turn. |

See [Dashboard API](DASHBOARD.md#providers) for concurrency, timing and usage.
