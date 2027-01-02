# Architecture

Paths under `~/.neura` assume a new installation. See [Migration](MIGRATION.md) for existing data and custom paths.

Neura ships as the `qwen-proxy` distribution with the `qwen_proxy` implementation and a `neura` entry package (src layout). Both `neura` and `qwen-proxy` call `qwen_proxy.cli:main`. The behaviour it implements is specified in [SPEC.md](SPEC.md)
(§N below); user-facing behaviour is in the [user guide](GUIDE.md).

## Layers

The diagram below shows the Qwen web path for chat and text completions. See [Qwen and local client examples](PROVIDERS.md) for model aliases, request scopes and retry keys.

```
OpenAI client ──HTTP──> server/app.py ─┬─> apikey.KEYS        (which login, refresh after 401)
                                       ├─> projects.PROJECTS  (project id, before any output)
                                       └─> chat_cache.CACHE   (continue a Qwen chat, t2t/search only)
                                               │
                                               v
                                   client.QwenClient  (ChatBackend)
                                   payload · sse · tools · upload · tts
                                               │
                                               v
                          Transport: browser.BrowserTransport  (default, Chrome over CDP)
                                  or http_transport.HttpTransport (QWEN_BROWSER=0, forged WAF via waf/*)
                                               │
                                               v
                                         chat.qwen.ai

MCP client ──Streamable HTTP──> /mcp ──> mcp/server.py ──HTTP──> the same proxy's /v1 routes
                                            └─ qwen_agent: mcp/agent.py + mcp/manager.py
                                                               └─> configured MCP servers
```

The two interfaces between layers are in `contracts.py`: **`Transport`** (how bytes reach
Qwen) and **`ChatBackend`** (one chat turn as a stream of events). Errors are classes in
`errors.py`, mapped to HTTP statuses by `errors.classify()`; `ErrorEvent` carries an error
only after output has started. Settings are read at use time with `settings.get_settings()`.

## Modules

| Module | Role |
|---|---|
| `contracts.py` | `Transport`, `ChatBackend`, `ChatRequest`, stream events (`ContentEvent` … `DoneEvent`, `ErrorEvent`), `ToolCall` (ids are `call_<24 hex>`, from `new_call_id`), constants. |
| `errors.py` | `QwenError` hierarchy and `classify()` (status, OpenAI error type and code). |
| `identity.py`, `data_migration.py` | Launcher identity, setting aliases and data discovery. `migrate` pins the legacy data home in place. The server and migration share a service lock; a pin is not a separate copy. See [Migration](MIGRATION.md). |
| `settings.py` | Setting registry, `Settings`, precedence flags > Neura env > legacy env > `.env` > selected `config.env` > defaults (§7). |
| `settings_store.py` | `config set/unset/list`: quoting, masking, atomic writes. |
| `cli.py` | `neura [serve] / migrate / config / mcp / warmup / accounts / chats / doctor / usage / update / live-check` (§8). Bare flags mean `serve`. It runs one uvicorn app on loopback by default. The optional [WireGuard listener](GUIDE.md#wireguard) adds a private IP on the same actual port, not another process. |
| `wireguard.py` | `interface` validates the private IPv4 address and prefix. `trusted` checks the actual socket addresses, source subnet, exact `Host` and same origin, rejecting forwarded requests. Both `RequestGuard` and `/mcp` use it. |
| `tunnel.py` | `TUNNEL`: the listener on the WireGuard address, opened when this computer has the address and looked after while the server runs; what the dashboard says about it. |
| `ports/` | The ports of this computer and its firewall: `check` (the light look at one of Neura's own), `rules.py` (what the rules of Windows say about a port; pure), `windows.py` and `mac.py` (reading the system), `neura.py` and `doors.py` (Neura's ports, everybody else's), `changes.py` (one change behind the administrator prompt, and its undo), `switch.py`. |
| `windows_firewall.py` | The light check on Windows, the one rule that lets the WireGuard network in, and the elevated PowerShell step. |
| `migrate.py` | `config import-portal`: one-time copy from `~/.qwen-portal` (§16). |
| `warmup.py` | Opens the DevTools Chrome, or an added account's, at chat.qwen.ai to log in or finish a captcha. `wait_for_login`: until Qwen names the login there, for the command and the server. |
| `signin.py` | The sign-ins the server waits for (`SIGNINS`): one task per account, which opens its Chrome (`BrowserTransport.open_window`) or runs its Qwen Code device login, waits, compares the login (`accounts.check_login`) and keeps how it ended for the page. While one is open, `WebAccount.check_usable` refuses that account's requests. |
| `accounts.py` | `~/.neura/accounts.json`, the added accounts ([ACCOUNTS.md](ACCOUNTS.md)): strict validation, atomic writes, and which Qwen login each one is (`check_login`, a fingerprint per account). Also the groups (`Group`): which accounts a project may use, each account and project in one at most. |
| `rotation.py` | Pure logic for moving a turn between the accounts of a group: rules (`QWEN_PROXY_ROTATE*`), `moving_groups` (where something can move at all), `event_of` an error, `why_not` a member can take a turn, order, one `Turn` (never outside the group, never the same model twice on an account, never after output began; a backup model once, on the conversation's own account, or with web accounts of paired devices in the list on the first one here and then on the others, `after`) and its `verdict` (the account that is back first; a 429 when any is at a limit), `Homes`. `returning`: whether a conversation may go back to the group's first account now; `Turn.by_use`: least used first; `Turn.why_left`: what a move is recorded as (None: none). |
| `server/moving.py` | Drives a `Turn` for the web chat (`QWEN_PROXY_ROTATE`, on by default; `web_rules` is None without a second enabled account or one of a paired device): `Moving` around `app._turn_events`, `HOMES` (which account a conversation is on), the project on the own and on the other account (`held`, `place`: files compared by name and size, an instruction that differs goes along as `ChatRequest.preface`), `/health.rotation`. An account counts as asked only once a turn was posted there (`SendBudget.posted`); what is sent must fit `model_info.prompt_cap`, measured by `client.new_chat_chars`. The app prepares the turn anew for each account; `ChatRequest.hold` keeps a backup model back while another account can take the model. `_address` measures a turn that goes to another account, and one that comes from Qwen Code (`from_code`) and has no chat here; `ChatRequest.carry` brings a summary where it is too long. `reach` (the own project first, then `usable`: start or find the Chrome) runs before a scout is sent; `_may_leave` decides about captchas and blocks with `QwenError.taken`; `begin` leaves everything slow to `events`, where a client that leaves is noticed. `ChatRequest.may_send` (`in_group`) is awaited right before each send, also of a summary in the old chat, and `still_on` before the own account is asked about its project: an account that was switched off gets nothing more. |
| `server/shared.py` | What the turns of all requests share when they move: `STARTS` (one start per account), `SCOUTS` (one turn finds out for the others), the turns that wait for the person, and what `/health.rotation` says of now. |
| `waits.py` | One clock per client request for everything it waits for other than Qwen's answer: `begin` (in `chat_completions`), `go_on` (the web turn begins; until then only `waiting` counts), `left`, `answering`, `waiting`, `person`, `person_left` (keeps `MOVE` for the next account). |
| `breaker.py` | `BREAKER`: a captcha or block on two accounts within 10 minutes stops such moves for 10 minutes. `captcha.py` notes them. |
| `account_changes.py` | Edits of accounts.json that the CLI and the dashboard share: `change()` holds the lock around load, edit and save; `add_browser`, `add_code`, `removed`, `taking_over` (the group of an account that takes over), and which files may be deleted or overwritten (`keep_reason`, `foreign_file`); `notes()` are the sentences about chats that stay behind. |
| `chat_estimate.py` | Pure: which part of a web chat model's limit is used, from the send log's rows. `None` until three periods agree. |
| `server/accounts_api.py` | The dashboard's account routes and `/ui/api/usage/estimate`. |
| `server/setup_api.py` | The dashboard's routes for the phone alerts and the local model, and the rule for the settings only a trusted caller changes: `allow` (who, whether the value works here, what is asked first). |
| `server/removing.py` | Takes an account out of a running server: nothing new begins there, its sign-in and Chrome are ended, then accounts.json and what was asked for go. |
| `server/code_moving.py` | Drives a `Turn` over the Qwen Code accounts of a group (`CodeMoving.take`), around `CodeRoute.attempt`, which says why it did not serve (`Unserved`). Reads the project's instruction once, decides whether the group's web route is down (`fallback`), takes the turn when that shows only after the web accounts were asked (`takes_over`; then `again` gives it back to the web for a backup model), and merges the limits of both lists into one answer (`then`). `OneCode`: a group with one usable Qwen Code account and two or more browser accounts, or none (its limit is then the answer, with rotation off too). |
| `handoff.py` | A conversation that a limit sends where it does not fit (`QWEN_PROXY_HANDOFF`): who summarizes it, and what opens the new chat (`hand_off`). |
| `server/code_handoff.py` | The Qwen Code side of that, one `Summaries` per request (`_NextToWeb.summaries`): the writers of a conversation that leaves Qwen Code (`leaves`: its account from the reserve, then that account's web chat), and a summary for Qwen Code itself when the gateway calls the history too long (`attempt`). `Kept` is what `HOMES` remembers of it, with the summaries being written. `app.on_code` keeps a streamed client informed meanwhile. |
| `account_runtime.py` | One object per account with all its state: `WebAccount` (client, usage, captcha, relogin, pacing, chat reuse, projects, model list) and `CodeRuntime` (`CodeAuth`, `CodeRoute`, `LoginFlow`). `DEFAULT_WEB` / `DEFAULT_CODE` read the module-level singletons at use. `RUNTIMES.choose` picks the accounts of a request, `RUNTIMES.of_group` those of a group (`app._choose`, `_grouped`); a `CDPPage` carries its owner in `page.account`. |
| `server/app.py` | FastAPI app: `/v1/chat/completions`, `/v1/completions`, `/v1/models`, `/v1/embeddings`, images, video, `/v1/audio/speech`, `/v1/audio/voices`, `/health` (§3) and the `/mcp` endpoint with the `mcp` extra (§10). `create_app(backend_factory=)` for tests. |
| `server/errors.py` | OpenAI-shaped error bodies and the SSE error frame. |
| `server/dashboard.py` | The dashboard: `ui/` page files (extension allowlist, CSP and no-store headers via `UiHeaders`) and `/ui/api`. Writes need `X-QP-Token` (from `/ui/api/session`) and a same-origin check (`Sec-Fetch-Site` on the primary listener, exact `Origin` on WireGuard). They reuse the CLI's functions (`settings_store`, `chats.delete_chats`, `mcp.config`). `QWEN_PROXY_UI=0` makes every `/ui` path 404. API: [DASHBOARD.md](DASHBOARD.md). |
| `server/chat_accounts.py` | Whose chats the dashboard lists, why an account's cannot be deleted now, and the deletion with that account's login only. |
| `server/attention.py` | Which account a captcha button of the dashboard is for. |
| `captcha_view.py` | `QWEN_PROXY_CAPTCHA_VIEW`: a captcha live on another device of the owner, who [solves it there](GUIDE.md#solve-it-from-your-phone) (§2.8). One session in all: brings the Qwen tab to the front, pauses the simulated activity (`BrowserTransport.viewed`), finds the captcha's box, captures only that, passes each pointer event of the person on as one mouse event, and releases the button when the connection or the captcha goes during a press. Apart from that release no code makes, changes or keeps an event, and none evaluates the picture. |
| `server/captcha_view_api.py` | The routes of that view under `/ui/api/captcha-view`: what there is to solve, the switch (only at this computer itself) and the WebSocket. In no list of what a paired device, a node or `/mcp` may ask for. API: [DASHBOARD.md](DASHBOARD.md#captcha-view). |
| `freebuff/page.py` | All that depends on [Freebuff's](PROVIDERS.md#freebuff) own page: its controls, addresses and requests, and what its screens say (`PageState`). `FreebuffPage` drops a text into the message box, compares it, clicks Send and reads the answer from the page's own stream (`_Wire`), or from the stored run that the page loads when a stream broke off. `_Lists` takes the projects and the connected services from what the page's server answers to the page. It makes no requests of its own, and clicks nothing on a screen that is for the person. Errors are Neura's own words. |
| `freebuff/stream.py` | `RunStream`: one answer from the events that the page receives, each character once. `Run` puts it together from several streams and the stored events, and notices a gap (`Incomplete`). A form it does not know is an error (`Unclear`), never half an answer. |
| `freebuff/prompt.py` | The text for a request, in one message (`write`) or in parts when it is too long for one (`parts`), and the calls in the reply (`read`). The client's tools are the steps of a "work order" in JSON, because Freebuff's agent tries its own tools when it is told of others. |
| `freebuff/session.py` | `FreebuffSession`: the one Chrome (`cdp.launch_chrome(plain=True)`, profile `freebuff-browser`), one message at a time with four waiting, going back from other views (`look`), when the connected services are read and checked, and taking out a text that was not sent (`_tidy`). |
| `freebuff/backend.py` | `FreebuffBackend`, a `ChatBackend` for `chat_cache`: continues a chat or starts one, sends a long conversation in parts (`_in_parts`), knows how many tokens each chat holds, judges the whole reply, and decides about the one second try. |
| `freebuff/store.py` | `freebuff.json`: the instructions of projects, the confirmed services, and the hash of a text of Neura while it is in the message box and not sent. |
| `providers/freebuff.py` | The adapter for `freebuff/chat`: who may call, what is refused before a window opens, the model cards, and a `ChatCache` of its own with a fixed size. |
| `server/freebuff_api.py` | The routes of the card under `/ui/api/freebuff`. API: [DASHBOARD.md](DASHBOARD.md#freebuff-api). |
| `server/firewall_api.py` | The routes of the ports and firewall manager under `/ui/api/ports`. In no list of what a paired device, a node or `/mcp` may ask for. API: [DASHBOARD.md](DASHBOARD.md#ports-and-firewall). |
| `server/eventlog.py` | In-memory log ring (2000 lines, `mask`ed) and request summaries (200, `RequestRecorder` middleware on `/v1/*`); lanes add to the current summary with `note()` (a context variable). |
| `server/guard.py` | `RequestGuard` middleware: checks `Host` and `Origin` (loopback by default). The optional private listener restricts peers to the configured CIDR. `/ui` and `/mcp` get no CORS. A browser lets any page open a WebSocket to any host, so sockets are checked here too: only the captcha view's path is let through, only from this computer or a trusted WireGuard peer, and only with the dashboard's exact `Host` and `Origin`. The allowlists of hosts and origins do not count there. Every other WebSocket is refused. |
| `models.py` | Model-id grammar `base[-suffix…][@project]` (`parse_model_id`), fallback catalog, `/v1/models` variants. |
| `apikey.py` | API-key forms, `account_id` (sha256 of the key), `KEYS` token store with refresh (in the background ahead of expiry), `pick_key`. |
| `projects.py` | `project_from_request` (header > `@suffix` > prompt directory > default) and `PROJECTS` registry (find/create, 60 s re-check in the background, prompt-name fallback to the default) (§6). |
| `chat_cache.py` | `CACHE`: hash chain over messages; a request that extends a known conversation is posted as a follow-up into the same Qwen chat (§4). |
| `attachments.py` | File parts of chat messages (`file` / `input_file`, base64 `data:` URL): decoding, the limits and the accepted types (`check_messages`, called by `server/app.py` before routing), Qwen Code's inline text (`inline_text_files`), and `without_data` for chat reuse's size count (§3.5). |
| `client.py` | `QwenClient`: create chat, stream, decode, the attempt loop (below), tool-call split, large tool results uploaded as files, `image_url` and file parts uploaded and attached (`_attach_parts`); `make_transport(settings)`, process-wide `get_backend`/`close_backend`. Records each chat it creates in `chat_log.CHATS` and renames it in a background task after the first reply. `REFUSALS` holds the refusal counters and the branch switch. |
| `fallback.py` | Pure: backup-model rules (`QWEN_PROXY_FALLBACK_MODELS`), `plan()` (the attempts of one request), `reason_for()` (which errors fall back), `is_rejection()` / `is_client_rejection()`, `SendBudget` (`MAX_SENDS` = 8), `FALLBACKS` counters. |
| `refusals.py` | Pure: refusal detection on the opening of an answer (`decide_early`) and on a whole reply, `QWEN_PROXY_REFUSAL_PATTERNS`. |
| `model_info.py` | Context windows and output limits: the live `/api/v2/models/` entry (`LIVE`), a built-in table, overrides; model cards for `/v1/models`; `reuse_limit` for chat reuse. |
| `concurrency.py` | `TURNS`: the one gate before Qwen. FIFO limit of chat turns at once (`QWEN_PROXY_MAX_CONCURRENT`), and `pace()` before every send, re-sends included (`QWEN_PROXY_MIN_INTERVAL` between starts, `QWEN_PROXY_MAX_PER_MINUTE` in a sliding 60 s window). Each added account has its own `TurnLimiter`; `ACROSS` keeps `QWEN_PROXY_ACCOUNT_GAP` between two accounts' sends. |
| `timing.py` | `Timing`: where one chat request's time went (queue, failed attempts, uploads, setup, first byte, silent waiting, thinking, answer, captcha), filled in by `QwenClient` at the decoder and by `captcha.wait_for_human`; `server/eventlog.py` keeps it on the request summary, logs it and gives `/health.timing`. |
| `account.py` | `ACCOUNT`: the account's memory and custom-instruction switches, read (GET only) at start and hourly for `/health.account` and a warning. |
| `usage.py` | `USAGE`: Qwen's plan, weekly Agent limit, credits and reset cards from `sg-entitlement.qwen.com` / `sg-member.qwen.com` (envelope `{success, httpCode, data, errMsg}`), each part read on its own, cached 3 min; `use_reset_card` (409 read as the FE does); the chat limit (`QuotaExhausted`) as the client last met it. Every request goes through the transport's `fetch_entitlement`, which sends only `contracts.ENTITLEMENT_CALLS` (`contracts.entitlement_url`). |
| `live_check.py` | [Live checks](LIVE_TEST.md) over HTTP. `server/live_api.py` runs `from_page` in a worker; `cli.py` calls `main` for `neura live-check`. Both share a lock and undo record. `Kit.text()` builds the shareable report from fixed sentences and values checked by `harmless`. The dashboard shows private directions separately. Only the CLI also writes a private transcript. |
| `updates.py` | `UPDATES`: the installed commit (pip's `direct_url.json` `vcs_info.commit_id`, else the checkout's `HEAD`, read from `.git` files) against GitHub's `main` (`/commits/main`, then `/compare/{installed}...{latest_sha}` using the full SHA from that response), at start and every 12 h; reports only. `neura update` prints the pip command with the path of its own Python (`python_here`); `/health` and the dashboard say `python`, without a path. |
| `clocks.py` | `age_clock`, for ages and cooldowns that must go on while the computer sleeps (`usage`, `account`, `updates`, `relogin`). Waits keep `time.monotonic`. |
| `ending.py` | The end of the server's process although something hangs: what the shutdown writes runs on daemon threads (`within`), and `serve` arms a last resort for stuck threads of others (`process_ends`) |
| `chat_log.py` | `CHATS`: `~/.neura/chats.json`, the chats Neura created (one daemon for reads and debounced writes, CLI and server merge under `chats.json.lock`, corrupt file moved aside, 5000 max; each record keeps `title_source` for `chats retitle` and `owner`, a login fingerprint for `chats.delete_recorded`); `title_source` / `chat_title` / `build_title` for `QWEN_PROXY_CHAT_TITLE`. |
| `send_log.py` | `SENDS`: `~/.neura/sends.db` (SQLite), one row per send, limit episode and upload, per account, never text. One writer thread behind a queue puts all that waits into one transaction (several processes, a kill); a full or read-only disk costs rows and one WARNING. A `Send` begins right before the request goes out (`QwenClient._turn`, `CodeBackend._post`, `tts.speech`) and ends in `QwenClient._recorded` / `CodeStream.finish`; the browser's second post of a turn is a row too (`browser._posting_again`, through `Timing.sending`). `totals`, `periods` and `report` read it (`neura usage history`, `/ui/api/usage/history`). |
| `context_blocks.py` | What a harness wrote into a user message (`[...]` headers and their blocks, context XML, metadata lines; data-driven pattern tuples + `QWEN_PROXY_TITLE_SKIP`) told apart from what the person typed (`split_text`), and the sentence a title is made of (`request_sentence`). Shared by titles and the `user` prompt style. |
| `user_style.py` | `QWEN_PROXY_PROMPT_STYLE=user`: `render_user` writes a turn as framing + background + transcript + request; `payload.build_prompt` picks it per request (`payload.prompt_style`). |
| `chats.py` | Qwen chat endpoints: rename (`rename_chats` for `chats retitle`, paced), delete one, `batch_delete` in chunks of 200; on Not_Found it skips the leading gone chats (GET) and sends the batch once more, then falls back to single deletes `PAUSE` (1 s) apart (`chats prune`). `DELETE /api/v2/chats/` deletes every chat; `contracts.refuse_delete_all` stops it in both transports. |
| `payload.py` | Qwen request bodies; `build_prompt` (tools injected, history merged into one user text). |
| `sse.py` | SSE framing, Qwen v2 chunk decoding (A/B answers, cumulative thinking summary; per chunk whether it gave the reply anything, and counts of the empty and the alternative-response chunks), in-band errors, redacted dumps. |
| `stall.py` | The stall guard (`QWEN_PROXY_STALL_TIMEOUT`): `guarded` wraps a completion stream in `QwenClient._turn` and raises `UpstreamStalled` when, after Qwen's first byte, the reply has sent nothing usable for the limit (`StallWatch`, seconds on `timing.clock`); its WARNING at 30 s (only with a limit over 30 s) and the per-request counts in `Timing`. |
| `tools.py` | OpenAI tools ↔ Qwen text: tool prompt, history rendering, parsing calls from the reply (§5). |
| `upload.py`, `tts.py` | STS + OSS PUT upload, and `parse_file` (Qwen's document parse, waited for); text to speech. Both go through the active Transport. |
| `browser.py`, `cdp.py`, `captcha.py`, `notify.py` | Browser transport: in-page `fetch()` over the DevTools protocol, token refresh, captcha wait for a human, beep/focus (§2.2, §2.7, §2.8). `fetch_entitlement` and `locale` (outside the `Transport` protocol) serve `usage.py`; they read the page's locale and device id with their own evaluates, so the page helper's version stays the same and another Neura sharing the tab keeps its helper. `captcha.py`: with moves at captchas on, `CaptchaState.keep` keeps a captcha pending until it is solved, and `attend` counts the requests that wait for the person: one that begins to wait after the captcha's time has the keeper raise the window and sound again, and sends one more alert; `LEAVES` is asked at the hand-over whether the turn goes to another account (not set: it cannot move, all is as without rotation), and `AGAIN` is awaited before a request goes out again after a captcha. |
| `chrome_process.py` | Which process an account's Chrome is (the one the proxy started, else the listener on its DevTools port), and bringing exactly that one to the front on macOS (§2.8). |
| `front_window.py` | `FRONT`: whose Chrome is in front when several accounts need the person at once; `notify.focus_chrome` asks it. No request waits there. |
| `http_transport.py` | Browser-less transport (aiohttp); every request carries WAF headers from `waf/`. |
| `waf/fingerprint.py`, `ssxmod.py`, `bxua.py`, `midtoken.py` | Fingerprint row, `ssxmod_itna*` cookies, `bx-ua`, `bx-umidtoken` (§2.3). Import from the submodules; the package re-exports nothing. |
| `mcp/config.py` | `mcp.json` (Claude Code format), validation, masking for listings, `mcp import claude`, recursion guard, `probe_tools`. |
| `mcp/manager.py` | `McpManager`: outbound connections over stdio, Streamable HTTP or SSE, one owner task per MCP server, tool naming `server__tool`, calls with timeouts. |
| `mcp/agent.py` | `Agent`: the tool loop over `/v1/chat/completions` (§9). |
| `mcp/http.py` | `McpEndpoint`: stateless Streamable HTTP at `POST /mcp` for loopback clients and, if enabled, permitted WireGuard peers. The app lifespan starts and stops the SDK session manager (§10). |
| `mcp/server.py` | `build_server` exposes `QwenTools` (`ask_qwen`, `list_qwen_models`, `qwen_agent`) to the MCP client (§10). |
| `server/mcp_transfer.py`, `mcp/portable.py`, `mcp/transfer.py` | [Share](DASHBOARD.md#mcp-server-copies) sends a reviewed server description, not grants or environment/header values. `server/pair_api.py` routes `mcp_copy` over the paired TLS link. The hub pushes to the host or polls for offers in the other direction. Only local acceptance writes a new downstream entry. No server launch or ongoing link. |
| `server/paired_mcp.py`, `mcp/tool_bridge.py` | The [loopback dashboard](DASHBOARD.md#paired-mcp-api) and explicit [paired `qwen_agent` runs](GUIDE.md#use-paired-tools-with-a-local-model) use the app's `ToolBridge`. `server/pair_api.py` dispatches tool traffic over the existing pinned TLS `POST /ui/local-peer`. An outbound tool owner polls for callbacks, so [sharing](LOCAL.md#share-mcp-tools) works in either direction without a second listener or exposing `/mcp`. |
| `mcp/sharing.py`, `mcp/peer_tools.py` | The owner stores grants on each pairing, checks the server configuration and tool definition again at execution and calls its own downstream server. The consumer builds a separate tool list for one task and pins inference to `X-Local-Device: here`. No re-export of another device's tools. |

**[Accounts of linked computers](ACCOUNTS.md#accounts-of-another-device)** ([SPEC.md](SPEC.md) §4.3). `local/link.py` and `server/link_api.py` find and link a computer, with `link.js` as the page; `nodes/places.py` gives its accounts a place among those here, and `server/device_rows.py` shows them. `nodes/store.py` keeps `nodes.json` and `node-grants.json` and checks the grants, `nodes/page.py` keeps `nodes-page.json`; `nodes/wire.py` is the message between two computers, strict in both directions. On the main, `nodes/members.py` puts remote accounts next to those of `rotation.members`, `nodes/client.py` (web) and `nodes/client_code.py` (Qwen Code) stand in for a local account and send its turns over the pinned TLS of the pairing, and `server/host_tools.py` knows where the tools of a `qwen_agent` run are called. On the node, `server/node_peer.py` answers (dispatched by `server/pair_api.py`), `server/node_code.py` runs Qwen Code turns (the default login through `account_runtime.SharedCode`, which asks Qwen whose it is), `server/node_projects.py` makes and remembers the projects for mains, and `server/node_tools.py` runs MCP tools. `server/nodes_api.py` has the dashboard's routes; `nodes.js` and `swap.js` are the page. The older text chat (`server/paired_qwen.py`) shares only the pairing with them.

## Provider lifecycle

- `providers/config.py` reads the optional Qwen concurrency cap from `providers.json`. `server/provider_api.py` mounts the trusted dashboard API. A slot stays in use through the response, including streaming, and is released on completion or disconnect via `server/eventlog.py`.
- `providers/scope.py` supplies the request context. Child tasks inherit it. Scoped identity contributes to chat reuse and rotation affinity. `providers/idempotency.py` rejects duplicate claims; it does not cache replies.
- The web route uses `BrowserTransport` for Chrome. Qwen web and Code manage their own transport lifetimes.
- `providers/protocol.py` and `schema.py` check function declarations and arguments. Scoped Qwen web checks call events; `code/checked.py` handles native Code batches. Execution and approval belong to the caller or `mcp/agent.py`, not the parser.

### Local inference

`providers/registry.py` resolves `local/<slug>` before the Qwen catalog, account or browser path. It checks caller trust and selector conflicts and claims retry keys in a local-only ledger. Ordinary requests enter the bounded FIFO before claiming a key; device requests claim before selection. The serving registry holds the inference slot through the final response write. There is no route to Qwen on failure. `GET /v1/models?provider=local` reads just local cards; the mixed catalog can still contact Qwen.

- `server/local_api.py` exposes the [trusted manager API](DASHBOARD.md#local-inference-api). Each registry owns one `local/service.py` service. It loads `local_inference.json`, serializes changes, refuses changes during active turns and keeps a bounded sample history. It does not own or stop an external server. Status runs best-effort hardware probes off the event loop; discovery is an explicit POST.
- `server/app.py` starts the managed worker at lifespan startup only with saved autostart and closes the service at shutdown. This is independent of `MLX` for web reply repair. A confirmed start schedules setup in the background. `local/hardware.py` probes the proxy host. `local/planning.py` ranks engine and accelerator combinations for one model against host resources and `local/compatibility.py` release floors. Preview does not save settings. On eligible startup failures the service can retry Auto acceleration within one engine, repository and format. An alternative launch requires fresh consent and revalidation. `local/managed.py` holds an installation lock under `local-inference/<engine>` in the config directory through child cleanup. `local/install.py` stages runtimes separately from cached model weights. `local/weights.py` pins a public revision; `local/download.py` checks downloads before publishing them. A staged runtime is committed only after access, readiness, inference and accelerator checks. A failed upgrade can retry a compatible previous runtime through the same checks.
- On Windows, `local/process.py` tracks the worker and its children in a private job. `local/managed.py` retains pending cleanup and the installation lock for [another Stop attempt](LOCAL.md#cancel-and-recover) if exit or cleanup can't be confirmed.
- The worker binds a private loopback port. `local/evidence.py` extracts accelerator evidence from worker output. The short local prompt verifies generation, not every optional feature. Only managed traffic gets the worker's generated key. `local/transport.py` uses loopback HTTP(S) without inherited proxy settings, forwarded client credentials or redirects.
- `local/context.py` models per-slot decoder memory. `local/options.py` filters tuning by engine and hardware; `local/runtime_options.py` translates it and checks reported limits. `local/profiles.py` keeps per-model managed settings separate from performance profiles and the last verified setup. Only the direct host dashboard gets `model_configs` or [trial drafts](LOCAL.md#load-settings-from-a-trial). `local/trial_draft.py` rechecks history against disk and reconstructs requested settings without applying them. `local/telemetry.py` samples host counters, not per-request resource attribution.
- `local/benchmark.py` coordinates exclusive offline trials and recovery. For [context optimization](LOCAL.md#optimize-for-context), `local/model_queue.py` resolves inventory selections, `local/fit_search.py` probes smaller windows and `local/optimizer.py` proposes bounded runtime variants. `local/workload.py` measures synthetic streams and tokenized retrieval; `local/quality.py` grades separate short answers. The standalone [MCP readiness check](LOCAL.md#check-mcp-readiness) in `local/tool_checks.py` grades native function calls and a simulated result, without invoking an MCP server. `local/results.py` binds results to hardware, workload, model revision, runtime and settings. `local/trial_resume.py` checks saved measurements against the new trial plan. Neither saved history nor a preliminary screen authorizes applying settings. Applying a recommendation rechecks the worker before saving. See [measurement limits](LOCAL.md#run-and-interpret-a-benchmark).
- `local/routing.py` selects one verified managed target for an explicitly routed chat. `local/devices.py` combines manual and paired destinations and pins HTTPS to each peer certificate. `server/device_api.py` checks manual loopback peer requests and shares dispatch with the paired listener: filtered status, scoped dashboard controls or inference through the destination registry. No forwarding chain.
- `server/pair_api.py` separates direct loopback [pairing controls](DASHBOARD.md#local-inference-api) from the TLS listener (`POST /pair` and `POST /ui/local-peer` only). `local/pair_network.py` enumerates private IPv4 interfaces and binds one address. `local/pairing.py` owns the five-minute invitation and retries the saved listener during the app lifespan. `local/pair_store.py` persists TLS identity, inbound credential digests and grants, and outbound credentials and pins under `local-pairing/`. See [private devices](LOCAL.md#private-devices).
- `local/messages.py` builds the upstream Chat Completions payload from allowed fields and budgets context. `local/adapter.py` validates JSON or streamed replies, buffers structured output and tool-enabled turns until validation, and records timing and reported token counts, not message bodies. Disconnect cleanup closes the upstream iterator. MCP checks local availability before dispatch; tool execution remains outside the adapter.

### Freebuff

`providers/registry.py` has the adapter in `adapters` only while `QWEN_PROXY_FREEBUFF` is on, so that off it is as unknown as any other name. A request passes `providers/freebuff.py`, the adapter's own `ChatCache`, `freebuff/backend.py`, and then `freebuff/session.py`, which hands out the page to one at a time. Nothing of the Qwen path runs: no account, rotation, backup model, pacing or captcha code. `fallback.py` refuses a rule that names Freebuff.

Its Chrome is started without the four flags that the Qwen tab gets (`cdp._FOR_QWEN`), always with a window, and no page is told that a person acted. A Chrome on the port counts as Neura's only when it has a window and the right profile. The window closes at shutdown and when the setting goes off (`FreebuffAdapter.follow`).

## One chat request

For Qwen web after dispatch:

1. `server/app.py` parses the body and the model id (`models.parse_model_id`); the suffix's
   project goes to `projects.project_from_request` as `None` (no `@`) or the text after `@`.
   A bare `@` is a 400 `project_error`.
2. `apikey.pick_key` chooses the login: body `token`, a Qwen-looking `Authorization` /
   `x-api-key`, then `QWEN_API_KEY`; none means the browser's own login.
3. The project is resolved before any output, so refusals are real 400s.
4. The turn runs through `chat_cache.CACHE` (t2t/search without files or explicit
   `conversation_id`) or directly on the backend. An `AuthError` before output refreshes the
   key once and retries.
5. `QwenClient` builds the prompt (`tools`), streams through the Transport, decodes chunks
   (`sse`), holds content when tools are offered and splits tool calls at the end.
   Only if parsing fails on a complete reply of bare, invalid tool-call JSON can the optional
   local model suggest punctuation changes. It receives the structure with values masked,
   never images. A suggestion cannot supply names or values. A rejected suggestion or a
   timeout leaves the text alone. This is not a chat route or a backup model.
   [Answer review](GUIDE.md#optional-answer-review) is a separate opt-in. It sends a bounded,
   potentially sensitive assistant excerpt, not history, to classify suspect unparsed replies
   with tools (`suspicious`) or also buffer and check ordinary web answers (`all`). Only a
   high-confidence leak or simulated result backed by the proxy's own checks can trigger a fixed
   warning in place of the answer. Review never turns generated text into calls or answer edits.
6. Streaming responses wait up to 0.5 s for the first event (so early errors are HTTP errors),
   then send a role chunk, one chunk per event, keep-alives during silence, and an error frame
   if the stream fails later.

When the cache continues a chat it posts only the new messages; tool results get the name of
the call they answer from the matched assistant message, because that message is not resent.

## The attempt loop

`QwenClient.create_chat` is the only place a turn is sent again on its account; the server only re-runs it
once after a 401, and the cache never retries. With `QWEN_PROXY_ROTATE` on, `server/moving.py`
(`Moving.events`) sends it on the next account of its group, out of the same `SendBudget`. Until content, tool calls or media reach the
caller, each failed or refused attempt goes on as `fallback.plan` allows:

- **429**: the same chat and model up to 3 times, 2 s apart, then the next backup model.
- **Chat limit** (`QuotaExhausted`, Qwen's `quota_exhausted`): never sent again and no backup model there
  (`fallback.reason_for` returns None): the limit is the account's. Recorded in `usage.USAGE`; the
  server answers 429 with `Retry-After` (`server/errors.retry_after`).
- **Model limit** (`ModelQuotaExhausted`, `model_quota_exhausted`): one model's limit, from
  `sse.quota_error` when Qwen's text is the per-model sentence (`sse.MODEL_LIMIT`), or from
  `_turn`'s backstop on a whole answer that is that sentence. Recorded per model in `usage.USAGE`
  (`note_model_limit`); while it holds, `create_chat` raises it for that model without sending
  (`USAGE.model_limit`, but for one probe turn every `MODEL_PROBE_SECONDS`), so the next backup model
  takes the turn (`reason_for` gives `rate_limit`) where the limited one would have gone (`undo`
  `again`: the same target, never an edit of a message that was not sent), and a backup remembered as
  limited is skipped the same way, without a send. Not noted again. The rollover's summary turn
  (`ChatCache._roll_over` `ask`) keeps backups on for this reason (it stays in the old chat: no
  history). After streamed answer text, `_turn` notes it and yields it as an `ErrorEvent`.
- **Upload limit** (`UploadQuotaExhausted`, `upload_quota_exhausted`): the account's daily limit, from
  `upload._limit_error`. Recorded in `UsageState.upload`; while it holds `QwenClient.upload` raises it without
  asking. `_attach_parts` then keeps large tool results and text files in the prompt, names other files of earlier
  messages, and raises it for one of the newest user message, before the attempt loop: no resend, no backup
  model. `_fitted` shortens tool results and older text files per attempt to the model's size. Another
  `RateLimited` refusal of an upload is a plain, short one and is not recorded.
- **Other errors** (`fallback.reason_for`): the next backup model (`QWEN_PROXY_FALLBACK_ON`) for every
  error another model could answer: `ModelUnavailable`, `UpstreamRejected` (a content verdict too,
  unless about the input), a 5xx, `EmptyReply`, `UpstreamStalled` before output. Never `AuthError`,
  `CaptchaRequired`/`WafBlocked`, `InvalidRequest`, `ProjectError`, `QuotaExhausted`, a plain
  `UpstreamTimeout`/`TransportError`, an input verdict, a client that left.
- **The final error**: only when the plan (or the send budget) ran out. When the requested model was
  limited (`requested_limit`), it is that model's `ModelQuotaExhausted` (`_limited_too`), naming the
  backups that were limited or failed; a non-forwardable error (a 401 the server refreshes) stands.
- **Backup note** (`QWEN_PROXY_FALLBACK_NOTE`, default off): one `ReasoningEvent` (`_backup_note`)
  right before the answering attempt's first content, tool-call, media or done event. Never content,
  so a tool-call reply and the text the tool parser reads are unchanged; never before that, so a
  failure still raises before the response began.
- **Refusals**: `_turn` holds the opening of the answer (or, with tools, the whole reply and
  its reasoning) and raises `_Refused`; the turn goes to the next backup, or to the same model
  `QWEN_PROXY_REFUSAL_RETRIES` times.
- **Where the re-send goes** (`_undo`): no chat yet: again; a chat exists: an edit-style branch
  (`user_action: "edit"`, same parent) while `QWEN_PROXY_REFUSAL_UNDO` and
  `REFUSALS.undo_in_chat` allow; otherwise a new chat with the whole history (`_whole`, from a
  follow-up's `history`). `RefusalStats` switches branching off for 10 minutes after 3
  bad-request rejections of a branch in a row (`fallback.is_client_rejection`); an accepted branch
  switches it back on.
- **Rejections** (`fallback.is_rejection`): a turn rejected in a chat that existed before the
  request, and a rejected branch, each move the turn once to a new chat with the whole history.
  `ChatRequest.on_leave(chat_id, why)` tells the cache, which forgets the rejected chat at once
  (`last_reason` `follow-up rejected`; `follow-up stalled` when `why` is `stalled`).
- **Stalls** (`UpstreamStalled`, t2t only): one before output moves the turn to the next backup model
  in a new chat (`on_leave(chat_id, "stalled")`), while the plan has one and the turn can move. With no
  backup left, the first one moves the turn to a new chat with the same model and the whole history the
  same way, whether the chat is old or new (Qwen may still be writing the
  stalled reply in it: `_turn` asks it to stop, `client.STOP_PATH`, in the background and outside the request's context; the page's
  own request is quoted in `_scratch/stall_guard/stop_request_evidence.md`). A second
  one, or a turn that cannot move, is raised; `server/app.py` (`after_stall`, and `code_frames` for a
  stream that began) then offers the turn to `CODE.serve(..., stalled=True)`, which treats it like a
  captcha (`decide(stalled=True)`), else the 504 stands. A stall after output is an `ErrorEvent`.
- **Bounds**: at most `fallback.MAX_SENDS` (8) sends per request (and `code_handoff.EXTRA_SENDS`, 2, for a summary in the web
  chat of the Qwen Code account that a conversation leaves), counted in
  `ChatRequest.sends` (a `SendBudget` the server creates, so the 401 re-run shares it). The last
  allowed send returns even a refusal. Image, video and TTS turns never change model or chat, and
  a video is never sent twice.
- The turn holds a `concurrency.TURNS` slot from its first send to its end (a video gives it
  back before polling); the cache closes the backend's generator when its consumer stops, so
  the slot frees at once. Every send in the loop first waits `TURNS.pace()`, so re-sends are paced
  like first sends.

The response's `model` stays the requested one; `X-Qwen-Model` and `qwen_model` name the model
that answered (`ChatRequest.on_model`). The cache keys a reply under the requested model, so
the next turn continues the same chat starting from the requested model again.

## At start

With Qwen as default, `server/app.py` `_background`: start or attach to the browser; when it is logged in, read the
live model list (`model_info.LIVE`, so chat-reuse caps use Qwen's numbers), the account
settings (`account.ACCOUNT`) and Qwen's usage (`usage.USAGE`), then read the account again every hour.
All are GETs (and the member plan's read-only POST query); a failure is only logged. `_watch_updates`
runs `updates.UPDATES.watch()` (GitHub, unless `QWEN_PROXY_UPDATE_CHECK=off`). Neither runs when
`create_app` gets a `backend_factory` (tests).

[Local assistance](GUIDE.md#local-assistance) is off by default. `external` uses an existing
loopback server such as llama.cpp on Windows or MLX-VLM. An explicit `QWEN_PROXY_MLX_URL` selects
the standard OpenAI Chat Completions request body. No endpoint credentials are sent. Without a URL,
the proxy uses `127.0.0.1` and `QWEN_PROXY_MLX_PORT`. `QWEN_PROXY_MLX_MODEL_ID` overrides the MLX
preset's model ID for external requests. Only an explicit local choice of `managed` on Apple Silicon
allows startup to install MLX-VLM in a private virtual environment and download and load the
selected weights. Weekly upgrades of that environment are a separate opt-in, checked at startup.

## Tests

`tests/`, run with `.venv\Scripts\python -m pytest -q`. Unit tests per module
(`test_<lane>_<module>.py`) use fakes from `tests/fakes.py` (`FakeTransport`, `FakeBackend`).
`test_integration_chat.py` and `test_integration_entrypoints.py` run the real modules together
with fakes only at the edge: a scripted Transport, a local aiohttp "Qwen" for `HttpTransport`,
a stubbed `uvicorn.run`, and a fake MCP SDK connection. Nothing talks to the live Qwen; the
live check (browser and `QWEN_BROWSER=0` modes) is manual (§15).
