# Neura local models: tuning, measurements and devices

Open **Local models** at `http://127.0.0.1:8090/ui#local` on the computer running Neura (adjust the port if needed). **Connect** uses an OpenAI-compatible server you already run there. Neura enforces request limits; you manage that server. **Managed** lets Neura start and stop a chat worker, including with software and files you already have. Startup checks, runtime options and benchmarks below are for Managed. See also [setup and supported platforms](PROVIDERS.md#local-inference).

## Reuse an installed model

**No private copy** means Neura hasn't installed that chat runtime in its own directory. It says nothing about your other installations. **Settings → Models & answers → Local assistance** runs a separate helper for web reply repair and review. A ready helper is not a ready `local/…` chat model. You can reuse its installation, not take over its running process.

1. To reuse the helper's runtime, choose **Turn off** (or **Stop** during startup) in Local assistance first. This keeps the files. Don't run two copies just to check whether a model is installed.
2. In **Local models**, save or discard pending edits. Choose **Detect hardware** under **Host activity**. Check **Proxy host → Detection details** for software, then **Model inventory** for weights. Detection reads local files; it doesn't start the detected programs or test generation.
3. Choose **Use model** on the desired revision and format. This loads a [draft for that model](#switch-managed-models). Check **Runtime source** separately: select a trusted MLX-VLM installation for MLX weights or `llama-server` for GGUF. The selector appears when there are usable alternatives or a saved selection. **Neura-managed** can install a private runtime instead.
4. For a first try on a 64 GB M5 Pro, start with a small model, Auto accelerator, 8,192 context tokens, 1,024 reply tokens and one request at a time. **Preview plan**, review the memory estimate, software and downloads, then **Save changes** and start the server. Saving alone doesn't launch it. Wait for verified inference, then try **Chat → Local** or a [short request](PROVIDERS.md#local-requests).

Runtime and weights are independent. Neura doesn't install or update a selected existing runtime. A **Hugging Face cache** or **Local folder** selection uses those files in place, rechecks them and available checksums offline, and fails rather than downloading replacements. A **Neura cache** selection can fetch missing files again. If files or software change, detect and select again. **Use repository instead** releases the file selection; check the repository before starting, especially if the old label came from a folder name.

**Why is the same GGUF listed twice?** Expand **File names** and compare the revision and quantization. Two **Managed by Neura** entries can use the same weights: choose **Text only** for text, or **Vision** with the extra projector for pictures. These are two selections, not necessarily two copies on disk. Don't add their sizes or remove one just to clear a duplicate. Neura can refuse removal when files are shared.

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

In **Host activity**, **Whole host** includes the operating system and all apps. On macOS, **Whole Mac** estimates used memory as total RAM minus free and inactive pages. Activity Monitor groups memory differently. **Neura server only** shows resident memory (RSS in MiB) already in the host total. It excludes separate chat workers and the repair helper. Neither figure measures the model alone.

On a unified-memory computer such as the Windows Flow Z13, expand **Host readings and chat runtime**. **Shared GPU memory** is system RAM used by the GPU across the host, not dedicated VRAM or extra capacity. Don't add it, its benchmark peak or the GPU budget to RAM. The budget is a limit for planning, not measured usage.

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

### Switch managed models

On the host, wait for an idle server and save or discard pending edits. In **Local models → Managed**, choosing a built-in preset or **Use model** loads its saved settings if there's one match. Otherwise the draft starts with defaults, not the previous model's tuning. To pick a specific setup, choose it under **Saved model configurations** and select **Load settings**. Check the engine, revision, quantization and files. Changed installations may need [detection](#what-detection-covers) again.

Loading changes only **Quick setup**, with autostart, automatic updates and memory override off. **Preview plan**, then **Save changes** to switch. Changing the saved setup stops the managed worker; choose **Start server** separately. Neura remembers each model's settings across restarts but manages one chat worker at a time. Reloading the page drops unsaved edits and shows the last saved setup.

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

### Follow a run

Choose **Benchmarks · Running** at the top of **Local models** to jump back to the live view. Check the host, model, window and requested settings. The highlighted stage shows whether Neura is loading, calibrating a prompt, testing retention or doing other work. Stages can repeat or be skipped. **Checks** and **Generate** count individual checks and repetitions, not tokens. **Host now** plots CPU and GPU across the host by refresh, newest on the right. The separate host means cover only long-prompt inference, including prompt processing.

- **Run elapsed** covers the whole job. **In this stage** times the current step. The bar counts finished probes, screens or trials in this phase, not passes, tokens or time. Counts restart for each phase and queued model. **Variable length** means “up to”: a fit search can stop early and a Quick final may have no eligible challenger.
- **Est. phase remaining** and **Est. finish · local** cover only this model's current phase, using your browser's clock for the finish time. A Quick screen estimate excludes final validation. Neither estimate includes later models or restoring the original server. Wait for cleanup even after the last trial.
- Check the timing sample count. Neura averages comparable trials newly measured in this phase, not saved results. **Not available** is normal before a usable sample, during a fit search or when a trial takes longer than the average. Older hosts may report only basic progress. Missing timing doesn't mean the job has stalled.

### Optimize for context

1. Disable memory override. Save any changes and start the server again if needed. For more trials, leave tuning options on Auto. Check the host under **Setup and server actions**.
2. Enter **Target context (tokens)**, the whole window per slot, not the input length. Use an integer from 512 to 1,048,576, at least **Max output**. Leave **Find a fit** off if you need that exact window. An unsupported target won't silently become a smaller recommendation.
3. If a smaller window would help, check **Find a fit**. For example, `800000` sets an upper bound, not a guaranteed fit. Neura might verify fewer than 500,000 tokens or find no fit.
4. Choose any options below (all off by default). Expand **Compare installed models** to queue up to three other sets of weights. Check revisions and formats.
5. Choose **Optimize for context** and confirm **Run benchmark** and **Run extended trial**. The active model runs first, then the queue in order on the same host. If options are unavailable on a paired device, check its Neura version.

| Option | When to use it |
|---|---|
| **Quick screen** | Choose **32K** or **64K**, at least **Max output** but below the target. Neura screens up to six settings per model at that size. Only the baseline and best eligible challenger (if any) go to final validation at the target or measured fit. A screen alone can't win. If the fit is no larger than the screen, Neura uses regular trials instead. Leave off to test up to six settings at full size. |
| **Tune KV precision** | On llama.cpp, leave flash attention on Auto or On. This lets trials override even manually set key/value precision. They can compare `f16/f16`, `q8_0/q8_0`, `q8_0/q4_0` and `q4_0/q4_0` within the six settings. The runtime must confirm changed precision and, for quantized values, flash attention. Lower precision can save RAM but hurt accuracy. |
| **Resume saved trials** | After a failure, [recover the worker](#cancel-and-recover) and repeat the same run. This allows Neura to reuse completed measurements, not an interrupted prompt. Leave off for fresh measurements. |

**Which models qualify?** Use **Detect hardware** to refresh the inventory. Extra models must be complete, usable and compatible with the active engine, accelerator and saved options. Another alias, location or projector alone doesn't count. Use direct loopback on the host for an existing runtime, Hub cache or local folder. Remote management requires **Manage** on the device link, a Neura-managed runtime and Neura-cached weights throughout. There are no downloads or engine fallbacks during the test. A changed selection, missing files, worker failure or unsafe host can stop the entire batch. A model without a verifiable context can be skipped; check each model's notes.

**How the search works.** Neura needs the model's native context limit, a memory estimate, total and available RAM, and a working tokenizer with reliable token counts. On a discrete GPU it also needs a live free VRAM reading or GPU memory budget. Total VRAM alone isn't enough. With **Find a fit**, each model gets up to six retrieval probes using baseline settings. The first window is capped by the target, native limit and estimated safe size. After failed retrieval the search can halve the window, then refine between a pass and a failure. It never goes below the larger of 512 and Max output. The largest passing probe sets the window for the final comparison. These are not fixed presets or proof of a maximum. Missing or inconsistent token usage, unknown memory, a failed launch or an unavailable tokenizer can't establish a smaller measured fit.

**What gets tuned.** The six-setting limit includes the baseline (current options at the tested window). Fit probes are separate. Neura rechecks memory before launch. It can vary unset llama.cpp batch sizes, flash attention, thread counts and automatic GPU layer placement; MLX prefix caching; or vLLM prefix caching and GPU memory percentage. The accelerator, concurrency and weight quantization stay fixed. One validated trial alone doesn't demonstrate a speedup.

**Long prompts on a Windows Flow Z13.** Choose **Managed → Runtime → llama.cpp** for GGUF. On Windows the Radeon uses **Vulkan**, not ROCm. You don't need PyTorch. Set **Runtime options → Accelerator** to **Vulkan**, preview, save and start. Check for **Vulkan** and **Inference verified** in **Current server**.

The specialized Strix Halo trials require a Ryzen AI Max+ 395, the shared-memory Radeon 8060S as the **only** detected Vulkan device and a verified llama.cpp worker running on Vulkan. Auto can fall back to CPU, which doesn't qualify.

To allow full-offload trials, leave **GPU layers** at −1 (Auto) and **GPU reserve** and **Expert layers on CPU** unset where offered. Neura needs room in memory and the total layer count reported by llama.cpp, not an estimate from the model layout. Vulkan alone doesn't guarantee full offload. Check **Actual GPU layers** in the results.

The CPU and GPU [share RAM](#read-memory-usage). **Proxy host** shows memory speed when known (e.g. 8000 MT/s), not measured bandwidth or predicted prompt speed. Neura doesn't change BIOS settings.

**What wins.** A recommendation needs a passing [retrieval test](#test-retrieval) at the final window. Neura then grades four short answers from the model: reversing labels, producing typed JSON, arithmetic and a two-step lookup. It requests temperature zero, thinking off and up to 64 output tokens per check. An invalid or interrupted response isn't a graded answer. At least one check must pass and three short single-stream speed runs must yield measurements. More correct answers win. For the matched Strix Halo setup at a **tested window of 32,768 tokens or more**, faster long-prompt input breaks ties if every validated setting for that model has a valid rate. Otherwise, and for remaining ties, Neura uses median generation speed on the three short prompts. These checks don't establish general accuracy, long-context reasoning or performance under concurrent load.

**Long input** is the verified prompt token count divided by the wait for the retrieval request's first token (**First token (long)**, converted to seconds). **Long prompt (engine)** measures prompt processing alone and requires engine timings. Compare the same model and window: faster short replies don't always mean a shorter wait for a long prompt.

**Flow Z13: why does GPU use jump to 20–30% then drop to zero?** On the Windows Radeon, **Host activity** shows the busiest GPU engine across all apps, not a dedicated compute graph or the model alone. Short bursts can fall between samples. The GPU can sit idle while Neura loads weights, calibrates the prompt with the tokenizer or unloads a worker. A dip alone doesn't show a CPU fallback.

Check the [CPU and GPU averages and sample counts](DASHBOARD.md#local-inference-api) during the long retrieval request, not just a single refresh. These are still host readings. Compare **Actual GPU layers** and **Long input** across validated trials of the same model at the same tested window. Higher utilization alone doesn't mean faster input. There's no guaranteed GPU percentage or need to force all CPU cores.

### Compare before applying

1. In **Trial history**, set **Show** to **Optimizer finals** to exclude preliminary screens, or **Current optimizer run** to inspect this batch. Choose a **Metric** such as **Long input**, then **Sort** by that metric or newest first. Expand a row for settings, measurements and checks. Sorting doesn't pick a winner.
2. Tick two to four optimizer rows and choose **Compare selected**. Changing the filter keeps hidden selections; **Clear selection** removes them too. For a shortcut, use **Compare with baseline** on a recommendation or **Compare top vs baseline** in **Model comparison** when offered. **Use batch results** returns to the automatic comparison by model.
3. Read the columns in selection order. For comparable trials, **Reference** marks the baseline if exactly one is selected, otherwise the first column. A minus sign means less, which is better for latency and memory use. Check **Configuration differences** against actual GPU layers and KV precision. Compare retained prompt, checks passed, speed, first-token time and memory peaks. **Best** marks one metric, not the recommendation.

**Not directly comparable** explains why Neura omits relative changes, for example when tested windows differ. Preliminary screens, extra models and stale trials can't be applied as recommendations.

Neura checks host resources before restoring the original worker. If conditions remain critical, the worker stays stopped. [Restart when safe](#cancel-and-recover). Saved settings stay unchanged.

**Apply recommendation** is separate consent, only for a changed configuration of the active model from the current completed run. Keep the target and options as reviewed. Check the fitted window, cache precision and resolved engine and accelerator, which can replace Auto. Applying restarts offline and saves only after startup verification; it doesn't repeat the benchmark. To adopt another model, start it separately and optimize it as the active model. After restarting Neura, run again for an applicable recommendation.

### Load settings from a trial

1. On the computer that ran the test, open **Local models → Benchmarks**. Wait for the host to be idle and save or discard other edits. Use the direct loopback dashboard for both trial drafts and [saved model configurations](#switch-managed-models), not a WireGuard dashboard or a paired device's management view.
2. Choose **Load settings** inside a **Trial history** row or at the top of a comparison column. A validated full trial can qualify even if stale or not the winner (**Draft only**). Failed trials, preliminary screens and MCP readiness don't qualify. If Neura can't identify the model or installation, refresh detection and review again.
3. Check the model, revision, tested context and tuning in **Quick setup**. These are **requested** settings: for example, `q8_0/q8_0` doesn't prove the runtime used it. Check **Actual KV** for reported precision; missing means unknown. Recheck the fit on today's hardware.

Loading doesn't save, restart or approve a recommendation. Choose **Preview plan**, **Save changes**, then **Start server** to use the draft. Check **Requested and effective settings** after launch.

### Measure one objective

1. Select an objective and **Run benchmark**. **Find Maximum Performance** selects generation speed; **Find Maximum Context** selects context retention. These shortcuts don't use the optimizer target or model queue and don't establish a maximum.
2. Compare the trial settings and results. A generation trial can compare eligible llama.cpp GPU placements and CPU. Throughput can compare the current setting and 1, 2 or 4 concurrent requests. Short prompts request up to 128 output tokens. Sustained performance requires extended consent and ranks the slowest of three consecutive workloads per trial. **Quality** reports nominal weight bits where known; **Model size** estimates weight size. Neither measures answer quality or compares different checkpoints.
3. If offered, **Apply recommendation** is separate consent. It tries the settings offline and saves only after startup checks pass. It attempts to restore the previous worker on failure. Stale rows are not recommendations: rerun after hardware, driver, runtime, revision or settings changes.

Time to first token and generation speed are per-stream averages. Generation speed excludes the initial wait; throughput divides total output tokens by elapsed batch time. Prompt speed and cache hits need runtime evidence. Power efficiency divides throughput by mean reported watts, not necessarily whole-machine power. Sampled peaks can miss spikes. **Recent performance** instead measures ordinary requests, including the initial wait in output speed. No hardware result is implied by these examples.

### Check MCP readiness

In **Managed → Advanced safety**, enable **Allow tool calls**, save and start the model. Once verified and idle, open **Benchmarks**, select **MCP readiness** and choose **Run benchmark**. This is separate from optimization. No pairing or MCP setup is needed.

Under **Trial history**, expand the result to see five checks: choosing the right tool, supplying correctly typed arguments, nesting JSON, requesting two calls in one reply and using a simulated result in a follow-up. Neura checks native calls, not descriptions of calls. **No tools run and there is nothing to apply.** Even 5/5 doesn't test real servers, permissions or [paired tool sharing](#share-mcp-tools).

### Test retrieval

The separate **Context retention** objective in the dashboard tries eligible windows from 8K, 32K, 64K, 128K, 256K, 512K and 1M within the known native limit, stopping on failed retention. A non-extended API check tests only the configured window up to 8,192 tokens. Both this objective and optimization need `/tokenize` on vLLM or llama.cpp (also `/apply-template` on llama.cpp), or `/v1/responses/input_tokens` where available on MLX-VLM. If tokenization is unavailable or differs from reported chat usage, retrieval isn't verified.

The test reserves the smallest of Max output, 128 tokens and one eighth of the window for the reply. It calibrates a synthetic prompt to within 2% or 12 tokens (whichever is larger) below the remaining budget. Success requires matching prompt usage, a completed answer and the exact random codes from the beginning, middle and end in order. One pass shows retrieval on that prompt, not reliable reasoning across every position or a guarantee that a full 1M-token input fits.

### Cancel and recover

Use **Cancel benchmark**, not a page reload. Wait for cleanup and check the original worker's state. Already recorded trials can remain. The monitor can stop trials on critical memory pressure or temperature, or swap growth of at least 1 GiB. This is not protection against every out-of-memory event. Extended trials can make the host unresponsive.

**Windows:** Large GPU allocations can take time to release. Neura waits for its worker processes to exit and retries temporary folder cleanup. If a request times out, check **Current server** first. Wait while stopping. A `local_stop` error tells you whether exit is unconfirmed or cleanup is pending after exit. Choose **Stop server** again to retry before starting another worker. Don't delete cached files or end other servers.

If restoration fails, check disk, cached files, drivers and free memory. **Restart server** retries saved settings. When the saved runtime and weights IDs match, **Restore last setup** replaces them with the last verified managed configuration and starts it with autostart, automatic updates and memory override disabled. This is not a backup of binaries or weights. For an interrupted install or download use **Stop server** and review [installation recovery](PROVIDERS.md#install-update-and-recover).

**To resume an optimization:**

1. Wait for the original managed setup to be verified and idle. Use the same host and access method, model revision, runtime, accelerator and saved settings.
2. Repeat the target, fit choice, screen size, KV option and model queue in the same order. Check **Resume saved trials** and confirm **Optimize for context** again.
3. Check **Reused** in progress and **Reused from** on individual rows. Neura takes only validated, exact matches from the newest compatible run. It doesn't fill gaps with older successes. From a run predating these options, only an exact full-window baseline for the active model can qualify. A matching baseline that still fits can also let Neura skip the fit search. Missing or failed trials need new measurements.

## Private devices

Use the Mac as the **hub** (where you chat) and the Z13 as the **host** (where the model runs), or swap them. The host owns its model, files, queue and settings. Model access is optional and one-way. Pairing doesn't copy models or synchronize chats.

### Pair in the app

Open Neura directly on both computers and go to **Local models → Devices**. No terminal, configuration edits or reverse proxy needed. Use trusted Wi-Fi, Ethernet or a VPN with reachable private IPv4 addresses (`10.0.0.0/8`, `172.16.0.0/12` or `192.168.0.0/16`). If prompted, allow local network access and incoming connections on the trusted private network only.

1. **Z13:** Choose **Pair with another Neura instance**. Check **Device name** and **Network address**. If Automatic picks the wrong adapter, choose the address the Mac can reach.
2. Choose the minimum access below. Select **Create code**, review the confirmation and **Copy code** before leaving the tab. Transfer it privately. Anyone with this code can pair once within five minutes and keep access until revoked. **Cancel code** invalidates an unused code; leaving the tab only hides it.
3. **Mac:** Choose **Add device**, paste the complete code into **One-time code**, check **Hub display name** and select **Connect device**. Only accept a code from a host you trust with your conversations.
4. Check **Added to this hub** on the Mac and **Can access this computer** on the Z13. For model access in both directions, repeat with the roles reversed. You can [copy an MCP server](#copy-an-mcp-server) or [share tools](#share-mcp-tools) in either direction over one pairing.

| Access on the host | What the hub can do |
| --- | --- |
| View only (all options off) | See hardware, model status, workload and recent performance. |
| **Chat inference** | Send prompts, history and supported inputs to a verified, running managed model. |
| **Automatic** | Also allow the host in explicit automatic placement requests. Requires **Chat inference**; doesn't reroute ordinary chats. |
| **Manage** | Change managed settings, download models, install runtimes, start or stop workers and run benchmarks. Independent of chat permission. |

Trust everyone with access to the hub to use these permissions. Neura listens on one selected private address, never a wildcard, and pins the host's TLS certificate. No cloud relay or network discovery. Don't forward ports or expose the dashboard, API, MCP or engine to the internet. Protect the `local-pairing` directory in Neura's settings: it can contain credentials and a private key.

These permissions are for local models only. None of them lets the hub use a [Qwen account](#qwen-on-separate-computers) or an MCP tool of the host.

### Copy an MCP server

**Share** copies the configuration so the Z13 can use the server independently. Open Neura directly on each computer. Use an existing [app pairing](#pair-in-the-app) or pair over the Z13's reachable private IP, for example its WireGuard address. **View only** is enough. You don't need to expose either dashboard over WireGuard.

1. **Mac → MCP → Downstream servers.** Choose **Share** even if the server is disabled. The copy doesn't inherit that setting. Select the Z13 under **Send to**. Check the device ID and everything in the preview for private data before choosing **Send copy**. Neura sends environment variable and header **names**, not values.
2. **Z13 → MCP.** Choose **Review & add** or **Dismiss**. Each device pair can have up to four pending offers. Finish within **15 minutes** of sending. If the connection drops, the review stays disabled until Neura can verify the offer again. Verify the sender and choose a name not already in use. For stdio, check the command, arguments and working directory. Replace Mac paths with Windows paths and install any missing programs or dependencies separately. For HTTP or SSE, verify the URL is reachable from the Z13 (`localhost` now means the Z13). Supply missing values locally only if you trust the target.
3. Choose **Add server** in the review form. This creates the ordinary local entry; don't add it again. Copying doesn't install or start anything. **Show tools** starts the program or connects to the URL. As with a new server, **Allow** covers all tools and **Always allow** covers none. Review [permissions](GUIDE.md#let-qwen-use-tools) before using `qwen_agent`. The 256-tool remote grant limit doesn't apply.

Neura can refuse secret-looking arguments, shell commands, URLs with credentials, queries or fragments, and [unsupported names or keys](DASHBOARD.md#mcp-server-copies). If the offer expires, send a fresh copy. After saving, the Mac can't update or revoke the copy. The Z13 needs no connection to Neura on the Mac, though an HTTP or SSE service must still be reachable.

### Share MCP tools

Choose **Share tools** to run tools on the Mac for a task on the Z13 without copying the server. Keep Neura open locally on both. One [app pairing](#pair-in-the-app) with **View only** is enough. The Mac polls the Z13 over pinned TLS. Pairing doesn't share the dashboard or require [WireGuard](GUIDE.md#wireguard).

No tools are shared by default, even with **Manage**, **Chat inference** or [Qwen sharing](#qwen-on-separate-computers). On the Mac, open **MCP → Share MCP tools** and select the Z13 under **Share with** to review its saved tools.

**Trust both computers and their users.** The Z13 can read or change Mac data through tools without asking each time. Arguments may send task details to the Mac. Descriptions, schemas and results go to the Z13 and its model. Neura doesn't copy settings or relay server credentials. Keep secrets out of tool data.

1. **Mac → MCP → Downstream servers.** Choose **Share tools** on an enabled server. Select the Z13 under **Share with** (automatic if it's the only device). Pick **Share all eligible** or **Choose tools** for a subset. Both start the server. Review the list and confirm **Save sharing**. Only that server's selection for the Z13 changes.
2. **Z13 → Local models → Managed.** Enable **Advanced safety → Allow tool calls**, save and start the model. Wait for **Inference verified**. You can [check MCP readiness](#check-mcp-readiness) without running real tools.
3. **Z13 → MCP → Use shared tools.** Choose **Refresh tools**. Select the Mac and server if not already selected. Check the model, enter a **Task** (e.g. “Use the clock tool to tell me the time on the Mac”) and confirm **Run with tools**. Check **Calls** to see what ran.

**No eligible tools?** On the Mac, choose **Set permissions**. Turn on [**Allow** and **Always allow**](GUIDE.md#let-qwen-use-tools) for a trusted read-only tool, then return to **Share tools**. This also lets local agents run it without asking. You can't reshare another device's tools.

**Preview failed?** For a connection error, use **Show tools** to check that the server starts. For a list that's too large, configure the server to offer fewer tools. If Neura can't verify the server or share its tools safely, review the configuration, descriptions and input schemas. A preview can exclude incompatible tools and still offer the rest. Check the list before saving.

Ordinary **Chat** doesn't use shared tools. [Local MCP clients](GUIDE.md#use-paired-tools-with-a-local-model) can request them explicitly.

Tools that a Qwen model uses on a paired device are something else: they follow the **Run MCP tools** permission of [linked accounts](ACCOUNTS.md#mcp-tools-on-two-computers), not what you share here.

**Stop sharing:** On the Mac, select the Z13 under **Share MCP tools** and confirm **Revoke** beside the server. Devices stay paired. Neither revocation nor **Cancel run** undoes calls already sent. Check **Tool activity** on both computers before retrying.

**Saved but inactive?** Changing local permissions or server settings on the Mac can leave tools saved but unavailable to the Z13. Check the permissions, then use **Share tools** and confirm **Save sharing** again for that server and device. Review changed tool definitions the same way. On the Z13, choose **Refresh tools** and copy fresh keys for MCP clients. Sharing survives restarts; pending tasks and previews don't.

### Qwen on separate computers

**To use the Qwen account of another computer, [link the two](ACCOUNTS.md#link-a-mac-and-a-flow-z13).** You need no code from this page for that. Pairing alone doesn't grant Qwen access. You can still sign in separately on each computer, with different accounts if you like. To use the Flow Z13's Qwen account from the Mac, sign in on the Z13 only. The Mac doesn't need a copy of that login or a local model.

There is also an older text chat. The **Accounts** page shows it only when one of the two computers shares it already. The two have separate permissions: allowing or revoking one leaves the other as it is.

| | [Linked accounts](ACCOUNTS.md#accounts-of-another-device) | Text chat through another computer |
|---|---|---|
| For | The ordinary requests of your clients and agents, which can go on at the Z13 when the Mac meets a limit | A separate chat dialog in the dashboard |
| Accounts | Qwen chat and Qwen Code accounts, one or more, the default ones too | One browser account |
| Tools, files, projects, groups | Yes, but [no project with files](ACCOUNTS.md#projects-and-chats-on-the-node) | No, plain text only |
| Allow it on the Z13 | **Allow**, when the Mac asks | **Text chat through another computer → Share Qwen** |
| Use it on the Mac | **Add account → Link**, then **Yes, use it** | **Chat** beside the Z13 |

**Link only devices and people you trust:** the Z13's answers become part of your conversation on the Mac, and Qwen or your client there may act on them with the Mac's tools ([more](ACCOUNTS.md#accounts-of-another-device)).

The steps for linking are in [Accounts of another device](ACCOUNTS.md#link-a-mac-and-a-flow-z13). The rest of this section is about the text chat.

1. Update and restart Neura on both computers. Open each dashboard directly on its own computer, not through the WireGuard dashboard or a relay. If the Mac is already paired as the hub and the Z13 as the host, keep that pairing. Otherwise [pair in the app](#pair-in-the-app). View only is enough to start.
2. **Z13:** Open **Accounts → Text chat through another computer → Share from this computer**. Find the Mac by name and device ID. Under **Choose web account**, select an enabled, signed-in browser account (the default is fine). Keep that account's browser running on the Z13. Choose **Share Qwen**, check the hub and account and confirm. This is off by default for each hub, independent of **Chat inference**, **Automatic** and **Manage**.
3. **Mac:** In **Accounts → Text chat through another computer**, choose **Refresh sharing**, then **Chat** beside the Z13. Or open **Chat → Qwen on device** and choose the Z13. Check the device and web model, then choose **Start chat**.

Neura doesn't copy existing chat history between computers. Each **Send** passes the full text of this separate dialog to the Z13 for a new request to Qwen. You can paste URLs as plain text, but Neura won't look them up or fetch links. You can't attach files or URLs. The reply comes back as plain text. This uses the Z13 account's quota. Its Qwen memory and personalization may affect replies. [Share only with a hub you trust](ACCOUNTS.md#text-chat-through-another-computer). Closing the dialog clears it on the Mac, not at Qwen.

To stop just this chat, choose **Revoke** beside the Mac in **Share from this computer** on the Z13 and confirm. The devices stay paired, and what you allowed under **Computers that use my accounts** stays too. If the Mac shows **Offline** or **Not shared**, check that both apps are running, check the login and sharing on the Z13, then **Refresh sharing** on the Mac.

**Verification alerts** are separate. Through the pairing the Mac can't act on a captcha on the Z13, whichever of the two ways you use. A linked computer sees that one waits on an account it may use.

To see when the Z13 needs you, open **Settings → Phone alerts** on the Z13 and enable `QWEN_PROXY_SHARE_VERIFICATION` (off by default). **Every hub paired in the app**, including view-only hubs, can then see whether a captcha needs a person on the Z13's card under **Local models → Devices**. No account email or session is shared. Complete the captcha in the Z13's browser or, if you switched that on at the Z13, [from your phone](GUIDE.md#solve-it-from-your-phone) at the Z13's own WireGuard address.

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

For automatic placement, enable **Automatic** alongside **Chat inference** (manual peers: `allow_automatic` and the `automatic` scope alongside inference). Run matching single-objective benchmarks on the intended devices. Optimizer trials don't supply routing measurements. MCP readiness isn't a routing goal. Replace the device selection headers with these. This authorizes either the hub (`here`) or `studio` for this request only:

```http
X-Local-Route: latency
X-Local-Allow: here,studio
X-Local-Bindings: studio:<studio-binding>
```

`auto` estimates completion time from latency, first token and generation speed. Other goals are `latency` (first response), `generation`, `throughput`, `context` (verified retrieval covering the estimated prompt), `power` and `quality` (nominal GGUF weight precision, **not** accuracy). Automatic selection checks compatibility, current trial evidence, host pressure, capacity and load. Use matching model builds; only the precision goal can compare different GGUF quants. Explicit selection needs no benchmark. Neither mode splits a prompt across devices.

The hub can check status across the roster, but sends the inference payload, including any history and tool data, to one selected destination only. No automatic retry elsewhere. For `local_devices` check the file and environment; for `forbidden` check both grants. For `local_device` check readiness, available slots, builds and measurements. For `local_peer` check the VPN, certificate pin, headers and peer state. A broken stream or timeout doesn't prove non-delivery: check before retrying.
