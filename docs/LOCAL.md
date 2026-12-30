# Neura local models: tuning, measurements and devices

Open **Local models** at `http://127.0.0.1:8090/ui#local` on the computer running Neura (adjust the port if needed). **Connect** uses an OpenAI-compatible server you already run there. Neura enforces request limits; you manage that server. **Managed** lets Neura start and stop a chat worker, including with software and files you already have. Startup checks, runtime options and benchmarks below are for Managed. See also [setup and supported platforms](PROVIDERS.md#local-inference).

## Reuse an installed model

**No private copy** means Neura hasn't installed that chat runtime in its own directory. It says nothing about your other installations. **Settings → Models & answers → Local assistance** runs a separate helper for web reply repair and review. A ready helper is not a ready `local/…` chat model. You can reuse its installation, not take over its running process.

1. To reuse the helper's runtime, choose **Turn off** (or **Stop** during startup) in Local assistance first. This keeps the files. Don't run two copies just to check whether a model is installed.
2. In **Local models**, save or discard pending edits. Choose **Detect hardware** under **Host activity**. Check **Proxy host → Detection details** for software, then **Model inventory** for weights. Detection reads local files; it doesn't start the detected programs or test generation.
3. Choose **Use model** on the desired revision and format. This loads a draft, resets accelerator, GPU layers and tuning to Auto, and turns off automation and memory override in the draft. Check **Runtime source** separately: select a trusted MLX-VLM installation for MLX weights or `llama-server` for GGUF. The selector appears when there are usable alternatives or a saved selection. **Neura-managed** can install a private runtime instead.
4. For a first try on a 64 GB M5 Pro, start with a small model, Auto accelerator, 8,192 context tokens, 1,024 reply tokens and one request at a time. **Preview plan**, review the memory estimate, software and downloads, then **Save changes** and start the server. Saving alone doesn't launch it. Wait for verified inference, then try **Chat → Local** or a [short request](PROVIDERS.md#local-requests).

Runtime and weights are independent. Neura doesn't install or update a selected existing runtime. A **Hugging Face cache** or **Local folder** selection uses those files in place, rechecks them and available checksums offline, and fails rather than downloading replacements. A **Neura cache** selection can fetch missing files again. If files or software change, detect and select again. **Use repository instead** releases the file selection; check the repository before starting, especially if the old label came from a folder name.

### What detection covers

Detection is bounded, not a whole-disk or `PATH` search. It uses the proxy process's account and environment, not the browser's or necessarily your terminal's. Use direct loopback access on that host for existing installations and removal, not WireGuard or the device relay.

- **Runtimes:** Neura's private installs, the active managed assistant installation (including `~/.qwen-proxy/mlx-vlm`), the current Python environment where applicable, common home virtual environments, pipx and uv tools, system and Homebrew locations, and `~/.local/bin` for llama.cpp. MLX-VLM needs MLX core in the same environment on Apple silicon macOS. MLX core alone, MLX-LM, user-site packages and `llama-cli` alone aren't chat servers. Existing native `llama-server` builds can be candidates on Apple silicon or x64 Linux; vLLM needs x64 Linux with NVIDIA CUDA. On Windows use a managed install or Connect. Ownership, permissions, platform, version and selected features can rule out a candidate. An unknown llama build is checked at start.
- **Hugging Face:** `~/.cache/huggingface/hub` plus `HF_HUB_CACHE`, `HUGGINGFACE_HUB_CACHE`, `HF_HOME/hub` and `XDG_CACHE_HOME/huggingface/hub` when set. Use actual Hub cache roots containing `models--owner--name/snapshots/<commit>`. Standard snapshot links to that repository's blobs are supported.
- **Folders:** `~/Models`, `~/.lmstudio/models` and configured directories, down to three subfolder levels. Look for GGUF files or complete shard sets (with a matching projector for pictures), or a self-contained safetensors directory with `config.json`, tokenizer and an index for multiple shards. The scanner infers MLX or vLLM from naming and quantization metadata. Custom code, extra files, unsupported links, partial downloads and scan limits can leave models unavailable or unlisted. A usable layout doesn't prove the architecture will load.

For other locations, set these variables **before launching Neura from the same shell** (macOS/Linux example). Use absolute paths to trusted virtual environments or binary directories, and separately to model folders. Each list accepts up to 16 entries separated by `:` (`;` on Windows). Restart the actual proxy process after changing its environment; exporting in a terminal won't change an already running app.

```sh
export NEURA_RUNTIME_DIRS="$HOME/envs/vision:$HOME/tools/llama.cpp/bin"
export NEURA_MODEL_DIRS="$HOME/AI/weights:/Volumes/Models/chat"
```

## Read memory usage

**Whole Mac** estimates used unified memory as total RAM minus free and inactive pages, across macOS and all apps. Activity Monitor groups memory differently. CPU and GPU share that pool; don't add VRAM to it. **Neura server only** is current resident memory (RSS in MiB), already included in host usage. It excludes separate chat workers and the repair helper. Neither figure measures the model alone. Inventory sizes are file bytes, not RAM measurements.

Watch pressure and swap over time. If they rise, stop the managed server and turn off unused assistance, then compare again. Try a smaller model, shorter context or fewer simultaneous requests before overriding checks. A high host total alone doesn't identify a leak. Missing readings aren't zero.

## Remove and recover weights

To release memory, stop the worker. **Remove model** is for disk cleanup, not uninstalling a runtime.

1. Finish requests, downloads and benchmarks. Turn off Local assistance, close other apps using the cache and save **Off** in Local models. Stop any separately run server yourself. Stopping alone can leave the model selected in saved settings.
2. In **Model inventory**, choose **Remove model** where offered. Ordinary local folders are never removed here. Neura can refuse busy, changed, unsafe or shared files. A private cache move covers the selection, its private projector if present and its download record. **A Hugging Face move covers the entire cached repository**, including all revisions, variants and blobs other apps may need. It doesn't delete anything on the Hub.
3. Check the repository, file count, bytes, scope and recovery folder. Record the original cache root and the `Neura-Recovery-…` name before **Confirm removal**. If unsure which cache is involved, cancel. If the preview expires or files change, refresh and review again.

On macOS the recovery folder goes in `~/.Trash` when usable on the same filesystem; otherwise it stays inside the original cache. **No disk space is reclaimed by the move.** Permanently delete that recovery folder only when sure you won't need it.

To undo, quit Neura and other cache users. Move the **contents** of the named recovery folder, keeping names and subfolders intact, back into the original cache. For Hub files, put the whole `models--owner--name` directory directly under the original Hub root. For private files, return the JSON record and weight directories together to `<configuration directory>/local-inference/<engine>/weights/` (normally under `~/.neura`; see [Migration](MIGRATION.md)). Never overwrite or merge with recreated files. After an interrupted move, check both locations and return only missing items. Restart Neura, detect again and reselect the model.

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

Use **?** for guidance. Under **Conversation & reply length** and **Sampling**, drag the sliders for common values or type exact numbers. **Files & offload** includes llama.cpp GPU layers (−1 Auto, 0 CPU). Timers and advanced safety settings have separate sections.

Choose a **Performance profile**, then **Preview plan**. Auto can suggest a smaller selection for a tight fit. Balanced favors moderate batches; Faster replies favors cache reuse; Higher quality favors precision; Long conversations favors context; More simultaneous chats favors batching and concurrency; Lower power use favors lighter settings. Custom keeps manual choices. Suggestions depend on the backend and available evidence. They are not measurements of speed, quality or energy use.

**Apply suggestions** changes the draft. Review it, save, then start. Managed saves remember the profile's limits, sampling, GPU layers, tuning and request timers for the selected model and runtime configuration. **Restore saved profile** loads those values into the draft, not the worker. It is different from **Restore last setup**.

Preview the intended engine and accelerator, then expand **Runtime options**. Leave runtime options blank for Auto. Only llama.cpp supports manual GPU layer placement. The plan's `tuning_schema` lists valid choices and ranges. Send only those keys in `settings.tuning`; `{}` clears overrides. There is no free-form command line. Clear incompatible choices before switching engines.

- **llama.cpp:** key and value cache (`f16`, `q8_0`, `q4_0`), flash attention, GPU KV offload, generation and prompt threads, decimal CPU affinity mask, logical and physical batch, memory mapping and locking, prompt cache and continuous batching. Physical batch cannot exceed logical. Quantized values need flash attention. Lower precision can reduce accuracy. Linux has NUMA options; CUDA graphs can be disabled on CUDA. On supported GPUs choose automatic placement with a free-memory target (MiB, not a hard cap) **or** CPU placement for expert layers on suitable models. Reasoning budget needs a compatible template; `ngram-simple` speculative decoding uses prompt repetitions, not a downloaded draft model.
- **MLX:** prefix caching or 4/8-bit KV cache, not both. Qwen4 does not support quantized KV cache on MLX; leave `kv_bits` unset. Managed prefix caching does not enable disk persistence.
- **vLLM:** prefix caching, GPU memory percentage and `auto` or `fp8` KV cache. FP8 requires compatible hardware.

## Large downloads and long requests

For reproducibility you can pin a full 40-character lowercase Hugging Face commit. Otherwise the manager records the resolved revision for reuse. For llama.cpp you can specify a repository-relative `.gguf` file and, with pictures enabled, a matching vision projector precision. Check the exact repository, quant and revision before changing formats.

**Where's the download bar?** Open **Local models → Current server**. During a download the bar tracks actual bytes, not time until the server is ready. Checking and verifying files are separate from loading the model and testing it with a short prompt. A cached model can skip the download. Progress disappears after success or error.

**Complete** in **Model inventory** means the files are cached, not that the server started. If Neura rejects the first launch, the private runtime may show **Incomplete**. Keep the model files.

**Accelerator verification.** Older versions showed **Could not verify inference on the selected accelerator**. Check the current error before assuming a mismatch:

- `local_accelerator_unverified`: “The local prompt passed, but llama.cpp did not report the hardware details needed to verify CPU or GPU use.” Missing evidence doesn't prove a driver failure or CPU fallback.
- A mismatch means the runtime reported hardware use that conflicts with your selection. Check **Requested and effective settings**.

Update Neura on the host and retry with the cached model. If needed, test with a smaller window: 8,192 context tokens and 1,024 reply tokens. Neura still needs to verify the selected accelerator before marking the server ready.

For repository selections, **Download weights** stops the managed worker, downloads and checks model files and leaves it stopped. It does not install a runtime or verify generation. Check the inventory for partial files. Retry the same selection to reuse checked files and resume eligible downloads. A complete cache under the configuration directory's `local-inference/<engine>` can avoid downloading weights again. Normal starts can still install or update software or fetch missing files. Offline benchmark restarts require the installed runtime and verified cached files; they don't fetch replacements.

- **Queue** defaults to 0 (reject when full). Set a positive wait in seconds to admit up to 32 waiting requests in arrival order. Wait for both active and queued requests to finish before changing the server.
- **Total request** defaults to four hours for upstream inference, separate from queuing. For streams, **Prompt** allows one hour for response headers, **First token** one hour after headers, then **Idle** five minutes between generation events. The total deadline still wins if earlier. JSON responses use the total, not the streaming timers. Allow enough time in the client and any intermediary too.
- Installation, downloads, startup, model loading and upgrades have [separate timers](DASHBOARD.md#local-inference-api). Raising the chat timeout won't fix a failed load.

## Run and interpret a benchmark

Start a managed model, wait for verified inference and an idle server, and save other work. Open **Local models → Benchmarks**. Trials use synthetic prompts offline and can restart the worker repeatedly. Only that host's local chat is reserved. You can still use Qwen or chat on another ready device. Keep the host awake and Neura running; leaving the page doesn't cancel the job. Large windows can take hours and put other apps under memory pressure.

### Optimize for context

1. Disable memory override. Save any changes and start the server again if needed. For more trials, leave tuning options on Auto. Check the host under **Setup and server actions**.
2. Enter **Target context (tokens)**, the whole window per slot, not the input length. Use an integer from 512 to 1,048,576, at least **Max output**. Leave **Find a fit** off if you need that exact window. An unsupported target won't silently become a smaller recommendation.
3. If a smaller window would help, check **Find a fit**. For example, enter `800000` to allow a measured fit between 500,000 and 800,000 tokens. **500,000 is not a floor**: the result may be smaller, or there may be no verified fit. See how the search works below.
4. Optionally use **Queue installed models** to add up to three different sets of weights. Check the revisions and formats, then choose **Optimize for context** and confirm **Run benchmark** and **Run extended trial**. The active model runs first, then the others in selection order without further prompts. This is one batch on one device, not a recurring job or a distributed test.

**Which models qualify?** Use **Detect hardware** to refresh the inventory. Extra models must be complete, usable and compatible with the active engine, accelerator and saved options. Another alias, location or projector alone doesn't count. Use direct loopback on the host for an existing runtime, Hub cache or local folder. Remote management requires **Manage** on the device link, a Neura-managed runtime and Neura-cached weights throughout. There are no downloads or engine fallbacks during the test. A changed selection, missing files, worker failure or unsafe host can stop the entire batch. A model without a verifiable context can be skipped; check each model's notes.

**How the search works.** Neura needs the model's native context limit, a memory estimate, total and available RAM, and a working tokenizer with reliable token counts. On a discrete GPU it also needs a live free VRAM reading or GPU memory budget. Total VRAM alone isn't enough. With **Find a fit**, each model gets up to six retrieval probes using baseline settings. The first window is capped by the target, native limit and estimated safe size. After failed retrieval the search can halve the window, then refine between a pass and a failure. It never goes below the larger of 512 and Max output. It takes the largest passing probe into tuning. These are not fixed presets or proof of a maximum. Missing or inconsistent token usage, unknown memory, a failed launch or an unavailable tokenizer can't establish a smaller measured fit.

**What gets tuned.** Neura monitors up to six configurations per model at the selected window, including the baseline (current options at that window). It rechecks memory before launch. It can vary unset llama.cpp batch sizes, flash attention, thread counts and automatic GPU layer placement; MLX prefix caching; or vLLM prefix caching and GPU memory percentage. Explicit tuning, accelerator, concurrency and each model's precision stay fixed. One validated trial alone doesn't demonstrate a speedup.

**Long prompts on a Windows Flow Z13.** Choose **Managed → Runtime → llama.cpp** for GGUF. On Windows the Radeon uses **Vulkan**, not ROCm. You don't need PyTorch. Set **Runtime options → Accelerator** to **Vulkan**, preview, save and start. Check for **Vulkan** and **Inference verified** in **Current server**.

The specialized Strix Halo trials require a Ryzen AI Max+ 395, the shared-memory Radeon 8060S as the **only** detected Vulkan device and a verified llama.cpp worker running on Vulkan. Auto can fall back to CPU, which doesn't qualify.

To allow full-offload trials, leave **GPU layers** at −1 (Auto) and **GPU reserve** and **Expert layers on CPU** unset where offered. Neura needs room in memory and the total layer count reported by llama.cpp, not an estimate from the model layout. Vulkan alone doesn't guarantee full offload. Check **Actual GPU layers** in the results.

The CPU and GPU share RAM. Don't add the GPU budget to system memory. **Proxy host** shows memory speed when known (e.g. 8000 MT/s), not measured bandwidth or predicted prompt speed. Neura doesn't change BIOS settings.

**What wins.** Each eligible trial must pass [retrieval](#test-retrieval) again. Neura then grades four short answers from the model: reversing labels, producing typed JSON, arithmetic and a two-step lookup. It requests temperature zero, thinking off and up to 64 output tokens per check. An invalid or interrupted response isn't a graded answer. At least one check must pass and three short single-stream speed runs must yield measurements. More correct answers win. For the matched Strix Halo setup at a **tested window of 32,768 tokens or more**, faster long-prompt input breaks ties if every validated setting for that model has a valid rate. Otherwise, and for remaining ties, Neura uses median generation speed on the three short prompts. These checks don't establish general accuracy, long-context reasoning or performance under concurrent load.

**Long input** is the verified prompt token count divided by the wait for the retrieval request's first token (**First token (long)**, converted to seconds). **Long prompt (engine)** measures prompt processing alone and requires engine timings. Compare the same model and window: faster short replies don't always mean a shorter wait for a long prompt.

**Compare before applying.** In **Model comparison**, check each model's tested window, retained prompt, individual answers' pass/fail marks, first-token time, speed and memory peaks. The batch ranks comparable results at the same tested window. Different fitted windows aren't a head-to-head ranking. **Choose up to 4 optimizer trials** compares individual rows, including earlier runs. Extra models in the current batch can show **Compare only** even when their results are fresh. **Stale · compare only** marks results that no longer match the current setup. Neither can be applied.

Neura checks host resources before trying to restore the original worker after the batch. If conditions are still critical, it leaves the worker stopped. Saved settings stay unchanged. Check the host and restart the worker manually when safe. **Apply recommendation** is separate consent, only for a changed configuration of the original model from the current completed optimization. Check the fitted window and resolved engine and accelerator, which can replace Auto. Match the reviewed target and **Find a fit** choice in the form. Applying restarts offline and saves only after startup verification; it doesn't repeat the benchmark. Check status afterward. To adopt a different model, select and start it separately and optimize it as the active model. After restarting Neura, run again to get an applicable recommendation.

### Measure one objective
1. Select an objective and **Run benchmark**. **Find Maximum Performance** selects generation speed; **Find Maximum Context** selects context retention. These shortcuts don't use the optimizer target or model queue and don't establish a maximum.
2. Compare the trial settings and results. A generation trial can compare eligible llama.cpp GPU placements and CPU. Throughput can compare the current setting and 1, 2 or 4 concurrent requests. Short prompts request up to 128 output tokens. Sustained performance requires extended consent and ranks the slowest of three consecutive workloads per trial. **Quality** reports nominal weight bits where known; **Model size** estimates weight size. Neither measures answer quality or compares different checkpoints.
3. **Apply recommendation** is separate consent. It tries the settings offline and saves only after startup checks pass. It attempts to restore the previous worker on failure. Stale rows are not recommendations: rerun after hardware, driver, runtime, revision or settings changes.

Time to first token and generation speed are per-stream averages. Generation speed excludes the initial wait; throughput divides total output tokens by elapsed batch time. Prompt speed and cache hits need runtime evidence. Power efficiency divides throughput by mean reported watts, not necessarily whole-machine power. Sampled peaks can miss spikes. **Recent performance** instead measures ordinary requests, including the initial wait in output speed. No hardware result is implied by these examples.

### Test retrieval

The separate **Context retention** objective in the dashboard tries eligible windows from 8K, 32K, 64K, 128K, 256K, 512K and 1M within the known native limit, stopping on failed retention. A non-extended API check tests only the configured window up to 8,192 tokens. Both this objective and optimization need `/tokenize` on vLLM or llama.cpp (also `/apply-template` on llama.cpp), or `/v1/responses/input_tokens` where available on MLX-VLM. If tokenization is unavailable or differs from reported chat usage, retrieval isn't verified.

The test reserves the smallest of Max output, 128 tokens and one eighth of the window for the reply. It calibrates a synthetic prompt to within 2% or 12 tokens (whichever is larger) below the remaining budget. Success requires matching prompt usage, a completed answer and the exact random codes from the beginning, middle and end in order. One pass shows retrieval on that prompt, not reliable reasoning across every position or a guarantee that a full 1M-token input fits.

### Cancel and recover

Use **Cancel benchmark**, not a page reload. Wait for cleanup and check the original worker's state. Already recorded trials can remain. The monitor can stop trials on critical memory pressure or temperature, or swap growth of at least 1 GiB. This is not protection against every out-of-memory event. Extended trials can make the host unresponsive.

If restoration fails, check disk, cached files, drivers and free memory. **Restart server** retries saved settings. When the saved runtime and weights IDs match, **Restore last setup** replaces them with the last verified managed configuration and starts it with autostart, automatic updates and memory override disabled. This is not a backup of binaries or weights. For an interrupted install or download use **Stop server** and review [installation recovery](PROVIDERS.md#install-update-and-recover).

## Private devices

Use the Mac as the **hub** (where you chat) and the Z13 as the **host** (where the model runs), or swap them. The host owns its model, files, queue and settings. Model access is optional and one-way. Pairing doesn't copy models or synchronize chats.

### Pair in the app

Open Neura directly on both computers and go to **Local models → Devices**. No terminal, configuration edits or reverse proxy needed. Use trusted Wi-Fi, Ethernet or a VPN with reachable private IPv4 addresses (`10.0.0.0/8`, `172.16.0.0/12` or `192.168.0.0/16`). If prompted, allow local network access and incoming connections on the trusted private network only.

1. **Z13:** Choose **Pair with another Neura instance**. Check **Device name** and **Network address**. If Automatic picks the wrong adapter, choose the address the Mac can reach.
2. Choose the minimum access below. Select **Create code**, review the confirmation and **Copy code** before leaving the tab. Transfer it privately. Anyone with this code can pair once within five minutes and keep access until revoked. **Cancel code** invalidates an unused code; leaving the tab only hides it.
3. **Mac:** Choose **Add device**, paste the complete code into **One-time code**, check **Hub display name** and select **Connect device**. Only accept a code from a host you trust with your conversations.
4. Check **Added to this hub** on the Mac and **Can access this computer** on the Z13. For model access in both directions, repeat with the roles reversed. [MCP tools](#share-mcp-tools) can go either way over one pairing.

| Access on the host | What the hub can do |
| --- | --- |
| View only (all options off) | See hardware, model status, workload and recent performance. |
| **Chat inference** | Send prompts, history and supported inputs to a verified, running managed model. |
| **Automatic** | Also allow the host in explicit automatic placement requests. Requires **Chat inference**; doesn't reroute ordinary chats. |
| **Manage** | Change managed settings, download models, install runtimes, start or stop workers and run benchmarks. Independent of chat permission. |

Trust everyone with access to the hub to use these permissions. Neura listens on one selected private address, never a wildcard, and pins the host's TLS certificate. No cloud relay or network discovery. Don't forward ports or expose the dashboard, API, MCP or engine to the internet. Protect the `local-pairing` directory in Neura's settings: it can contain credentials and a private key.

### Share MCP tools

Keep Neura running on both computers. Open each dashboard locally and reuse the [app pairing](#pair-in-the-app). View only is enough. As hub, the Mac mini polls the Z13 for calls over the pinned TLS link. No extra listener or URL is needed. Sharing is **off by default**, independent of **Manage**, **Chat inference** and [Qwen web sharing](#qwen-on-separate-computers).

**Trust both computers and their users.** You're authorizing the Z13 to run tools that may have broad access on the Mac. Neura doesn't copy settings or relay downstream credentials. Arguments may send parts of your task to the Mac. Descriptions, schemas and results go to the Z13 and its selected local model. Keep secrets out of tool data.

1. **Z13:** In **Local models → Managed**, choose **Qwen4 35B Uncensored**. Check **Advanced safety → Allow tool calls**, save and start the server. Wait for **Inference verified** and check the ID `local/qwen4-35b-uncensored`.
2. **Mac mini:** Open **MCP → Downstream servers**. On an enabled server choose **Show tools**. Start with one read-only tool you trust. Check **Allowed** and **Always allow**. This lets the tool run without asking you, including for local agents.
3. **Mac mini:** In **MCP → Share MCP tools**, choose the Z13 and the server. Choose **Preview tools → Start and preview**. Select just the tools to share, choose **Save sharing** and confirm. This replaces that server's selection for the Z13. Repeat per server. You can't share another device's tools.
4. **Z13:** Open **MCP → Tools from paired devices**, choose **Refresh tools** and select the Mac. Tick the server for this run and check the local model. Enter a **Task**, such as “Use the clock tool to tell me the time on the Mac” if you shared one. Choose **Run with tools**, review and confirm. Check the answer for **Calls** or **No tools called**.

Ordinary **Chat** doesn't use shared tools; a [loopback MCP client](GUIDE.md#use-paired-tools-with-a-local-model) can request them explicitly.

**Stop sharing:** On the Mac, select the Z13 under **Share MCP tools**, choose **Revoke** beside the server and confirm. The devices stay paired. Neither revocation nor **Cancel run** can undo calls already sent. Check **Tool activity** on both computers before retrying.

**After changes:** Saved grants survive a restart. Pending tasks and previews don't. Wait for the managed model to be ready and free, then **Refresh tools**. If a server's settings, approvals or tool definition changed, preview and save again on the Mac. Review the new selection on the Z13; old server keys won't work after a grant changes.

### Qwen on separate computers

**Pairing alone doesn't grant Qwen access.** You can still sign in separately on each computer, with different accounts if you like. To use the Flow Z13's Qwen web account from the Mac, sign in on the Z13 only. The Mac doesn't need a copy of that login or a local model.

1. Once the release with **Qwen on paired devices** is available, update and restart Neura on both computers. Open each dashboard directly on its own computer, not through the WireGuard dashboard or a relay. If the Mac is already paired as the hub and the Z13 as the host, keep that pairing. Otherwise [pair in the app](#pair-in-the-app). View only is enough to start.
2. **Z13:** Open **Accounts → Qwen on paired devices → Share from this computer**. Find the Mac by name and device ID. Under **Choose web account**, select an enabled, signed-in browser account (the default is fine). Keep that account's browser running on the Z13. Choose **Share Qwen**, check the hub and account and confirm. This is off by default for each hub, independent of **Chat inference**, **Automatic** and **Manage**.
3. **Mac:** In **Accounts → Qwen on paired devices**, choose **Refresh sharing**. Under **Chat through another computer**, choose **Chat** beside the Z13. Or open **Chat → Qwen on device** and choose the Z13. Check the device and web model, then choose **Start chat**.

Neura doesn't copy existing chat history between computers. Each **Send** passes the full text of this separate dialog to the Z13 for a new request to Qwen. You can paste URLs as plain text, but Neura won't look them up or fetch links. You can't attach files or URLs. The reply comes back as plain text. This uses the Z13 account's quota. Its Qwen memory and personalization may affect replies. [Share only with a hub you trust](ACCOUNTS.md#qwen-on-paired-devices). Closing the dialog clears it on the Mac, not at Qwen.

To stop sharing just Qwen, choose **Revoke** beside the Mac in **Share from this computer** on the Z13 and confirm. The devices stay paired. If the Mac shows **Offline** or **Not shared**, check that both apps are running, check the login and sharing on the Z13, then **Refresh sharing** on the Mac.

**Verification alerts** are separate. The Mac can't act on a captcha on the Z13.

To see when the Z13 needs you, open **Settings → Phone alerts** on the Z13 and enable `QWEN_PROXY_SHARE_VERIFICATION` (off by default). **Every hub paired in the app**, including view-only hubs, can then see whether a captcha needs a person on the Z13's card under **Local models → Devices**. No account email or session is shared. Complete the captcha in the Z13's browser.

[Phone notifications](GUIDE.md#mobile-alerts-with-ntfy) are independent. Set up ntfy on each computer that should send alerts.

### Reconnect or remove access

Pairings survive restarts. Keep both computers awake and Neura running. The host retries its saved address and port; the dashboard checks status again. Use **Refresh devices** after a network interruption. This doesn't resend an interrupted chat or start a stopped model.

- **After a reboot:** Optionally enable **Overview → Neura app → Launch at Login** on both computers. To load a tested managed model automatically, separately enable **Start when Neura starts** in the host's managed settings and save. Otherwise start the model yourself.
- **Change or end access:** On the host, under **Can access this computer**, choose **Edit permissions** or **Revoke**. On the hub, choose **Forget** under **Added to this hub** to remove the saved connection. Forgetting alone does **not** revoke access. Check both lists after a failed or interrupted pairing; revoke any unexpected entry.
- **Still offline?** Check the private network, firewall and host address. If the host's address changed permanently, revoke all inbound pairings there before changing the sharing address. Forget the old entry on each hub, then pair again with fresh codes. A stable address avoids this step.

### Provision a peer

Manual alternative for administrators. Skip this section for app pairing.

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

Use up to 32 destinations total, including app pairings, with unique IDs, endpoints and tokens. IDs use lowercase letters and digits with single separating hyphens, up to 64 characters; `here`, `auto`, `self` and `local` are reserved. Use HTTPS with a literal RFC 1918 IPv4 address and explicit port, no path. Token variable names start with `NEURA_LOCAL_DEVICE_` or `QWEN_PROXY_LOCAL_DEVICE_` followed by 1–64 uppercase letters, digits or underscores. All flags default false. Both the hub flag and corresponding peer scope must permit an operation.

### Select a device

In **Local models → Devices**, **Refresh devices** contacts configured peers for status, including hardware and workload. Online is not the same as verified inference. Graphs show CPU, GPU and RAM by refresh, and output speed (including the initial wait), first token and total time by request for the current model. Newest readings are on the right. Missing measurements aren't zero.

**Chat → Local** lists eligible models under **Remote** by device. Select the intended device and model for a conversation. If it's missing, check **Chat inference**, managed model verification and whether a benchmark is running. Changing devices starts a new conversation after confirmation. Select the remote destination again after a reload.

**Setup and server actions** selects the management target for this tab. Save other work before switching: the dashboard reloads. Check the target before confirming any action. Remote setup supports Managed or Off, not Connect. Use the host itself for installed runtime or weight selections and removal. Switching the setup target does not select a Chat destination or change API defaults.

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

For automatic placement, enable **Automatic** alongside **Chat inference** (manual peers: `allow_automatic` and the `automatic` scope alongside inference). Run matching single-objective benchmarks on the intended devices. Optimizer trials don't supply routing measurements. Replace the device selection headers with these. This authorizes either the hub (`here`) or `studio` for this request only:

```http
X-Local-Route: latency
X-Local-Allow: here,studio
X-Local-Bindings: studio:<studio-binding>
```

`auto` estimates completion time from latency, first token and generation speed. Other goals are `latency` (first response), `generation`, `throughput`, `context` (verified retrieval covering the estimated prompt), `power` and `quality` (nominal GGUF weight precision, **not** accuracy). Automatic selection checks compatibility, current trial evidence, host pressure, capacity and load. Use matching model builds; only the precision goal can compare different GGUF quants. Explicit selection needs no benchmark. Neither mode splits a prompt across devices.

The hub can check status across the roster, but sends the inference payload, including any history and tool data, to one selected destination only. No automatic retry elsewhere. For `local_devices` check the file and environment; for `forbidden` check both grants. For `local_device` check readiness, available slots, builds and measurements. For `local_peer` check the VPN, certificate pin, headers and peer state. A broken stream or timeout doesn't prove non-delivery: check before retrying.
