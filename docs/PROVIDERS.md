# Neura API: Qwen, local and Freebuff routes

For Qwen follow the [quick start](GUIDE.md#quick-start) to sign in. For [local inference](#local-inference) and [Freebuff](#freebuff) no Qwen login is needed. Only allow trusted clients and [WireGuard peers](GUIDE.md#wireguard). Prompts, history, tool descriptions and results can reach Qwen. Agent and project IDs are not credentials.

## Choose a route

Use `GET /v1/models` to list available models. `qwen4-max` and its explicit alias `qwen/qwen4-max` request the same model. See [model suffixes](GUIDE.md#models) for variants and [Qwen Projects](GUIDE.md#qwen-projects) for `@project` names.

Use `code/` to request the [Qwen Code route](GUIDE.md#qwen-code-route) explicitly. For bare IDs the configured Code policy can also route eligible turns to Code.

Use `freebuff/chat` for [Freebuff](#freebuff). It is off by default, and only a request that names it goes there.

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

## Freebuff

[Freebuff](https://freebuff.com) is an AI service with a free plan. Neura uses it through Freebuff's own Chat page, in a separate Chrome window that you can see and in which you sign in yourself. Your programs reach it as the model `freebuff/chat`.

### Before you use Freebuff

- **It is off by default, and never a silent fallback.** Only a request that names `freebuff/chat` goes there. It is no backup model for Qwen, and has none itself.
- **Ask Freebuff first.** Its terms allow other programs only with its written permission. The owner of this project was given one for himself. That does not cover you. Even with a permission, Freebuff can still restrict an account.
- **One account per person.** Do not use a second one to get past a limit.
- **Ads and training.** Freebuff may use what is sent there for ads and for training. That includes what your programs send: history, tool descriptions and tool results.
- **Connected services can act.** When Gmail, Slack, Notion, an MCP server or another service is connected to your Freebuff account, a request can make Freebuff act there. Neura asks you about them before it sends requests with tools.
- **Freebuff's agent has tools of its own.** They work in Freebuff's cloud, not on this computer. Neura cannot switch them off.
- **Neura does not hide that a program drives this Chrome.** It puts the message into Freebuff's message box and clicks Send. It does not click on a verification, limit or ban screen: those are for you.

### Set up Freebuff

Do this at the computer that Neura runs on. The switch, **Open window** and the confirmation do not work from another device.

1. Open **Providers** on the [dashboard](DASHBOARD.md#providers) and find the **Freebuff** card. Read *Before you switch it on*.
2. Turn on **Use Freebuff**. In a terminal instead: `neura config set QWEN_PROXY_FREEBUFF 1`, then restart Neura.
3. Choose **Open window**. A separate Chrome opens with Freebuff's page. Sign in there yourself.
4. Wait until the card says *Ready*. Before that Neura reads which services are connected to your Freebuff account, and the card says *Starting*.
5. If the card asks about connected services, read the list and choose **Confirm this list**, or **Confirm without a list** when Neura cannot read it. Without that, requests with tools or with results of tools are refused. Other requests work.
6. [Send a request](#freebuff-requests).

**Leave the window open and signed in.** You may minimize it, and other windows may cover it: sending and reading the connected services work there too. For a request with tools Neura reads the services again when the last reading is over 10 minutes old. In rare cases a step works only in a window that can be seen; the request then ends with [`freebuff_covered`](#freebuff-states-and-errors), and nothing is sent. Neura does not bring the window forward for a request; **Open window** does. If you close the window, the next request opens it again. The login stays in `freebuff-browser` in Neura's settings folder (`~/.neura` on a new installation). Switching Freebuff off closes the window and keeps the login.

For `freebuff/chat@project`, also turn on **By model id** on the **Projects** tab ([`QWEN_PROJECT_HEADER`](GUIDE.md#per-request-projects)). It counts for Qwen too. The card says so while it is off. See [Freebuff projects](#freebuff-projects). The [four settings](GUIDE.md#all-settings) are in the group *Models*.

### Freebuff requests

```sh
curl http://127.0.0.1:8090/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"freebuff/chat","messages":[{"role":"user","content":"Name a garden."}]}'
```

- **Models.** `freebuff/chat`, and `freebuff/chat@project` for a project. There are no suffixes. Freebuff's Chat page chooses the model that answers; `freebuff_model` in the reply names it. `GET /v1/models?provider=freebuff` lists both without asking Qwen.
- **Who.** This computer and trusted [WireGuard peers](GUIDE.md#wireguard). Only `/v1/chat/completions`. A Qwen key, account, group or conversation ID is refused.
- **One at a time.** There is one window, so there is one request at a time. Up to four more wait in order; the next one gets 429 `freebuff_queue_full`. Set your client's timeout for the wait as well.
- **Streaming.** With `"stream": true` the answer comes as Freebuff writes it, and its thinking as `reasoning_content`. In a request with tools the answer is held back until it is whole. An error can follow HTTP 200, so read through `[DONE]`.
- **Stopping.** When your client leaves, or an answer takes too long, Neura presses Stop in Freebuff's window. It does so only while the window shows the chat of that request. If you have opened another chat there, the answer may go on in Freebuff, and Neura's log says so.
- **A broken connection.** When Freebuff's page loses an answer on the way, Neura takes it up from what the page keeps of it, if needed after loading the chat once more, but not while you write in the window, have a dialog open or look at another chat there. It does not send the message again. When that does not work within about 30 seconds, the request ends with `freebuff_lost`.
- **You can use the window too**, between requests. When it shows another view, such as Freebuff's settings, the next request goes back to the message box. **What you have begun there is not lost.** As long as a dialog is open, or a text of yours is in the message box or in any other field, requests end with 503 `freebuff_busy`, and nothing is sent. Close the dialog, and send or delete the text, and they work again.
- **A text of Neura in the message box.** Right before Send Neura looks once more whether the chat and the text are still the same, and whether a dialog, a text of yours in another field, a captcha or a notice of Freebuff has come up. Then it does not send, and its own text can stay in the message box. Neura takes it out within about a second once the window is free and your cursor is not in another field, or with the next request; also after a restart of Neura. Do not press Send there before that, or you send it yourself. You may delete it. Once you have changed it, it counts as your text and stays. When Neura cannot tell whose text it is, it leaves it, and requests end with `freebuff_busy` until you delete it: for example when Neura was ended by force right at Send, or the page was loaded anew.
- **Options.** `n` must be 1. `temperature`, `max_tokens` and similar fields have no effect.
- **Token counts** are Freebuff's own. They include the instructions of its agent, about 10,600 tokens when it was tried.

**Continued chats.** Send the whole history each time, as for any other model. Neura recognizes the conversation and puts only the new messages into the same Freebuff chat. It does that only in chats that it made itself, never in one of yours. It starts a new chat with the whole history when:

- nothing was sent in the chat for two hours, or Neura was restarted;
- the chat is gone, or somebody went on in it in the window;
- the chat has no room for the new message and an answer, but a new one has. With many results of tools that comes long before 256,000 tokens of your conversation, as the chat also holds about 1,100 characters of rules that Neura puts around each result. With results of 600 characters it came after about 630 of them, and the new chat took 3 messages;
- Freebuff has shortened the chat, or did not say how much it holds;
- [`QWEN_REUSE_CHATS`](GUIDE.md#chat-reuse) is `0`.

Neura deletes no chats at Freebuff.

<a id="freebuff-long-conversations"></a>
**Long conversations.** A conversation that is too long for one message goes into a new chat in several. That happens whenever a new chat is needed, for example at the first request with a long history, after a restart of Neura, or after you changed the history or the tools. After that only the new messages go, as always. **Each part is a message of your Freebuff account:**

| Whole conversation, plain English text | Messages for a new chat |
|---|---|
| up to 180,000 characters, about 45,000 tokens | 1 |
| about 90,000 tokens | 2 |
| about 135,000 tokens | 3 |
| about 180,000 tokens | 4 |
| about 225,000 tokens | 5 |
| 256,000 tokens, about 1,020,000 characters | 6 |

Code and JSON have fewer characters to a token, so the same number of tokens needs fewer messages.

- Freebuff confirms each part with a word, which took about 5 to 14 seconds a part when it was tried. Only the last part is answered, and calls of tools count only in that answer. A streamed request gets `: keep-alive` lines meanwhile.
- Neura never leaves anything out. After each part it looks at how many tokens the chat holds. If the rest does not fit, the request ends with HTTP 400 before the next part. So a new chat for a conversation that turns out to be too long can cost one or more messages. Neura remembers it until it is restarted: another try of the same conversation, also of a longer one that begins the same, is refused before anything is sent, unless it has fewer tools. So is a request whose chat is full when a new chat would have no room for the conversation either. Shorten it, or start a new one.
- The request also ends when a part is not confirmed as asked, when Freebuff shortens the chat, at a limit, when you write in the window or go on in the chat, and when your client leaves. The error says how many parts were sent. Another try sends all of them again, in a new chat.
- There is no [second try](#freebuff-tools) for a conversation in parts.

**Limits.**

| What | Limit |
|---|---|
| One message | 180,000 characters (`QWEN_PROXY_FREEBUFF_MAX_CHARS`, at most 200,000, which is the limit of Freebuff's page), with the tools and the project's instructions. An emoji counts as two, as for Freebuff's page. A longer conversation goes [in parts](#freebuff-long-conversations), at most 8. |
| Context | `/v1/models` gives 256,000 tokens, or less when you make the longest message smaller than 128,000 characters. Freebuff shortens a chat by itself once it holds 300,000, its own instructions and the answers included. Neura stays 20,000 below that. A conversation that certainly does not fit ends with HTTP 400, and nothing is sent. |
| One answer | 600 seconds (`QWEN_PROXY_FREEBUFF_TIMEOUT`). All confirmations of a conversation in parts together have as long, but at least 240 seconds. |
| Images and files | None from the client: such a request ends with HTTP 400. Put files into the project in Freebuff's own window. |

### Freebuff tools

Tools of the client work as with [other models](#function-tools-and-mcp): Freebuff answers with `tool_calls`, and your client runs them. This is experimental.

- Freebuff has no place for the tools of others, so Neura describes them in the message and reads the calls from the answer. Calls count only when Freebuff's whole reply is the calls and nothing else. Calls beside other text can be an example or a quote, so they are never passed on. Neura also checks the names, and the arguments against your schema. If anything is not clear, no tool runs.
- A description of a tool is cut at 240 characters. Descriptions of parameters are left out. Put what matters into the names.
- `"tool_choice": "none"` works. Other values have no effect.
- Freebuff's agent sometimes uses its own tools first. They work in Freebuff's cloud and do not see your files. If a proper call follows, all is well.
- **In one case the conversation is sent to Freebuff a second time.** That happens when a request has tools and its answer came whole but is of no use: Freebuff's agent worked with its own tools instead, refused yours, or wrote calls that are not clear. Neura then sends the whole conversation once more, in a new chat. It does so only once, and only when it is certain that no service is connected: its last reading gave complete, empty lists. The whole conversation also has to fit into one message. The second message counts toward Freebuff's limits like any other. If the second answer is of no use either, or there is no second try, the request ends with `freebuff_own_tools` or `freebuff_invalid_calls`; a mere refusal is passed on as the answer. Fewer tools in one request can help.
- Requests with tools wait for your confirmation while services are connected, or cannot be read: 409 `freebuff_unconfirmed`. So do requests without `tools` whose messages hold calls or results of tools, because a result can contain words that are meant for an agent. Neura asks again when the list changes, and looks again after you signed out.
- Neura never goes on with an old list. When a reading fails, or the window was closed, the services count as not known until the next reading. The next request with tools then reads them itself. If that gives no list either, such requests are refused, and one of them reads again at most every 30 seconds, or you choose **Open window**. If you have confirmed that the list cannot be read, they work, and it is read every 10 minutes.
- Apps and custom MCP servers both count as connected services. Neura says *none* only when Freebuff gave its page complete, empty lists of all of them. If one is missing or not complete, the services count as not known.

Over [MCP](GUIDE.md#use-qwen-from-other-agents), name the model: `{"model":"freebuff/chat","prompt":"Name a garden."}` for `ask_qwen`, or a `task` in place of `prompt` for `qwen_agent`. Leave out `thinking` and `search`. Both wait up to 1,320 seconds for each reply of Freebuff, not the 300 seconds they wait for Qwen: twice `QWEN_PROXY_FREEBUFF_TIMEOUT` (at least 240 seconds here) and two minutes, or `QWEN_PROXY_MCP_TIMEOUT` when that is longer. The time in the queue counts. The program that calls them can have a shorter limit of its own. If you make `freebuff/chat` the default with `QWEN_PROXY_MCP_MODEL`, calls without a `model` go there too.

### Freebuff projects

`freebuff/chat@work` starts the chat in your Freebuff project `work`. The header `X-Qwen-Project: work` does the same. Both need `QWEN_PROJECT_HEADER=1`; without it the model ID ends with 400 `project_routing_disabled`, and the header is ignored.

- **Name.** Write it exactly as in Freebuff. Neura makes a project only when its name is in `QWEN_PROJECTS_ALLOWED` and Freebuff's complete list of your projects does not have it. A missing one that is not allowed ends with 400 `project_not_found`. If Neura cannot read the whole list, it makes none: 503 `freebuff_project`. A new name has at most 100 characters, and two projects with the same name cannot be told apart: both 400 `freebuff_project`. When making a project fails, Neura closes the dialog that it opened for it. If it is not certain that the dialog is gone, the error says that it may still be open: close it in Freebuff's window, or the next requests end with `freebuff_busy`.
- **Instructions.** Freebuff has no field for them, so Neura keeps them. Enter them on the **Freebuff** card under **Projects**, up to 20,000 characters. Neura sends them at the start of each new chat of that project.
- **Files.** Add them to the project in Freebuff's window. Neura does not upload files, and does not know how many there are.
- `QWEN_PROJECT` and `QWEN_PROJECT_ID` are Qwen's default project. They do not count here.
- **Folder in the system prompt.** With [`QWEN_PROJECT_FROM_PROMPT`](GUIDE.md#project-from-the-system-prompt) a folder that is mapped or allowed chooses the project here too. Unlike with Qwen, a mapped name is not created by itself: make the project in Freebuff, or also put its name into `QWEN_PROJECTS_ALLOWED`. Else the request ends with 400.

### Freebuff states and errors

The card shows the state. A request that meets it gets the code.

| Card | Code | What it means, and what to do |
|---|---|---|
| Off | 404 `model_not_found` | Freebuff is switched off. |
| Window closed | | The next request opens it, or choose **Open window**. |
| Starting | | Chrome is opening, or Neura reads the connected services for the first time. Requests wait for it. |
| Ready | | Requests are taken. |
| Answering | 503 `freebuff_busy` | A request of Neura runs; others wait. The code comes when a dialog is open in the window, there is a begun text in one of its fields, somebody goes to another chat there, or an earlier answer still runs. The card can say *Ready* all the same. |
| Signed out | 401 `freebuff_signed_out` | Open the window and sign in. |
| In their queue | 429 `freebuff_queued` | Freebuff makes the account wait. Try later. |
| Limit reached | 429 `freebuff_limit` | Wait. `Retry-After` is there when Freebuff shows a time. |
| Needs you | 503 `freebuff_verification` | Freebuff wants a verification. Open the window and do it yourself. |
| Restricted | 503 `freebuff_banned` | Freebuff has restricted the account. Neura sends nothing. Ask Freebuff; do not make another account. |
| Unknown | 503 `freebuff_unknown` | Neura does not understand what the window shows. Look there, and close an open dialog: over another view it gives this code. The view itself, such as the settings, is no problem: the next request or **Open window** goes back from it. Else Freebuff may have changed its page, and Neura then needs an update. |

Neura notices a limit, a queue, a verification or a ban by the words in Freebuff's dialogs, alerts and status lines, right at the message box, or in its place. The same words in a conversation, or in another view such as the settings, do not count.

Other errors:

| Code | What to do |
|---|---|
| 503 `freebuff_window` | The window was closed or does not answer. Open it from the card. |
| 503 `freebuff_covered` | A step had no effect, and the window is covered or minimized. That alone is no error, but some steps need a window that can be seen: for example opening a project when Freebuff's list of projects cannot be read whole. Nothing was sent. Put the window where it can be seen, or choose **Open window**, and try again. |
| 503 `freebuff_port` | Another program uses the port. Set `QWEN_PROXY_FREEBUFF_PORT` to a free one. |
| 503 `freebuff_not_sent`, `freebuff_not_taken` | Nothing was sent. Look in the window, then try again. |
| 502 `freebuff_not_taken` | Neura clicked Send, and does not know whether the message went out. Look in the window. |
| 400 or 503 `freebuff_project` | See [Freebuff projects](#freebuff-projects). Nothing was sent. |
| 503 `freebuff_asks` | Freebuff asks something or wants an approval. Answer it in the window. |
| 502 `freebuff_invalid_calls`, `freebuff_own_tools` | The message was sent, perhaps [twice](#freebuff-tools), but the answer has no usable call. No tool was run here. |
| 502 `freebuff_part` | Freebuff did not confirm a part of a [long conversation](#freebuff-long-conversations) as it was asked to, or did not say how much its chat holds. The rest was not sent. |
| 504 `freebuff_timeout` | The answer took too long. Neura stopped it, if the window still showed its chat. |
| 502 `freebuff_lost` | The answer broke off on its way to Neura. It may be whole in the window. |
| Another 502 `freebuff_…` | The answer failed, broke off or cannot be read. The message says which. |

**Don't send again blindly.** `"uncertain": true` in the error means that Freebuff may have got the message. Neura does not send it again. Look in the window first.

Such an error, and one after an answer of no use, also has the header `x-should-retry: false`. OpenAI's clients then do not repeat the request by themselves, as they do after other 429 and 5xx errors. The header also comes when the [second try](#freebuff-tools) in a new chat could not be sent. The error then has the code of what was in the way, for example `freebuff_busy`, and its message says that Freebuff got the request the first time. And it comes when a conversation [in parts](#freebuff-long-conversations) ends after its first part, also with the HTTP 400 for one that is too long. Once a stream has begun there is no header, only the error in the stream. Other clients may not know the header: switch off their automatic retries.

### What was tried with Freebuff

Freebuff was tried on 2027-01-01 with **one account, on Windows**, and with few messages.

**Worked through Neura:**

- the list of models, and answers with and without streaming;
- a second message in the same chat, and the history in a new chat after a restart;
- a project that was there already; an unknown one was refused, and nothing was sent;
- tools of the client: a small made-up task with 20 tools in four messages, a result that was an error, and a result of 28,000 characters;
- a client that left: the answer was stopped;
- reading the connected services, with none connected;
- a minimized window, right after a start of Neura: a request with a tool, and its result in the same chat;
- in a minimized window too: a conversation of 350,000 characters in two parts with a tool offered. Six of six words from both parts were known, and the next message in that chat called the tool;
- in a minimized window too: a made-up coding session of 909,000 characters, with code and results of tools, in six parts. It took 61 seconds and about 228,000 tokens, and nine of nine facts from its beginning, middle and end were known;
- two more messages in that chat, one each: a call of a tool, and its result of 105,000 characters with a question about an early fact. The answer was right, and the chat then held about 256,000 tokens. Freebuff had shortened nothing.

Except for the last four points, the window could be seen in nearly all of these.

**Seen only on Freebuff's page, not through Neura:**

- making a project, with a file in it;
- a chat with 950,000 characters of made-up English text in six messages, about 261,000 tokens: nine of nine words were known, and a call of a tool and its result were right;
- a chat that grew to 315,000 tokens: Freebuff shortened it at the next message to about 228,000, without a word on the page;
- up to 40 tools in one request.

**Passed only in tests with a copy of the page, not on Freebuff's own:**

- in a minimized window: requests without tools, and stopping an answer;
- what Neura does when a conversation in parts fails on the way, and with a chat that Freebuff shortened;
- taking Neura's own text out of the message box after a message that was not sent.

**Not tried:**

- a long conversation of nothing but code or JSON, or with many tools;
- making a project in a minimized window;
- a window that is covered by the window of another program;
- a connected service and its confirmation, so the list may not be read correctly;
- a screen for a limit, a queue, a warning, a verification or a ban, so Neura may not recognize it;
- a window in which nobody is signed in;
- several requests at once;
- `ask_qwen` and `qwen_agent`;
- a real coding program, and long work;
- requests from another device over WireGuard;
- images and files in a request, which Neura refuses;
- taking up an answer after a broken connection, as it is built now;
- a Mac or Linux.

Neura uses only Freebuff's Chat mode. Its Code mode, and the reasoning levels High and Max, were not tried through Neura.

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

Local inference, Freebuff and Qwen have separate ledgers. Within each, after admission, reusing a key for the same agent and local project (case-folded) returns 409 even after failure or with a different model, account or body. The proxy does not replay the reply. Claims last two hours from admission (4,096 slots).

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
