# Neura dashboard API

Paths under `~/.neura` assume a new installation. See [Migration](MIGRATION.md) for existing data and custom paths.

The page at `/ui` (files in `src/qwen_proxy/server/ui/`) talks only to the routes below, all served by
`src/qwen_proxy/server/dashboard.py`. This file describes what the server actually does; where that differs
from the first contract (`_scratch/dashboard/CONTRACT.md`), the difference is marked **(deviation)**.

## The page

Plain HTML, CSS and ES modules in `ui/` (no build step, no CDN, nothing fetched from outside): `index.html`,
`assets/tokens.css` (type, spacing and the light and dark palettes), `assets/app.css`, `assets/app.js` (navigation,
heartbeat, banners, shortcuts) and one module per tab. Every value from the server or from a model goes into the
page as text (`textContent` or text nodes); nothing sets `innerHTML`.

- **Navigation.** A rail on the left groups the tabs: *Monitor* (Overview, Chat, Requests, Logs) and *Configure*
  (Providers, Local models, Accounts, Projects, Qwen chats, MCP, Models, Settings). The open tab is in the URL hash (`/ui#requests`), so a reload or a
  bookmark comes back to it. Below 900 px the rail becomes a bar across the top whose tabs scroll sideways (below 820 px
  only the open tab keeps its name beside its icon). The top bar shows the usage strip (Agent limit, chat limit, reset cards) and the
  update notice on every tab; the captcha and "not responding" banners sit under it.
- **[Verification from a phone](GUIDE.md#verification-from-a-phone).** The banner's **Verification page** link
  opens `/ui#verify`. This page shares the dashboard's access, status polling and browser controls.
  It shows **Recheck proxy tab** only during a local cooldown. Refreshing status never resends a request.
  `/ui#verify/<account id>` is the page of one added account. It stays with that account while others get a captcha, says
  when it is solved, and then offers the next one that waits. `/ui#verify` is the default account's page; while that one
  needs nothing it shows whichever account does. So it is for an unknown id and for a viewer that is not shown the
  added accounts. *Get an alert on your phone next time* opens **Settings → Phone & WireGuard**. The verification page itself
  never asks for the topic.
- **[Captchas on your phone](GUIDE.md#solve-it-from-your-phone).** A part of the verification page (`captcha_view.js`). At the computer itself it has the card
  *Solve it on your phone* with the switch. While that is on and the account shown has a captcha that can be solved there, the page has *Solve it here*, before
  *Open Jump Desktop*. Opened on a phone by the link of an alert, it shows the captcha at once. The view names the computer and, with several accounts, the account.
  Below the live picture are *Reload the page* and *Done*; *Connect again* comes after a lost connection, a session that is over or when another device had it open.
  A view that ended by itself says "This view has ended. It does after a pause, and after 10 minutes at the latest." When the connection never opened, also because the
  computer refused the device, it says "The connection could not be opened" and to open the page at the computer's own WireGuard address: a browser does not tell the page why.
  Without WireGuard the switch can be switched off, but not on. With a value from outside the page (`can_change` false) it is fixed.
  The page sends each event of the finger once and at once, and adds and drops none. The routes are [below](#captcha-view).
- **Accounts.** The browser and [Qwen Code accounts](ACCOUNTS.md) with their state, group and current limits; the groups with their
  accounts in order of use and their projects; what moves a turn at a limit, or that no group has a second account that is on; and the
  latest moves. *New group*, *Edit* and *Delete* change the groups, the
  arrow buttons the order, *Rename* and the switch an added account. The switch *Moving at a limit* is `QWEN_PROXY_ROTATE`, and works at once.
  - *Add account* (with one account the form is on the page itself) has a name filled in and *Let it take over when ... meets a limit* ticked;
    with several groups it asks which one instead. It adds the account, puts it in the group and opens its Chrome. The steps that follow (Chrome opens, sign in
    there, Qwen confirms it) come from `signin`, so they are the same in the dialog, on the account's card, after a reload and on another device.
    Closing the dialog or the page ends nothing, *Cancel* does. *Also use Qwen Code with it* starts that login by itself once somebody
    is signed in, also after a *Try again*, as long as the page is open; *Use Qwen Code with ...* does it later.
  - *Sign in*, *Open Chrome* and *Try again* are on each card that needs them, the default accounts' too. Each `reason` of a failed sign-in has its
    words in `signin.js`; the server's `message` is shown where it knows more.
  - *Remove* says what stays at Qwen and whether a Chrome window closes, deletes the Chrome profile, the list of its chats and its Qwen Code account unless that is unticked, and
    wants the name typed. The server's `notice`, for example what could not be deleted, shows at the top of the page and gets the focus.

  A server without these routes (its accounts have no `signin`) gets the commands instead. The page reads `GET /ui/api/accounts` every 15 s
  while it is open, every 2 s while a sign-in is waited for. A save first reads the group again and is refused when it was changed somewhere else, because it replaces the
  whole group. The default accounts have no switch. With a damaged `accounts.json` the page shows what is wrong and changes nothing.
  - *Adjust moving* has the settings for a move at a limit as switches, buttons and two sliders ([what each one sets](ACCOUNTS.md#adjust-moving)). A slider saves once, when it is let go of (`swap.js`).
- **[Accounts of another device](ACCOUNTS.md#accounts-of-another-device).** Only on the dashboard of this computer itself (`link.js`, `nodes.js`). They are ordinary cards with the name of their computer. *Add account* finds
  and links a computer. The question of a computer that asks, and the one whether the numbers are the same, stand at the top of every tab. *Computers that use my accounts* gives and takes the permissions
  (*Let it use my accounts*, *Change*, *Revoke*), makes a code and blocks. *Adjust moving* says the order for Qwen4-max in words, with the backup models that count now, also those of a rule of your own. The page reads
  `GET /ui/api/nodes` every 15 s, and `GET /ui/api/link` while `/health` says that a question waits.
- **Text chat through another computer.** An older, separate feature, in the last card of **Accounts**. It is shown only when there is such a share, in either direction. On the host, *Share from this computer* lets you share one signed-in browser account with a particular paired hub. Sharing is off by default, even for hubs with *Manage*. Keep the account's browser running on the host. Use *Switch account* or *Revoke* here to change it. On the hub, *Refresh sharing* and choose *Chat* under *Chat through another computer*. See the [Z13 and Mac walkthrough](LOCAL.md#qwen-on-separate-computers).
- **Estimated chat usage.** The Usage dialog has a block *Chat usage, estimated*: for each model the messages and tokens
  Neura sent since the last limit and, once enough full periods are recorded, how much of the limit that is. This is
  always a range ("Estimate: 41% to 73% of the limit used"), drawn solid up to its lower end and hatched up to its upper one, with
  its confidence and what it rests on; or "at least 36%", with the server's reason, when only the lower end is known. Before that it says
  what is missing. The percentage of the *Agent limit* above it is Qwen's own.
- **Usage history.** *History* beside *Details* on the Overview (also in the Usage dialog and in the command palette) shows what Neura
  itself sent, per account and model, for the last 1, 7, 30, 90 or 180 days, and every limit it met: how often, when last, and when it was
  over (seen by a message that got through, else as Qwen had said). *How much went out before each limit* unfolds the amounts between
  one limit and the next. On a phone each row becomes a block, so nothing scrolls sideways (`history.js`, class `table-stack`). In a
  terminal: `neura usage history`.
- **Qwen chats.** *Delete chats unused for 7 days* (the days can be changed; the project chosen above narrows it) says how many there are,
  names the account and lists them, and asks once: you type `DELETE <n>`. It then sends exactly these ids in batches of 200 and shows how
  far it is in the page itself, not in a dialog, so a captcha banner can be used meanwhile. Before each batch it reads the list again: a chat that
  was used or removed since stays out, and none is added; the server looks once more right before it asks Qwen (`older_than`, below). It stops at the first error, captcha, lost answer or after *Stop*, says how
  many are left, and the button goes on with those (`chats_clean.js`). In a terminal: `neura chats prune`.
  **With several accounts** the tab shows the chats of all of them, whose each one is, and a choice of one account or all (`chat_owners.js`).
  The button takes one account after the other, with one confirmation that counts the chats of each. An account whose Chrome is not open, or
  whose sign-in is missing or not confirmed, keeps its chats: the page names it, says why and links to *Accounts*; no Chrome is started for a
  deletion. A captcha, a limit or an error stops that account only, and the result says per account what went and what is left. Chats of an
  account that was removed can only be forgotten. *Delete at Qwen* for selected chats works the same way, and keeps a chat that is answering right now.
  Even the default Chrome must have the login that made the chat. With no confirmation from then, as for older records, only *Forget* is available here.
  To delete the chat itself, use chat.qwen.ai. *Forget* drops the local record and stops automatic reuse in this server, as does a successful deletion.
  A client can still explicitly request a forgotten chat by `conversation_id`.
  To fix empty titles, `Untitled chat` or titles starting with `[`, tick the chats and choose *Preview titles*. Compare the recorded and
  proposed titles by account and check which chats are excluded. The preview uses the saved request, not a live read of Qwen: *Rename*
  can overwrite a title you edited there. Confirm once for all the changes shown. Keep the page open; it reports progress between batches
  of up to 200 per account. *Stop* leaves the current batch to finish. If a rename is unconfirmed, check the title on chat.qwen.ai
  before trying again (`chats_retitle.js`). Without a saved request there is no title to preview.
  For the default browser or configured API key: `neura chats retitle --dry-run` to preview, `neura chats retitle` to rename.
  Unlike the dashboard, this command does not check the recorded owner.
- **Projects.** *Routing* has the two switches that let a request choose its project (`QWEN_PROJECT_HEADER` as *By model id*,
  `QWEN_PROJECT_FROM_PROMPT` as *By the agent's folder*); they apply at once. Each row has *Make default*, and *Folder* to add a folder, which
  also turns the folder switch on unless you untick that. Taking a folder away is a change of `QWEN_PROJECT_MAP` in Settings.
- **Logs.** *Copy* and *Download* take the lines on the screen, with the filter and level chosen, as the same text: time, level, logger and
  message as shown. The server masked secrets before it kept a line; names of projects, accounts and folders are in it. Over plain HTTP
  (WireGuard) browsers offer no clipboard API, so *Copy* falls back to the older `execCommand`.
- **Not responding.** From another device, check WireGuard and whether the computer running Neura is awake. On that computer choose
  *Show Window* from the Neura icon to read the current reason and *Start* to try again. During an update, leave the app open and wait instead.
  *Last app error* in Logs and in that window is a dated summary of the last recorded unexpected error, not necessarily the current problem.
  It is separate from the live log and not part of *Copy* or *Download*. No traceback is sent to the page.
- **Launch at Login.** Under *Neura app* on Overview, use the switch for your next login on the computer running Neura.
  *Refresh app status* reads it again, for instance after a change from the icon’s menu.
- **Update.** On Overview under *Update*, or from the update notice on any tab, choose *Check for updates*. The app checks GitHub.
  Checking never installs anything. If offered, choose *Review update…*, compare the installed and proposed commits from `get2work/neura`,
  then choose *Install update*. Finish running requests, sign-ins, chat cleanup, renaming and live checks first.
  The page only knows about cleanup, renaming and live checks it has seen itself. The offer lasts at most five minutes.
  The app stops the server, replaces the package in its virtual environment and relaunches with saved settings. Leave it open. The page waits
  for the requested commit, not just a server that answers. If it can confirm that version it reloads the same tab, unless that could lose
  your work; then it offers *Reload*. If the connection breaks, the page checks again, never sends another install. Check *Show Window*
  if it cannot tell what happened. When the app cannot control this server, the page keeps the older instructions and separate *Check now*.
- **With several accounts** the usage strip, the Overview's *Weekly Agent limit* and the Usage dialog say that they are about the default account.
- **Settings.** The page arranges the rows of `GET /ui/api/settings` into cards on six sub-tabs (`settings.js` `SETTINGS_TABS`), one open at a time:

  | sub-tab | address | cards |
  |---|---|---|
  | Accounts & login | `#settings` or `#settings/accounts` | Login, Accounts, Qwen Code |
  | Captchas & pacing | `#settings/captchas` | Captchas, Pacing |
  | Phone & WireGuard | `#settings/phone` | Phone alerts, WireGuard |
  | Chats & projects | `#settings/chats` | Chats, Projects |
  | Models & answers | `#settings/models` | Models, Refusals, Local assistance |
  | System | `#settings/system` | Browser, Server, MCP, Updates and usage, Only for experts |

  A group the page does not know (a newer server) shows on *Other* (`#settings/other`).
  `#settings/QWEN_PROXY_ROTATE` opens the sub-tab of that setting, scrolls to it and marks it for a moment. Reload and Back work with
  all of them, and the command palette lists the sub-tabs.
  *Search all settings* looks through every sub-tab for all the words typed, in the label, the `QWEN_...` name, the description,
  the choices, the card's name and the current value (never of a secret, nor what is typed but not saved). Each card found says which sub-tab it is in, as a link to it there; clearing the field brings back
  the sub-tab that was open. *Changed only* shows what differs from its default, also from all sub-tabs. Such a setting has a line at its
  edge and the word "changed", and each sub-tab counts its own; while a search or *Changed only* is on, that number is instead how many it found there. A saved value that waits for a restart counts, and its row says "waits for a restart".
  What is typed but not saved stays while the sub-tab or the search changes (not over a reload): its sub-tab has a dot,
  and *Not saved yet* links to each such setting that is not on the screen.
  The limits that move a turn (`QWEN_PROXY_ROTATE_ON`) also have a checkbox each; they write the list into the text field, and *Save* stores it.
  The browser is a choice of four names or *Automatic*. A program path set outside the page can be shown but not set here.
  *Only for experts* folds the 12 read-only settings into one line. Searching or opening a setting by its address unfolds the rows that match.
  When the server asks for confirmation, the page shows its question, with *Cancel* focused. Only a yes repeats that change with `confirm: true`.
- **Phone alerts.** *Turn on alerts* makes a random topic on ntfy.sh and shows how to subscribe. On Android the link opens the ntfy app;
  on iPhone tap **+** in ntfy and paste the topic. There is also a web link. Allow notifications, then press *Send a test alert*.
  The answer tells you whether the service accepted it, not whether your phone showed it. Choose where a tap leads: the verification page
  over WireGuard, Jump Desktop, or no link. *Subscribe a phone* shows the topic again; *New topic* means subscribing again on every device.
  Anyone with the topic can read and send alerts. The page does not put it in the dashboard address or browser storage. *Turn off* forgets it.
  To use your own server, unfold the settings below the choices and save the full HTTPS topic address.
  Captcha, login and test alerts name this computer. Change the name with a [device label](GUIDE.md#mobile-alerts-with-ntfy), or clear it to send none.
  Separately, you can show all [hubs paired in the app](LOCAL.md#private-devices) whether a captcha needs you. This is off by default and doesn't require ntfy.
- **WireGuard.** Enter this computer's private address and network prefix, for example `10.77.0.5/24`, then *Save* and *Restart now*.
  Every device in that network can do everything on the dashboard, including adding MCP servers that run programs on this computer.
  This does not set up the tunnel. The card shows whether Neura is listening. When listening with a prefix that permits peers, use *Copy* to try the full dashboard URL on another trusted device. `/32` excludes other devices.
  On Windows, *Connections → WireGuard → Set up WireGuard* (or *Manage WireGuard*) in the app opens `#settings/phone`. The [firewall check](GUIDE.md#wireguard) in the app's window works without the dashboard; the [ports and firewall manager](#ports-and-firewall) is a part of it. Neither check proves remote access.
- **Local assistance.** On the Overview, *Set up a local model* opens the card in **Settings → Models & answers**. For a server already
  running on this computer, enter the address and model ID and choose *Save and test*. On a Mac with Apple silicon the page can instead
  install and start a model, with optional automatic package updates. During setup the card shows the current step and how much has downloaded,
  updated every two seconds while visible. *Stop* leaves the download on disk. After a failure, use *Try again*. *Test* asks one short question.
  Reply review is separate: *All web replies* sends an excerpt of every web text answer to the local model and holds the answer back until review.
  Changes apply without restarting. Unfold the rows below for individual settings, including the port and time limit.
- **Restart.** While saved settings wait for a restart, a bar on every tab names them and has *Restart now*; so does the row of each in Settings. Without any,
  *Restart now* is on the Overview beside *Health*, and *Restart Neura* in the command palette (`restart.js`). It works while the Neura app runs the server
  ([desktop.md](desktop.md#use-the-window-and-menu)); otherwise the server's reason stands there instead. The page asks first only when it costs something: replies that run,
  a sign-in, cleanup, rename or live check under way, another address afterwards, a live check report or what is typed and not saved, also when it could not check that. Then it waits, usually 5 to 15 seconds, and
  loads the same tab again; after two minutes it says where to look. If something was typed since, it offers *Reload* instead. Settings that kept the server from
  starting and were put back are listed on every tab, each with *Open the setting*, until *OK*.
- **Per-model limits.** Qwen can stop one model (say Qwen4-Max) while the account's chat limit and the other models
  are fine; the usage object lists those in `models` (see `GET /ui/api/usage`). While one is listed the strip says so in
  the warning colour beside "Chat available" ("Qwen4-Max limit reached · back in 11h 10m", "reset time unknown", or
  "2 model limits reached · next back in ..." for several), and its label and the Usage dialog (*Model limits* row) give
  each model, Qwen's message and the exact time. When the top bar has no room the strip drops that time, then the
  Agent limit's reset time (`usage.js` `fit()`). Every countdown ticks each second (`limits.js` `liveText`, one timer
  for the page, none while it is hidden) and stops at "now"; the page then reads the usage once more, and the mark goes
  when the read no longer lists the model. A limit covers every id of that model: `-thinking`, `-fast`, `-nothink` and
  `@project` ids, not `code/` ones (Qwen Code has its own limit).
- **Overview.** The limits hero (with a *Model limits* row across it only while some model is limited), the recent
  chat requests (median total and first byte, errors, a sparkline of the last turns from `/ui/api/requests`), the doctor checks with *Re-read the account*, twelve health tiles (the last,
  *Typical chat turn*, reads `/health.timing`), the Qwen Code card (login, and *When to use it*, which saves `QWEN_CODE_MODE` and applies from the next turn on), the update card, reset cards and credits, and the
  server's version, base URL and start time. The status is polled every 5 s on this tab and while a chat reply
  streams, else every 10 s, and never while the page is hidden.
- **Requests.** Above the table, *Tokens* adds up what each provider reported as sent and received in the last 24 hours, the last 30 days and all time
  ([what is counted](GUIDE.md#what-neura-sent)); *Exact numbers* shows them unrounded. Below it, the ring buffer as a sortable table with *All / Errors / Running / Web chat / Qwen Code* filters (and
  *Model limit* while some kept request was refused for one) and a text filter ("model limit" finds those too). A
  request refused with `model_quota_exhausted` shows "model limit" in its status cell and Qwen's message, not a bare 429.
  Each row's timing bar is split into the `timing` segments above; the details add the request's
  *Web stream* (`bytes`, `empty_chunks`, `alternative_chunks`), *Stall guard* (`stalls`, whose time is in retry) and
  a *stalled* badge on the row. The summary line counts stalled requests too. Once accounts were added, *Account* says which
  one the request used (the last one, if it moved), and *Moved* from which account to which, and why. The text filter finds
  these with "moved".
- **Models.** Each id of a limited model has a "limit reached · back in ..." badge with the message and reset time.
- **Modes and appearance.** Light, dark, or the system's setting, and an accent colour: six named accents (the old
  rt_ui theme names, Tundra by default) or a custom colour that is moved in lightness until its text and fills reach
  4.5:1 (3:1 for fills) in the current mode. `theme-boot.js` applies the saved choice before the first paint;
  `theme.js` is the *Appearance* dialog behind the rail's palette button; the moon/sun button switches the mode.
- **Command palette.** `Ctrl+K` (`Cmd+K` on a Mac) or the search button in the top bar: go to any tab, switch the
  mode, open Appearance, open or re-read the usage, start a new chat, attach files to a chat message. Type to filter,
  arrows to move, Enter to run, Esc to close.
- **Keyboard.** The tab list is one Tab stop; arrow keys (up/down in the rail, left/right in the narrow bar), Home and
  End move between tabs. `/` focuses the open tab's filter, or the chat's message box. In the chat: Enter sends,
  Shift+Enter starts a new line, Esc stops a reply, Ctrl+U attaches files. Every control shows a focus ring; dialogs
  keep Tab inside them and give focus back when they close.

### Live check

Open **Overview → Checks → Live check**. Opening it only reads. *Re-read the account* is separate and never starts a live check.

1. For two logins, add a browser account under **Accounts** and let it take over at a limit. Keep the default first in their group.
   **Using several accounts to get past limits may break Qwen’s terms. Qwen could restrict or close any of them, including your main one.**
2. Start with **look**. Account 1 is the default. Choose account 2 if you added several. *Review check* explains the cost and what
   can happen. *Start check* starts just the named check. Answer the questions as they come. No messages are sent without your agreement.
   A question waits up to 15 minutes. **Stop check** asks to stop; messages already on the way can still count. Hiding the panel does not stop it.
3. Use **chrome** from a different browser: you may be asked to quit your everyday Chrome. **all** checks both logins, including
   simultaneous messages and a follow-up. Look in each account’s Chrome when asked. Only you can tell which login really got a chat.
4. **restart** starts a conversation. Once it tells you to, quit Neura, quit account 2’s Chrome and start Neura again.
   Within an hour, open **Overview → Checks → Live check** again and choose **after-restart** with the same account 2. It asks again
   before sending the remaining messages. It does not restart or resume by itself.
5. Close other programs using Neura before **move**, **code** or **summary**. Settings changes apply to them too.
   *Settings* opens separately so you can follow the directions. **code** uses the first group with two Qwen Code accounts.
   **summary** uses about 36,000 tokens. **happened** is for a real limit or captcha, before restarting. Don’t try to cause one.
6. **Copy report** copies only *Report to share*. Copy before another check or a restart. The directions can contain test words
   and chat addresses: keep them private. Use **undo** even if you stopped early, to see what to put back and which test chats to delete.

One check is shared across the dashboard, including trusted WireGuard devices. Opening the panel again reads its latest state
(`GET /ui/api/live-check`). While active it checks every 1.5 s on the visible Overview. `POST /ui/api/live-check/start`
takes the snapshot’s `id`, `check`, `confirm: true` and optionally a `second` browser account id. `/answer` takes `id`, `question`
(the question id) and `answer` (the chosen value); `/cancel` takes `id`. All return the full snapshot. Only a completed `restart`
with `restart_ready: true` shows the instructions to continue after restarting. A stale click gets 409;
the page reads again instead of repeating it. See [the live test guide](LIVE_TEST.md) for costs and the optional commands.

### Providers

`/ui#providers` shows the Qwen concurrency limit. A limit of 0 adds no cap. The [dashboard API](#read-routes) reports timing for recent completed chat and text requests, including failures. Last usage is the most recent available token total, **not quota remaining**. `measured` means Qwen reported a count; `unavailable` means no count, not zero.

**The Freebuff card** (`freebuff.js`) is below it. [Read this before you switch it on](PROVIDERS.md#before-you-use-freebuff).

- *Use Freebuff* is the switch (`QWEN_PROXY_FREEBUFF`). While it is off, *Before you switch it on* is open; later the same text is under *What to know about Freebuff*. With a value from outside the page (`can_change` false) the switch is fixed.
- While it is on, the card says the [state](PROVIDERS.md#freebuff-states-and-errors) in one sentence, with a time only when Freebuff shows one. *Open window* starts the Chrome or brings its window to the front. Below are the last model, the requests that wait, the connected services and the last error.
- *Connected services* says the names, *none*, *not read* or *cannot be read (confirmed)*. When services are connected, or Neura does not know them, the card asks: *Confirm this list* or *Confirm without a list*. Until then requests with tools or results of tools are refused. *Open window* makes Neura look again. The card asks again when the list changes.
- *Projects* has those that Neura used since it started and those with instructions, never a list of all in the account. *Add project* and *Change* edit the instructions. While *By model id* on the [Projects tab](GUIDE.md#per-request-projects) is off, the card says that a model name with a project is refused, with a link to the switch. It shows no number of files: Neura does not know it.
- On another device the state and the projects work. The switch, *Open window* and the confirmation do not, and the card says so.

The card reads its route every 60 s while the tab is open, and every 2 s while the window starts and for 10 minutes after *Open window*, until the state is *Ready*. A server without the route has no card. The routes are [below](#freebuff-api).

Requests to Freebuff have a filter of their own in **Requests**, once there are any, and **Models** lists the model while Freebuff is on. The **Chat** tab does not offer it. **Tokens** shows separate totals for **Qwen**, **Freebuff** and **Local models**, listing only the providers you have used.

### Local models

`/ui#local` manages one chat target. **Connect** uses a server on the proxy computer; **Managed** can install and run one. See [setup, hardware and client examples](PROVIDERS.md#local-inference). This is independent of Qwen's **Providers** cap and **Settings → Models & answers → Local assistance** for web reply repair and review.

**Proxy host** describes the machine running Neura, not the browser or an external server's actual device use. In **Managed**, select **Preview plan** before saving. **Apply suggestions** edits the draft, not the running model. Review any change in quantization, context or concurrency. A smaller quant can mean a new download and a change in answer quality.

**Detect hardware** refreshes software and model discovery as well as hardware. **Detection details** distinguishes the private chat runtime from the separate assistant, system installations and Python environments. **No private copy** doesn't mean MLX is absent. On the host, use **Model inventory → Use model**, check **Runtime source** and review the draft. Expand **Conversation & reply length** or **Sampling** for sliders and exact values; **?** explains each setting. See [reuse and detection](LOCAL.md#reuse-an-installed-model) and [removal and recovery](LOCAL.md#remove-and-recover-weights).

Expand **Compare runtimes** in the plan, then a candidate row to see the minimum version, repository and six separate checks. **Installed** means a runtime was found, **Installable** that the host can provision it, **Compatible** that the format matches, **Recommended** that the planner chose it, **Running** that a worker is live and **Verified** that the running configuration passed inference. An installed runtime can still require an update. The candidate status is separate from the current server's lifecycle:

| Candidate | Meaning and next step |
|---|---|
| Verified (`ready`) | The running selection passed inference. Check the accelerator and version in **Current server**. |
| Installable or Installed (`installable`) | Can attempt setup, including starting an already installed but unverified runtime. |
| Update required (`update_required`) | Installed version below the [feature minimum](PROVIDERS.md#install-update-and-recover). Update or change the selection. |
| Repair required (`repair_required`) | Incomplete installation. Review and confirm **Repair and start**. |
| Incompatible (`incompatible`) | Change the model format, repository or engine. |
| Unavailable (`unavailable`) | Check host support, drivers, free disk and memory. |

After failure, review the reason for each attempt. **Review alternative** shows the proposed engine, accelerator and repository before consent. Check the actual running version after an update: a failed replacement can leave a compatible previous runtime in use only if it too passes startup verification.

**Host activity** separates [whole-host memory from server RSS](LOCAL.md#read-memory-usage) and shows queue counts. **Requested and effective settings** separates launch choices from runtime reports. Use **Benchmarks → Optimize for context** to [test a target window and compare installed models](LOCAL.md#optimize-for-context) on the selected host. Use [MCP readiness](LOCAL.md#check-mcp-readiness) to check how the model handles synthetic tools. The short startup check tests neither long-context retrieval nor tool use.

**Benchmarks · Running** jumps to [live stages and timing](LOCAL.md#follow-a-run). The visible tab normally polls every 1.5 seconds during a run or cancellation. **Host now** charts recent whole-host CPU and GPU readings, not trial averages. In **Trial history**, filter and sort the saved rows, then use **Compare selected** to [inspect optimizer trials side by side](LOCAL.md#compare-before-applying). This doesn't start a run or change the recommendation.

On the host, **Load settings** fills **Quick setup** from [Saved model configurations](LOCAL.md#switch-managed-models) or [a trial in history or comparison](LOCAL.md#load-settings-from-a-trial). Review the draft before saving. Reloading discards unsaved changes.

Under **Devices**, [pair the apps](LOCAL.md#pair-in-the-app) directly on each computer. Device cards show host readings by refresh and model performance by request. With **Manage** access, check **Setup and server actions** before changing a model. Switching targets reloads the dashboard and loses unsaved drafts. **Device chat** has a separate one-prompt destination and authorization, not a global route.

**Recent performance** groups the last 120 local samples in memory by public model ID, not by engine or settings. The graphs show up to 30 recent requests for the selected ID, oldest first, with median and peak. Total time and time to first token (TTFT) are measured at the proxy from the upstream send, including failed attempts when measured. TTFT can include reasoning and does not measure when you first saw text; non-streamed requests have no TTFT measurement. Output speed is reported completion tokens divided by total seconds for successful turns, including the wait. **Request details** shows individual times, results and input and output token counts. Gaps mean missing measurements, not zero.

### Share MCP tools

Open **MCP** (`/ui#mcp`) locally on both computers. **Share** sends a [configuration copy](LOCAL.md#copy-an-mcp-server) for local review and import, not a grant. The recipient can edit it in **Review & add**.

To run tools on the original computer instead, choose **Share tools** on an enabled server, select a trusted device and use **Share all eligible** or **Choose tools**. Review the [preapproved tools](GUIDE.md#let-qwen-use-tools) before confirming. On the recipient, open **Use shared tools**. **Run with tools** uses the selected servers for one local task, not **Chat**. [Walkthrough](LOCAL.md#share-mcp-tools) · [Paired MCP API](#paired-mcp-api)

### The Chat tab

**Qwen on device** opens the same separate dialog as **Accounts**. Select the host, review the device ID and fixed web model, then choose **Start chat**. Each **Send** includes this dialog's previous turns, not the main chat's history, attachments or API key. The host makes a new Qwen web request and returns one plain-text reply. No tools, relay to another device or fallback. **Stop** can't recall a message already sent. **Close** clears the dialog, not the host account's Qwen history. [Sharing limits and trust](ACCOUNTS.md#text-chat-through-another-computer).

The main chat talks to the proxy's own `POST /v1/chat/completions` with `stream: true`, the way an agent does (same origin, so the
CSP's `connect-src 'self'` covers it; `/v1` needs no dashboard token). Qwen chat sends a per-chat agent ID. Local chat omits that ID and the Qwen API key. Check delivery before retrying an interrupted turn.

For local chat choose **Local** in the provider selector and use the exact `local/…` ID. For a [paired device](LOCAL.md#select-a-device), choose its **Remote** group and model; each turn sends history to that device. Switching provider, device, model or project clears the conversation, draft and attachments after confirmation. Local turns do not consume Qwen quota. Only inline user images are supported as attachments, and only with **Allow pictures** enabled.

Qwen chat turns count against the same Qwen limits
as your agents' turns: the chat limit on the web models, the weekly Agent limit on `code/` models; they show up in
Requests. The picker uses `GET /v1/models` for Qwen (web chat, each project, Qwen Code) and `GET /v1/models?provider=local` for this computer, plus `GET /ui/api/local/devices` for eligible remote models. Replies stream
with the reasoning collapsed above the answer, Markdown built as DOM (links only for http, https and mailto), code
blocks coloured by `highlight.js` (a small tokenizer for C-like, Python, shell, SQL, JSON, CSS, HTML/XML, YAML/TOML
and diff; text nodes only; plain above 60 000 characters), and the first-token time, total and token counts under
each reply. A captcha, a hard block, keep-alives ("Qwen is quiet") and errors show in the reply itself; a 429 also
refreshes the usage strip. A failed reply offers *Retry* and *Edit and send again* (the message and its attachments
go back into the box; later turns are removed).

- **Rendering cost and failures.** `markdown.js` is linear in the reply (one inline pass, emphasis on a delimiter
  stack, a link's text never parsed for links again); quotes and lists nest at most 16 deep, inline elements 16 deep,
  tables 64 columns; deeper markup reads as text. While a reply streams, its finished blocks (up to the last blank
  line outside a fence, `settled()`) are rendered once and only the rest again, at most every 60 ms (longer when a
  redraw is slow, up to 1 s); the whole reply is rendered once more when it ends. If the renderer throws, the reply
  shows as plain text with "Could not format this reply"; the turn always ends with Send, Stop and the model picker
  usable and the stream reader released. Tables keyed by server or model values (error codes, fence languages, file
  extensions, check states) have no inherited keys. In Requests, Logs and Overview one row the page cannot show is
  logged to the console and the others keep updating.

- **Attachments.** The clip button (or Ctrl+U) opens a file picker for several files; files can also be dropped
  anywhere on the tab or pasted into the message box (a pasted screenshot is named `pasted-HHMMSS.png`). Each shows
  as a chip with a thumbnail or type icon, its name, size and type, and a Remove button (a Tab stop; while a file is
  being read it stops the read). Files are read with `FileReader` into base64 `data:` URLs, with progress on the
  chip, so the page does not freeze; Send waits until they are read. A sent message shows its images as thumbnails
  that open larger and its files with name and size.
- **What is sent.** The user message's `content` becomes an array: the typed text as `{"type": "text"}` (left out
  when there is none), PNG, JPEG, GIF, WebP and BMP images as `{"type": "image_url", "image_url": {"url":
  "data:..."}}`, and every other file as `{"type": "file", "file": {"filename", "file_data": "data:..."}}`. A message
  without attachments stays a plain string. Every turn sends the whole conversation again, earlier attachments
  included, exactly as first sent (the proxy reuses its Qwen chat only while the earlier messages come back
  unchanged); the reply's status line says how much is on its way ("Sending 3 attachments, 20.6 MB in all") and Stop
  cancels the upload too.
- **Limits checked before reading**, as `src/qwen_proxy/attachments.py` has them (the constants are at the top of
  `assets/attachments.js`): 20 MB per file; 5 files besides images and 5 images per message (`MAX_FILES_PER_MESSAGE`,
`MAX_IMAGES`; files or images over the count are not added and a note says so); a name
  of at most 255 characters without control characters; no empty files, folders, archives, programs, audio or video
  (Qwen takes PDF, Word, Excel, PowerPoint, text and images; an unknown type is left to the server, which takes any
  file whose bytes are text). A refused file stays as a red chip saying why and blocks Send until it is removed;
  files over the count are not added and a note says so. With a `code/` model selected, a file that is neither an
  image nor text is marked amber (Qwen Code takes images and inlines text files only): the first Send only warns,
  a second one sends it anyway. When the server refuses a request (a 400), its own message is shown in the reply.
- **API key.** *API key* in the chat's header opens a field for a Qwen API key, only needed when the server has no
  Qwen login of its own (browser-less without `QWEN_API_KEY`); it is sent as `Authorization: Bearer` with the chat's
  `/v1` requests. A 401 reply offers *Set an API key*. The key is held in the page's memory only: it is never
  written to the browser's storage, the field shows it masked, and it stays set across *New chat* until *Clear* or a
  reload.
- **Model limits.** The picker marks the ids of a limited model ("qwen4-max · limit reached, back 03:00", greyed but
  still choosable: the limit may be over when it is sent) and, while one is chosen, a note under the picker says until
  when, with a live countdown. A 429 `model_quota_exhausted` (its body's `error.model` and `error.recovers_at`, else
  `Retry-After`) shows a card naming the model and its reset time, with *Send to X* for up to two other models of the
  same route (plain ids first) besides *Retry* and *Edit*; it has no Retry-After countdown.
- **Retry-After.** For other 429s and 503 `qwen_blocked` with `Retry-After`, the error card counts down each
  second, then marks *Retry* as the button to press. The countdown stops when the card is gone (Retry, Edit) or a
  new chat starts. For `qwen_blocked`, `error.scope` is `proxy_web_session`, `error.retry_after` matches the header
  in seconds and `error.retry_at` is the local deadline (ISO 8601 with offset), not a reset time from Qwen.
  An already open stream carries the same error fields in SSE, without a new header.

### What is stored where

| What | Where | How long |
|---|---|---|
| Appearance (`{"mode", "accent", "custom"}`) | `localStorage["qwen-proxy.theme"]` | until changed |
| The chat's chosen model | `localStorage["qwen-proxy.chat.model"]` | until changed; for remote models only the Local provider is remembered |
| The page's copy of the conversation and attachments | page memory | until starting over, a reload or closing the tab |
| Setup device ID | `sessionStorage` (`qwen-proxy.local-device`) | this tab, across reloads |
| Managed profiles, last verified configuration and benchmark results | `local-profiles/`, `local_last_working.json`, `local_benchmarks.json` in the proxy configuration directory | across restarts; up to 64 benchmark records |
| Active local inference settings and saved managed configurations | `local_inference.json` and `local_model_settings.json` in the proxy configuration directory | across restarts; up to 64 managed configurations |
| Freebuff's login | `freebuff-browser/` in the proxy configuration directory, the profile of its Chrome | until you sign out there or delete the folder |
| Instructions of Freebuff's projects, which connected services were confirmed, and the hash of a text of Neura while it is in Freebuff's message box and not sent | `freebuff.json` in the proxy configuration directory | until changed |
| The chat's API key | this page's memory only | until Clear, a reload or closing the tab (New chat keeps it) |
| The dashboard token (`/ui/api/session`) | `api.js` module memory | until a reload |

The dashboard writes nothing else to its browser's storage; prompts and replies are never kept by the server's request log. This does not cover Qwen's own history or memory.

## Serving and security

- `GET /ui`, `GET /ui/` → `index.html`; `GET /ui/assets/{file}` → `.css`, `.js`, `.svg` from `ui/assets/` only.
  A name with `..`, `/`, `\`, `:`, a NUL or a leading dot, another extension, or a file that resolves outside
  `ui/assets/` is 404. Any other `/ui` path is 404. Missing `index.html` is 503 `ui_missing`.
- Every `/ui*` response carries `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`,
  `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY` and the CSP
  `default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'`.
- The Host/Origin guard (`server/guard.py`) runs first. `/ui*` never gets CORS headers or preflight answers,
  even for origins in `QWEN_PROXY_ALLOWED_ORIGINS` **(deviation: stricter than the API)**.
- `QWEN_PROXY_UI=0` (`serve --no-ui`) makes every `/ui*` path 404. The page reads the value per request, but a
  change made from the dashboard is reported as needing a restart.
- Write bodies must be `Content-Type: application/json` (415 otherwise).
- Errors: `{"error": {"message", "type", "code"}}`; validation errors of forms add `"fields": {field: message}`.

### Tokens and origins

The dashboard is on loopback by default. The optional [WireGuard listener](GUIDE.md#wireguard) serves the
same `/ui` on the private IP and port. Every permitted peer can administer the proxy. The checks below protect
against other sites, not against a peer: there is no separate dashboard password. Open the page at the private
address so its API requests use that same origin. `--no-ui` disables the dashboard on both listeners.

| Route kind | Needs |
|---|---|
| `GET /ui/api/session` | `Sec-Fetch-Site` absent or `same-origin`, and no `Origin` other than the page's own → else 403 `forbidden` |
| other `GET /ui/api/*` | `Sec-Fetch-Site` absent (curl, scripts), `same-origin` or `none` (typed in the address bar) → else 403 `forbidden` |
| every POST/PUT/DELETE | `X-QP-Token` (403 `bad_ui_token`, constant-time compare) AND the same-origin check below |
| the WebSocket of the [captcha view](#captcha-view) | exact `Host` and `Origin` of the dashboard, from this computer or a trusted WireGuard peer. Any other WebSocket path is refused |

The primary listener requires `Sec-Fetch-Site: same-origin` for writes. Browsers can omit Fetch Metadata over
private HTTP, so the WireGuard listener requires the exact `Origin` (e.g. `http://10.77.0.5:8090`) for every
write. If `Sec-Fetch-Site` is present it must be `same-origin`. A failed check returns 403.

No dashboard GET starts a model or MCP server or writes settings. That is why listing an MCP server's tools (it starts the server) and listing Claude Code's servers (it replaces the import keys) are POSTs
**(deviation from the first contract, where both were GETs)**. The same-origin checks stop other tools and pages
from making changes by accident. Reading local status can run short hardware probes. Reading [paired Qwen status](#paired-qwen-api) or the [accounts of other devices](#accounts-of-other-devices-api) can check this computer's default browser login with Qwen; it doesn't send a chat message.

The token is `secrets.token_urlsafe(32)`, made when the app is built and kept only in memory.

### Captcha view

A captcha live on another device, for its owner to [solve there](GUIDE.md#solve-it-from-your-phone) (`server/captcha_view_api.py`, `captcha_view.py`). Off until `QWEN_PROXY_CAPTCHA_VIEW` is on. Only for this computer itself and trusted WireGuard peers, without a pairing. Paired and linked devices and `/mcp` cannot reach these routes.

| Route | From | What it does |
|---|---|---|
| `GET /ui/api/captcha-view` | this computer, WireGuard | `{"on", "can_change", "wireguard", "here", "computer", "accounts": [{"id", "label", "kind"}]}`. `accounts` are those whose Chrome shows a captcha now; `kind` is `slider`, `puzzle` or `elsewhere` (has to be solved at the computer, see below; a hard block too). The default account's `id` is `default`. `wireguard`: an address is set. `here`: asked at the computer itself. `can_change`: `here`, and no flag, environment or `.env` value overrides the setting. Switched off it is still 200, with `on` false and no `accounts`, and the page in Chrome is not read. It returns no picture and starts no Chrome. 403 `forbidden` for anybody else. |
| `PUT /ui/api/captcha-view` | this computer only | `{"on": bool}` → the same object. Saved and used at once; `false` also ends an open view. 403 `not_here` for a WireGuard peer, 400 `invalid_request` for another body, 409 `overridden` when a flag, environment or `.env` value is in force. Needs the [dashboard write checks](#tokens-and-origins). |
| `WS /ui/api/captcha-view/socket` | this computer, WireGuard | The picture and the person's events, below. |

There is no HTTP error `off`: that the view is off is a state of the socket, or `on` false in the GET.

**The socket.** A handshake that `server/guard.py` refuses gets HTTP 403 and no state. The page's first message, within 5 seconds, is `{"account": id}`. One viewer at a time: the next one gets `busy`. Opening a session brings the Qwen tab to the front, as a minimized window has no picture, and pauses the [simulated activity](GUIDE.md#running-unattended) of that tab until it ends.

A session ends with `expired` after 2 minutes without input, after 10 minutes in all, when nothing came from the page for 4 seconds, and when more than 64 messages wait for a page that does not read them; then the next viewer can come. While the pointer is down, 2 seconds of silence are enough to release the button; the session goes on.

Server to page:

| Message | Meaning |
|---|---|
| `{"state", "account", "label", "computer"}` | One of the states below. After all but `live`, `changed` and `loading` the server closes the socket. |
| `{"picture": n, "width", "height"}`, then one binary message | The captcha's box in CSS pixels, and that picture as JPEG. Sent only when it changed. |
| `{"pong": true}` | At once for each `ping`. |

| `state` | When |
|---|---|
| `live` | The captcha is on show. |
| `changed` | Another captcha, or it moved: a new press on a new picture is needed. |
| `loading` | The page was reloaded from here. |
| `solved` | The captcha is gone, without a new load of the page. |
| `gone` | There is none: at the start, within 20 seconds after a reload from here, or after one at the computer. After a reload from here `health.captcha.last_outcome` is `reloaded`, not `solved`. Also for an account whose Chrome is not attached. |
| `blocked` | A hard block. |
| `elsewhere` | It has to be solved at the computer: it has a visible text field, is in a frame of another origin, is transparent, fading or covered by something else, or has no part in the window that can be shown alone; the page is pinch-zoomed; or a sign-in is running there. Said after 1 second, as it may still be loading (a sign-in at once). No picture is sent. The log has [one line that says why](GUIDE.md#solve-it-from-your-phone). |
| `busy` | Another viewer has it. |
| `expired` | See above. |
| `refused` | The first message was missing or wrong, a later one is not in the table below or longer than 1024 characters, or more than 3000 came within a second. |
| `off` | Switched off, or Neura stops. |
| `lost` | The tab was closed, Chrome refused a command, or the page could not be read for 5 seconds (20 after a reload). |

Page to server:

| Message | Meaning |
|---|---|
| `{"t": "down"\|"move"\|"up", "u", "v", "at", "picture"}` | One event of the person's pointer. A `down` is dropped when a last look finds the captcha gone or another one in its place. `u` and `v` are fractions of the picture, also outside 0 to 1 during a drag. `at` is the event's own time in ms (`event.timeStamp`), `picture` the number of the one shown. Events that the browser put together (`getCoalescedEvents()`, only on https and localhost) go out one by one. |
| `{"t": "cancel"}` | The browser took the pointer away, or the page was hidden: the button is released where it was last. |
| `{"t": "ping"}` | Once a second. After 4 seconds without any message from the server the page says that the connection broke off. |
| `{"t": "reload"}`, `{"t": "done"}` | Load the Qwen page again; close. |

There is no message for keys, the wheel, the right button, an address or the clipboard. The person's positions and the pictures are in no log and no file.

### Ports and firewall

For the [manager](GUIDE.md#ports-and-firewall-manager) (`server/firewall_api.py`, `ports/`). Direct loopback dashboard only: a WireGuard peer, a proxy or a paired device gets 403 `not_here`. While the switch is off, every route but the first is a 403 `port_manager_off` and reads nothing. Writes need the [dashboard write checks](#tokens-and-origins). Nothing is read unless the page asks. In `GET /ui/api/settings` another device gets `value`, `source` and `pending` of `QWEN_PROXY_PORT_MANAGER` as null.

| Route | What |
|---|---|
| `GET /ui/api/ports/switch` | `{"here", "on", "app", "message"}`. For another device all false and `message` null. `message` says where to switch it on. |
| `GET /ui/api/ports` | `{"platform", "checked_at", "firewall", "notes", "ports", "changes", "rules", "can_open_settings"}`. `ports`: Neura's own, each with `state` (`local`, `ok`, `partial`, `open`, `missing`, `blocked`, `taken`, `waiting`, `closed`, `unknown`, `not_checked`), `level`, `title`, `message`, `holder`, `reach`, `rule`, `next` and `actions`. `changes`: what Neura changed and can undo. `rules`: the other rules with Neura's name. |
| `GET /ui/api/ports/others` | `{"checked_at", "programs", "rules", "notes", "can_open_settings"}`: who else listens for other devices, and inbound rules that allow something. Each entry has `actions`, or `why_not`. |
| `POST /ui/api/ports/offer` | `{"action", "id"}` → what exactly would change: `{"offer", "action", "title", "details", "warning", "strong", "undo", "system", "button"}`. Changes nothing. 409 `not_offered`. |
| `POST /ui/api/ports/apply` | `{"offer", "confirm": true}` → `{"result", "message", "ports"}` after the system's administrator prompt. `result`: `done`, `cancelled`, `changed`, `failed`. 409 `offer_gone` (an offer counts once, for 5 minutes), 409 `busy`. |
| `POST /ui/api/ports/system-settings` | `{}` → `{"opened": true}`; opens the system's own firewall settings on this computer. 409 `not_opened`. |

`action`: `allow`, `remove`, `block`, `unblock`, `turn_off`, `turn_on`, `only_wireguard`, `only_lan`, `undo`. What cannot be read is a 409 `not_readable`. Names, paths and rule texts come from other programs: the page puts them in as text.

### Freebuff API

For the [Freebuff card](#providers) (`server/freebuff_api.py`). Only for this computer itself and trusted WireGuard peers, else 403 `forbidden`. Writes need the [dashboard write checks](#tokens-and-origins). Every route answers with the body of the GET.

| Route | From | Body, and what it does |
|---|---|---|
| `GET /ui/api/freebuff` | this computer, WireGuard | Looks at the window if it is open. Starts no Chrome and sends no message. When somebody is signed in, no request runs and the connected services were not read since the window opened or somebody signed in, it also starts reading them, in a covered or minimized window too, once, for which Freebuff's page is loaded anew. When that fails it does not try again by itself; a request with tools does. The answer does not wait for that. |
| `PUT /ui/api/freebuff` | this computer only | `{"on": bool}`. Saved and used at once. `false` closes the window, and an answer that runs there ends with an error. 409 `overridden` when a flag, environment or `.env` value is in force. |
| `POST /ui/api/freebuff/open` | this computer only | `{}`. Starts the Chrome or brings its window to the front. When no request runs, it goes back from another view to the message box, but not away from a dialog or a text that somebody writes. When somebody is signed in, it then reads the connected services and goes to a new chat. |
| `POST /ui/api/freebuff/confirm` | this computer only | `{"connected": [name, ...]\|null}`, exactly the value that was shown. 409 `stale` when it is another one now. `null` confirms "cannot be read". That holds until a list can be read that is not empty; a list holds until it changes. |
| `PUT /ui/api/freebuff/project` | this computer, WireGuard | `{"name", "instructions"}`. Instructions have at most 20,000 characters; empty ones remove them. Makes no project at Freebuff. 400 with `error.fields` (`name`, `instructions`). |

"This computer only" is a 403 `not_here` for a WireGuard peer. `/open` and `/confirm` are a 409 `freebuff_off` while Freebuff is off.

The GET returns `{"on", "can_change", "here", "state", "message", "until", "model", "waiting", "visible", "connected", "confirmed", "projects", "last_error"}`:

- `state`: `off`, `closed`, `starting`, `ready`, `signed_out`, `busy`, `queued`, `limit`, `verification`, `banned` or `unknown`. `starting` also while the services are read and nothing is known of them yet. `message`: a sentence on it, or null. `until`: epoch seconds, only for `queued` and `limit` and only when Freebuff shows a time.
- `here`: asked at the computer itself. `can_change`: `here`, and no flag, environment or `.env` value overrides the switch.
- `model`: what answered last, as Freebuff names it. `waiting`: requests in the queue. `visible`: whether the page was visible at the last look, false in a covered or minimized window; null while the window is closed. Requests work in both.
- `connected`: the names of the connected apps and custom MCP servers, `an app` or `a custom MCP server` for one without a name. Empty only when Freebuff gave complete, empty lists. Null: not read yet, cannot be read, the last reading failed, signed out since, or Neura closed the window. When the person closed it, the last list is shown until the window opens again; no request uses it. `confirmed`: whether exactly that was confirmed.
- `projects`: `[{"name", "instructions", "files"}]`. `files` is always null for now.
- `last_error`: `{"message", "at"}` or null, since Neura started.

Messages are Neura's own words. No cookie, token, name or email of the account is in an answer.

### MCP server copies

Direct loopback dashboard only on each [paired computer](LOCAL.md#copy-an-mcp-server). POSTs require the [dashboard write checks](#tokens-and-origins), JSON and `confirm: true`. No tool discovery or execution. Each device pair can have up to four pending offers in memory. Offers expire after 15 minutes; saved copies are independent of the pairing.

| Route | What it does |
|---|---|
| `POST /ui/api/mcp-transfer/preview` | Send `device` and `server`. Review the returned `entry` before sending. |
| `POST /ui/api/mcp-transfer/send` | Repeat both fields with the preview `stamp`. Returns `ok` and `id`, not proof of import. |
| `GET /ui/api/mcp-transfer` | Lists `pending` offers with sender `device` and `name`, `id`, `entry` and a review `stamp`. The optional `unavailable` list names device IDs whose pending reviews Neura couldn't revalidate because of a temporary connection issue. Keep those reviews disabled while polling until revalidated. |
| `POST /ui/api/mcp-transfer/accept` | Send the offer's `device`, `id`, `stamp` and reviewed local `config`. Adds a new server, never overwrites. Returns `ok` and `name`. |
| `POST /ui/api/mcp-transfer/dismiss` | Send `device`, `id` and review `stamp` to discard the offer. |

`entry` (up to 32 KiB) contains `name` (1–64 ASCII letters, digits, dots, dashes or underscores), `transport`, `timeout` (positive, up to 86,400 seconds), `command`, `args`, `cwd`, `url`, `env_keys` and `header_keys`. Use simple stdio arguments or an HTTP(S) URL without user info, query or fragment. Key names must be unique ignoring case within each list: `[A-Za-z_][A-Za-z0-9_]*` for environment variables, `[A-Za-z0-9][A-Za-z0-9_-]*` for headers. Private-looking values and recursive targets can block the copy.

For `config`, replace the two key lists with local `env` and `headers` objects and add `disabled` (boolean). Use `null` for unused command, working directory or URL and `[]` for unused arguments. You can copy a disabled server. Neither its `disabled` setting nor its permissions are copied. On an uncertain result, check pending offers and [local servers](#mcp-servers) before retrying.

### Paired MCP API

Direct loopback dashboard only. Use the [app pairing](LOCAL.md#pair-in-the-app), not a manually provisioned peer. POSTs require the [dashboard write checks](#tokens-and-origins), JSON and `confirm: true`.

| Route | What it does |
|---|---|
| `GET /ui/api/paired-mcp` | Lists grants from this computer (`peers`), tools shared with it (`sources`), recent `activity` and the eligible local `model` or `null`. |
| `POST /ui/api/paired-mcp/preview` | Starts one [downstream server](#mcp-servers) (`server`) to list eligible tools with descriptions and stamps. Doesn't grant access. |
| `POST /ui/api/paired-mcp/share` | Send `device` (recipient ID), `expected` (its `peers` revision, initially `null`) and **all** `tools` to keep for that device, including other servers (up to 256). Each row needs `server` and `tool`; new or changed rows also need the preview `stamp`. `[]` revokes all tool access for that device. |
| `POST /ui/api/paired-mcp/run` | Send one online source's `device` ID, `revision`, selected `servers` (names), exact `model` and `task` (up to 16 KiB UTF-8). Returns `answer` and `calls`. |

`peers[].tools[].inactive: true` marks a saved tool that no longer qualifies under the local server configuration or permissions. It isn't offered to the recipient. Review the server and approvals locally, preview again and send a fresh `stamp` to reapprove it. Keeping just `server` and `tool` retains the old approval; don't send `inactive` in a write.

A preview can include `skipped`, the number of otherwise approved tools excluded for incompatible or private content. Review the returned tools before sharing. A `409` can distinguish a connection failure (`mcp_preview_connect`), missing approvals (`mcp_preview_empty`), unsafe tools (`mcp_preview_unsafe`), an oversized list (`mcp_preview_limit`) or unverifiable configuration or definitions (`mcp_preview_invalid`). See [preview troubleshooting](LOCAL.md#share-mcp-tools).

**Tool activity** shows up to 100 recent calls in memory on this computer: time, device ID and name, server, tool, direction, status and duration, not arguments or results. Restarting Neura clears this list.

### Linking computers API

For [linking](ACCOUNTS.md#link-a-mac-and-a-flow-z13) (`server/link_api.py`). Direct loopback dashboard only, else 403 `forbidden`. Writes need the [dashboard write checks](#tokens-and-origins), JSON of at most 64 KiB and exactly the fields below. `{l}` is the id of a link that waits (`l-…`), `{r}` of a request (`r-…`), `{x}` of a blocked computer (`x-…`).

| Route | Body | Answers |
|---|---|---|
| `GET /ui/api/link` | none | the state, below |
| `POST /ui/api/link/search` | `{}` | `{"devices": [{"key","name","address","status","note"}], "problem"}`. `status`: `new`, `paired`, `allowed`, `linked` or `old`. 409 `link_no_network` |
| `POST /ui/api/link` | one of `key`, `address`, `code`, and `share_back` | the accounts, with `added` |
| `POST /ui/api/link/{l}/confirm` | `{"same": true\|false}` | the accounts. Nothing is sent to the other computer before `true` |
| `POST /ui/api/link/{l}/again` | `{}` | the accounts. Takes a `node-…` id too |
| `DELETE /ui/api/link/{l}` | none | the accounts |
| `POST /ui/api/link/accounts` | `{}` | `{"accounts","blocked_reason"}`: what this computer could allow. Asks Qwen whose the default logins are |
| `POST /ui/api/link/requests/{r}/open` | `{}` | the request, after Qwen was asked the same. 404 `link_gone` |
| `POST /ui/api/link/requests/{r}` | `{"answer": "allow"\|"deny"\|"block", "accounts": [{"kind","id","stamp"}], "manage","back","confirm": true}` | the state. `accounts` is empty unless it is `allow` |
| `POST /ui/api/link/allow` | `{"device","accounts","manage","confirm": true}` | the state. For a computer that is paired already |
| `POST /ui/api/link/code` | `{"accounts","manage","confirm": true}` | `{"code","expires_at"}` |
| `PUT /ui/api/link/settings` | `{"discoverable": true\|false}` or `{"network"}` | the state |
| `DELETE /ui/api/link/blocked/{x}` | none | the state |

The state is `{"name","listening","discoverable","network","network_choices","problem","incoming","confirm","computers","blocked"}`. `incoming`: requests the person here has to answer, each with its `number` (null for a paired computer) and the accounts with a `reason` when they cannot be ticked. `confirm`: links whose number this computer has to compare. `computers`: who uses accounts here.

`/health` has `link_requests` and `link_confirms`, the number of each, for this computer and trusted peers and only while there is one. No token, certificate, login or email is in an answer. Errors: 502 `link_unreachable` (nothing answered; the message also says when the firewall here keeps its own port closed), 400 `link_address`, 404 `link_gone`, 409 `link_busy`, `link_old` and `local_stale`, 429 `link_rate`.

### Accounts of other devices API

For the [permissions of other computers](ACCOUNTS.md#the-three-permissions) and the backup model. The page reads `inbound`, `local`, `servers`, `damaged`, `notice` and `fallback`; `main`, `members` and `outbound` are for older pages: linking writes them. Direct loopback dashboard only: a WireGuard peer, a proxy or a paired device gets 403 `forbidden`. Writes need the [dashboard write checks](#tokens-and-origins), JSON of at most 64 KiB and exactly the fields below. **Every write answers with the body of the GET.**

| Route | Body |
|---|---|
| `GET /ui/api/nodes` | none |
| `PUT /ui/api/nodes/main` | `{"main": "self"\|"d-…"\|null}` |
| `PUT /ui/api/nodes/members` | `{"members": [{"device","kind","account","group","position"}]}`, the whole list. `group` null: requests in no group. `position` null: after the accounts of this computer |
| `PUT /ui/api/nodes/grant` | `{"device", "use": [{"kind","id"}], "manage": [{"kind","id"}], "tools": ["git"], "expected": {"use","manage","tools"}, "logins": [{"kind","id","stamp"}], "confirm": true}`. What is left out is taken away |
| `POST /ui/api/nodes/confirm` | `{"device"}`, one of `inbound`. For when its permissions are opened: asks Qwen whose the default Qwen Code login is, for at most 20 s. Changes no permission. When Qwen does not say, the answer is still a 200, with the `reason` in `local` |
| `POST /ui/api/nodes/manage` | `{"device","kind","account","action": "enable"\|"disable"\|"signin"\|"cancel_signin"}`. `cancel_signin` ends only a sign-in that this computer asked for, else 403 `not_granted` |
| `PUT /ui/api/nodes/fallback` | Exactly one of two. `{"on": true\|false}` adds or removes the rule `qwen4-max=qwen3.8-max` in `QWEN_PROXY_FALLBACK_MODELS` and keeps the others. `{"devices": true\|false}` sets `QWEN_PROXY_ROTATE_BACKUP_DEVICES` |

The GET returns `{"name","main","damaged","notice","members","local","servers","inbound","outbound","fallback"}`:

- `notice`: null or `{"code","message"}` with `damaged`, `roster`, `wrong_way`, `unpaired` or `no_device`. `members[].problem`: null or why the row is not used.
- `local` and `servers`: what this computer could allow. `reason`: null or why a new tick is refused. `stamp` stands for the login that the person sees; send it back in `logins`. `local[].manageable` is false for the default Qwen Code login (`code`, `default`): it can be in `use`, not in `manage` (409 `node_grant`).
- `inbound`: the computers that can ask this one. `use`, `manage` and `tools` each have a revision `rev` (for `expected`), what is allowed (`accounts` or `servers`) and `void`: what was, until its login or target changed or it was removed. `reverse`: null or why this computer cannot use that one.
- `outbound`: the devices this computer can ask. `state`: `online`, `not_granted`, `offline`, `unsupported`, `unpaired`, `error`, or `not_asked` while no account of another computer is used here. `status` has the allowed accounts with their state, limits, models, estimate and sign-in state. `seen`: when the device last answered, in epoch seconds. While it is offline, `status` is the last one known. `unpaired`: the device refuses this computer, because the pairing was removed there or its dashboard is switched off (`QWEN_PROXY_UI=0`); the page says both.
- `fallback`: `{"on","can_change","rule","message","models","devices","devices_can_change"}`. `models`: the backup models that stand in for `qwen4-max` at a limit now, in their order, whatever rule gives them. Empty when there is none, when the rules cannot be read or when `QWEN_PROXY_FALLBACK_ON` has no `rate_limit`. `can_change` is false when a rule of your own, the command line, the environment or a `.env` file decides `on`. `devices`: whether the backup model is [tried on the other accounts too](ACCOUNTS.md#which-account-and-model-answers). `devices_can_change` is false when that comes from the command line, the environment or a `.env` file.

No email, login fingerprint, address, token, path, sign-in link or code is in any answer. Errors: 409 `local_stale` (the pairing, login or revision changed: read again), `node_grant` (that cannot be allowed), `not_main`, `node` (the device refused it) or `fallback`; 403 `not_granted`; 503 `offline`, `nodes` or `nodes_store`; 504 `unknown` (the connection was lost, so nobody knows whether it was done: look before you repeat it).

### Paired Qwen API

For the [text chat through another computer](ACCOUNTS.md#text-chat-through-another-computer), not for linked accounts. Direct loopback dashboard only, on each computer. Only devices [paired in the app](LOCAL.md#pair-in-the-app) qualify, not manually provisioned peers. POSTs require the [dashboard write checks](#tokens-and-origins), JSON and `confirm: true`.

| Route | What it does |
|---|---|
| `GET /ui/api/paired-qwen` | Lists eligible accounts here (`accounts`), paired hubs (`inbound`) and paired hosts (`outbound`). Checks hosts for availability, current grant and model, not their account lists. |
| `POST /ui/api/paired-qwen/share` | On the host, send the inbound `device` ID, selected `account` ID and its `stamp`, and `expected` (the inbound row's `revision`). Set both `account` and `stamp` to `null` to revoke. |
| `POST /ui/api/paired-qwen/chat` | On the hub, send the outbound `device` ID, `binding`, `grant`, `model` and `messages`. Returns `{"text":"…"}` without streaming. |

Each `inbound` row has a `revision`: the current `grant` while sharing, a fresh random string of 32 lowercase hex digits after revocation, or `null` if never shared. For every `/share` action (share, switch or revoke), send that value unchanged as `expected`, even when it's `null`.

If Neura can't list outbound hosts, the response has `"roster_error": true`. This doesn't mean access was revoked. Refresh before relying on the list. A shared account is available only while its browser is running on the host.

Each message has only `role` and nonempty `content`. Alternate `user` and `assistant`, starting and ending with `user`. Send at most 64 KiB of UTF-8 text including earlier turns. URLs are plain text only: no URL attachments, lookup or link fetching. The dialog stops at 32 messages counting replies. If the pairing or grant changes, close the dialog and check **Accounts**. A lost reply doesn't prove non-delivery; check before sending again.

### Local inference API

All `/ui/api/local` routes require a local caller or trusted WireGuard peer. POSTs also require the [dashboard write checks](#tokens-and-origins) and JSON. These controls can install and run programs on the proxy computer. Successful calls return a status snapshot except for plan and removal previews, benchmark drafts, pairing, the device list and relayed responses. Don't put credentials in settings, URLs, model IDs or diagnostic reports.

| Method and path | Body and effect |
|---|---|
| `GET /ui/api/local` | Read `settings`, `config_stamp`, `presets`, `hardware`, `plan`, `state`, `engine`, `accelerator`, `verified`, `model_id`, `version`, `message`, `error_code`, `failures`, `fallback`, `active`, `queued`, `samples`, `models`, `telemetry`, `inventory`, `assistant`, `can_remove`, `profiles`, `can_restore`, `requested`, `effective`, `revision` and `benchmark`. Direct host snapshots also provide `model_configs`, a list of saved managed settings. No model server contact. |
| `POST /ui/api/local/plan` | `{"settings":{"mode":"managed","context":4096}}` previews a merge with saved settings. Returns `hardware` and `plan` (`candidates`, `breakdown`, `suggested`, `warnings`, `profile`, `context`, `tuning_schema`). No save, install, download or launch. |
| `POST /ui/api/local/check` | `{"url":"http://127.0.0.1:1234/v1"}` lists server IDs in `models` without saving. `{}` checks the current target. |
| `POST /ui/api/local` | `{"settings":{"mode":"external","preset":"custom","alias":"desk","url":"http://127.0.0.1:1234/v1","model":"example-id"}}` merges settings. Substitute the discovered ID. Changes stop the managed worker; saving alone does not launch one. Add top-level `"confirm":true` after consent for managed settings, enabling automation or enabling `memory_override`. |
| `POST /ui/api/local/start` | `{"confirm":true}` starts the saved managed model, installing and downloading as necessary. |
| `POST /ui/api/local/update` | `{"confirm":true}` replaces the running worker with a runtime update attempt and start. |
| `POST /ui/api/local/fallback` | After explicit approval, echo `engine`, `accelerator`, `repo` and the opaque `offer` unchanged from `snapshot.fallback` as top-level fields alongside `"confirm":true`. Don't construct an offer from a plan. On 409 `local_stale`, refresh and ask again. |
| `POST /ui/api/local/stop` | `{}` cancels startup or stops the managed worker. Doesn't delete cached downloads. |
| `POST /ui/api/local/detect` | `{}` refreshes hardware, runtime and model inventory scans. Ordinary reads can reuse hardware results for 60 seconds and inventory for 20 seconds. |
| `POST /ui/api/local/remove/preview` | `{"id":"<inventory id>"}` returns `id`, `source`, `repo`, `revision`, `files` (count), `bytes`, `scope` and a single-use `offer`. Does not move files. |
| `POST /ui/api/local/remove` | `{"id":"<same id>","offer":"<preview offer>","confirm":true}` rechecks the selection and moves files to recovery. See restrictions below. |
| `POST /ui/api/local/download` | `{"confirm":true}` stops the worker, downloads and checks weights, leaves it stopped. |
| `POST /ui/api/local/restart` | `{"confirm":true}` stops and starts the saved managed setup. |
| `POST /ui/api/local/restore` | `{"confirm":true}` replaces settings and starts the last verified setup with automation and memory override off. |
| `POST /ui/api/local/benchmark` | `{"confirm":true,"objective":"generation","extended":false}` schedules trials. Objectives: `generation`, `prompt`, `throughput`, `quality`, `model`, `context`, `sustained`, `power`, `mcp`, `optimize`. `sustained` and `optimize` require `extended:true`. `mcp` requires `extended:false`. Both `mcp` and `optimize` require `config_stamp`. |
| `POST /ui/api/local/benchmark/cancel` | `{}` requests cancellation. Check `benchmark.busy` and worker state after cleanup. |
| `POST /ui/api/local/benchmark/draft` | Direct loopback only. Send `{"id":"<result id>","config_stamp":"<current host stamp>"}`. Returns `id`, `config_stamp` and `settings` for review, not a status snapshot. No save or launch. |
| `POST /ui/api/local/benchmark/apply` | `{"confirm":true,"id":"<best_id>"}` with the reviewed `benchmark.best_id`. For optimization also include `config_stamp`. Poll for startup and check saved settings; a failed apply can restore the previous worker. |
| `GET /ui/api/local/pairing` | Direct loopback only. Sharing status, private addresses, invitation expiry and inbound/outbound lists. No code or credentials. Outbound flags are ceilings, not actual access. Use `GET /ui/api/local/devices` to check live grants. |
| `POST /ui/api/local/pairing/{action}` | Direct loopback only. `invite` (name, address, grants) returns the one-time code and expiry. `cancel` takes `{}`. `join` (code, name), `permissions` (id, grants, expected), `revoke` (inbound id) and `forget` (outbound id) update the link. Use all three boolean fields in `grants`: `allow_inference`, `allow_management`, `allow_automatic`. For `permissions`, send the exact prior values of all three grants reviewed on the host for this hub in `expected`. If they are stale (409), refresh and review the grants again before retrying. |
| `GET /ui/api/local/devices` | Poll configured private peers for `devices` (identity, address, grants, availability, latency and filtered snapshot). |
| `POST /ui/api/local/device` | `{"device":"studio","method":"GET","path":"/local","body":{}}` reads the selected management target. Include its `binding` alongside `device` to reject a changed destination. For a permitted POST use the corresponding `/local…` path and body above. No `/local/check`, removal, nonempty `runtime_id` or `weights_id`, external URLs or nested device actions. For settings or preview specify `mode` as `managed` or `off`. |

**Drafts.** Neither `model_configs` nor `/benchmark/draft` is available over WireGuard or the device relay. Both load managed settings with automation and memory override off. A [trial draft](LOCAL.md#load-settings-from-a-trial) uses the result ID, not necessarily `best_id`. Neura rechecks the full validated measurement and model selection, pins the measured revision and returns requested tuning, not observed KV values. A stale measurement may qualify; a stale `config_stamp` does not. Refresh and review again on 409.

**[MCP readiness](LOCAL.md#check-mcp-readiness).** Send `{"confirm":true,"objective":"mcp","extended":false,"config_stamp":"<reviewed host stamp>"}` to `POST /ui/api/local/benchmark`. Use an idle, verified managed worker with `settings.tools:true`. Don't send optimizer options. This standalone model check never executes tools and offers no recommendation (`best_id:null`). A completed row's `metrics` include `mcp_checks` (pass/fail by name), `mcp_passed`, `mcp_total` and `mcp_version`. An interrupted check has no partial score.

**Optimize for context.** Read the target host's snapshot first. Require an idle, verified managed worker with memory override off. Show the host, active model, [trial limits and interruption](LOCAL.md#optimize-for-context) before consent. Example `POST /ui/api/local/benchmark` body (replace placeholders):

```json
{
  "confirm": true,
  "objective": "optimize",
  "extended": true,
  "config_stamp": "<config_stamp from the reviewed host snapshot>",
  "target_context": 800000,
  "find_fit": true,
  "quick_context": 32768,
  "tune_kv": false,
  "resume": true,
  "model_ids": ["<additional inventory id>"]
}
```

Only `optimize` accepts these fields:

- `target_context` (required): integer 512–1,048,576 per slot, at least `settings.max_tokens`.
- `find_fit` (boolean, default false): permit smaller measured windows instead of requiring the exact target.
- `quick_context` (omit for full trials): integer `32768` or `65536`, at least `settings.max_tokens` and strictly below `target_context`. Screen up to six settings per model, then validate the baseline and at most one challenger at the target or measured fit. A fit no larger than the screen gets up to six regular trials instead.
- `tune_kv` (boolean, default false): allow llama.cpp to override `kv_k` and `kv_v` for [cache comparisons](LOCAL.md#optimize-for-context) within the six settings. Requires flash attention on Auto or On.
- `resume` (boolean, default false): allow reuse of compatible saved measurements. Repeat the reviewed target, options and ordered queue. This starts a [new run](LOCAL.md#cancel-and-recover) using exact matches from the newest compatible run only. `benchmark.reused` counts reused trials.
- `model_ids` (default `[]`): up to three distinct `inventory[].id` strings (32 lowercase hex digits each), in order, **excluding** the active model. Use complete, usable, distinct weights for the active engine. Outside direct loopback, use only Neura-managed installations and `managed` inventory rows. Device relay POSTs need management permission; use the peer's stamp and inventory in the inner `body`, not the hub's. The outer `binding` identifies the destination, not its settings.

Poll `benchmark.busy`, `benchmark.state` and `benchmark.progress` on the same host. When `busy` clears, check the top-level worker `state` too. If resources remain critical, the worker stays stopped with saved settings unchanged. Restart it manually when safe.

**Live `benchmark.progress` fields** (optional on older proxies):

| Fields | Scope |
|---|---|
| `execution_id`, `elapsed_ms` | Identify and time the whole execution, including worker restoration. |
| `stage`, `stage_elapsed_ms`, `stage_index`, `stage_total` | Current step and its elapsed time. Optional one-based position within answer checks or generation repetitions, not a token count. |
| `index`, `completed`, `total`, `total_is_limit`, `percent` | Current unit (1-based, 0 while planning) and finished count for this model and phase. Reused or skipped trials can count as finished. `total` can change; `total_is_limit` marks an upper bound. `percent` is `100 × completed / total` when known, otherwise null. |
| `eta_ms`, `eta_scope`, `eta_basis`, `eta_samples` | Estimated milliseconds left in this phase (`phase`). `eta_samples` counts newly measured, validated trials in this phase of this run (`current`). Multiply their mean duration by the number of unfinished trials and subtract time spent on the active trial. Excludes later phases, queued models and restoration. |

Treat a missing or null ETA as unknown, not zero. Neura omits the estimate during adaptive searches, without comparable timings, when the current trial reaches the mean duration and during cancellation or restoration. Older proxies can still show the current trial without a stage, percentage or clock.

During optimization, `progress.model_index` starts at 1 for the active model and `progress.model_total` includes the queue; `progress.phase` is `search`, `screen` or `optimize`. `models[]` reports each attempted model's `estimated_safe`, `fit_context` and `reason`. A fitted window is not the retained prompt length. `run_id` identifies the batch; `run_ids` lists trial IDs in run order. Match them to `results[].id` for `settings`, `validated`, `reason` and `metrics` including `verified_context`, `quality_checks`, `quality_passed`, `quality_total` and `generation_tps` where measured. Fit probes aren't separate history rows. `baseline_id` refers to the active model's baseline at the final window, not the screen. Compare only final rows when ranking settings.

**Long prompts.** For managed llama.cpp with Vulkan, `plan.tuning_target` is `"strix_halo_395"` on Windows x64 when Neura detects a Ryzen AI Max+ 395 and a shared-memory Radeon 8060S as the only Vulkan device. Specialized trials require a verified, running llama.cpp Vulkan worker; a CPU fallback does not qualify. `hardware.memory_speed_mts` is the reported memory speed when known, not measured bandwidth. The optimizer keeps weight quantization fixed, even when testing cache precision. With automatic placement and enough memory, full-offload trials use the layer total reported by llama.cpp (`effective.gpu_layers_total` when available). Neura does not infer it from the static model layout.

| Optimizer `results[].metrics` field | Meaning when available |
|---|---|
| `context_ttft_ms` | Time to first token for the retrieval request, in milliseconds. |
| `context_input_tps` | Verified prompt tokens divided by that wait in seconds. |
| `context_prompt_tps` | Prompt processing rate in tokens/s from engine telemetry only. |
| `context_cpu_avg_percent`, `context_gpu_avg_percent` | Mean host CPU and GPU utilization during the long retrieval request. |
| `context_cpu_samples`, `context_gpu_samples` | Number of valid readings for each average, counted separately. |
| `observed_gpu_layers` | Reported offloaded layers, not the requested setting. |
| `observed_kv_k`, `observed_kv_v`, `observed_flash_attention` | Reported key and value cache precision and flash attention setting. |
| `screening` | `true` marks a preliminary trial. Never apply it. |
| `reused_at` | Original measurement time (epoch seconds) when reused. |

When measured, the four utilization fields appear in `benchmark.progress` during long-context inference and in saved `results[].metrics`. They exclude model loading, tokenizer calibration and unloading. A short request can finish between samples. Missing readings mean unknown, not 0%. On the [Windows Flow Z13](LOCAL.md#optimize-for-context), GPU readings cover the busiest engine across all processes, not just compute or the model worker.

For `strix_halo_395` at a tested `context` ≥ 32,768, validated settings for each model at that window rank by `quality_passed`, then `context_input_tps` if all have valid rates (`metrics.context_priority: true` on every validated row), then median short-prompt `generation_tps`. Other setups skip the input-rate comparison.

For optimization, only a completed run's changed, validated active-model winner can supply `best_id`. After separate approval send `{"confirm":true,"id":"<best_id>","config_stamp":"<reviewed config_stamp>"}` to `/ui/api/local/benchmark/apply`. The stamp is the top-level snapshot value (64 lowercase hex digits). Echo it unchanged on both optimization requests and for `mcp`. It's optional for other objectives and checked whenever sent. On a stale selection refresh and review again; don't substitute a new stamp automatically. History survives a Neura restart, but optimization approval requires a new run.

**Host memory.** `telemetry.neura_rss_mb` is nullable current server RSS (Windows working set) in MiB, not worker memory. On Windows x64, `telemetry.gpu_shared_used_gb` can report the adapter's system-wide shared usage in GiB. Ambiguous or unavailable readings are not zero. On a unified GPU, show shared memory instead of dedicated VRAM; don't add it or `metrics.peak_gpu_shared_gb` to RAM.

**Discovery and reuse.** `hardware.runtimes[]` reports `id`, `engine`, `name`, `source` (`managed`, `assistant`, `current`, `venv` or `system`), `version`, `usable` and `reason`. `assistant` reports `state`, `version` and `model` separately.

`inventory[]` includes `id`, `source` (`managed`, `huggingface` or `folder`), `engine`, `repo`, `revision`, `quant`, `projector`, `files`, `bytes`, `complete`, `usable`, `reason`, `removable` and suggested `settings`. `bytes` is per selection, not unique disk usage: [managed GGUF entries can share files](LOCAL.md#reuse-an-installed-model) with and without a projector. A folder revision is a local fingerprint, not a Hub commit. For a complete, usable row, merge its `settings` into a draft, choose the runtime separately and preview before saving. Use returned IDs, never host paths. A managed cache row uses an empty `weights_id`; don't substitute its inventory ID.

Either nonempty ID pins the engine. No fallback to a different selection; applying a recommendation or restoring requires matching IDs. `/update` is unavailable with `runtime_id`; `/download` is unavailable with `weights_id`. Only the host dashboard can save nonempty IDs or change a saved pinned setup, except that remote stop and benchmark cancellation remain possible. Switching from Managed to Off or Connect clears both IDs by default.

**Removal.** `can_remove` indicates a direct host request, not permission to remove every row. Both steps require loopback client, listener and Host on the configured port, no forwarding or peer headers and no query string. WireGuard and device management cannot remove files. Use the same Host for both requests. IDs and offers are 32 lowercase hex characters. Only the latest preview is valid, for up to 90 seconds; another control action can invalidate it. Show the full `scope`, count and bytes before consent: a Hub removal includes **all revisions** and counts regular files, not snapshot links. After `local_busy`, `local_stale` or `local_removal`, check [idle state, cache and recovery](LOCAL.md#remove-and-recover-weights) and obtain a new preview. Don't replay a lost confirmation.

The [loopback peer endpoint](LOCAL.md#provision-a-peer) is separate from `/ui/api`: it requires its own peer token, not the page's write token.

On `local_stop`, read `state` and `message` on the host. Wait through `stopping`, then [retry Stop](LOCAL.md#cancel-and-recover) if cleanup failed. A client timeout doesn't confirm worker exit.

Read status again after starting: `starting` is not `ready`. Other states are `off`, `external` (configured, not probed), `stopping`, `stopped` and `error`. Changes during local requests return 409 `local_busy`; missing consent returns 409 `needs_confirmation`. A sample is `{at, model, duration_ms, first_ms, prompt, completion, ok}` with epoch seconds, nullable first-token time and nullable token counts.

**Model progress.** During a managed download or start, `GET /ui/api/local` snapshots can include `model_progress`. Paired devices can report the same sanitized fields: `stage` (`checking`, `downloading`, `verifying`, `loading` or `testing`) and, where applicable, `done_bytes` and `total_bytes`. **Current server** uses byte counts for the download bar. Progress clears on success or error. Check `state` and `verified`, not `inventory[].complete`, for readiness. `error_code: local_accelerator_unverified` means the prompt passed but llama.cpp reported too little hardware detail to verify CPU or GPU use. A mismatch means the reported use conflicts with the selection. See [download and startup guidance](LOCAL.md#large-downloads-and-long-requests).

| Settings | Defaults and bounds |
|---|---|
| `mode`, `engine` | `off` / `external` / `managed`; `auto` / `mlx` / `llama` / `vllm` |
| `runtime_id`, `weights_id` | Both blank by default. In Managed with an explicit engine, choose a usable non-managed runtime ID (`auto_update:false`) and/or matching Hub or folder weights ID. Only selected existing weights are strictly offline; a private runtime may still need installation. |
| `preset`, `alias`, `model`, `url` | `muse-glimmer-1.5-30b`; `custom` alias for the Custom preset; empty model (preset repository) or [exact ID or repository](PROVIDERS.md#local-inference); `http://127.0.0.1:1234/v1` |
| `accelerator`, `memory_override` | `auto` / `cuda` / `vulkan` / `rocm` / `metal` / `cpu`; false (overriding risks exhausting memory) |
| `quant`, `gpu_layers` | Blank for preset GGUF quant; −1 automatic, 0 CPU, 1–999 requested offload layers for llama.cpp |
| `context`, `max_tokens` | 8192 (512–16777216); 1024 (1–1048576, at most context). [Native and runtime limits](LOCAL.md#choose-a-context) still apply. |
| `temperature`, `top_p` | 0.7 (0–2); 0.95 (greater than 0, at most 1) |
| `timeout`, `concurrency` | 14400 seconds (1–604800); 1 request (1–16) |
| `queue_timeout` | 0 seconds (0–3600; 0 disables waiting) |
| `prompt_timeout`, `first_token_timeout`, `idle_timeout` | 3600, 3600 and 300 seconds respectively (each 1–604800); [streaming deadlines](LOCAL.md#large-downloads-and-long-requests) |
| `profile`, `tuning` | `auto` / `balanced` / `speed` / `quality` / `context` / `throughput` / `power` / `custom`; `{}` or [engine-specific options](LOCAL.md#profiles-and-runtime-options) |
| `revision`, `model_file`, `projector` | Empty or full lowercase commit ID; empty or relative GGUF path; `auto` / `bf16` / `f16` / `f32` / `q8_0` / `q5_k_m` / `q4_k_m` (explicit choice requires vision and llama.cpp) |
| `download_timeout`, `install_timeout` | 21600 seconds (6 hours; 60–86400) for downloads; 1800 seconds (60–14400) for runtime installation |
| `startup_timeout`, `load_timeout` | 120 seconds (5–1800) for startup; 900 seconds (30–21600) for loading |
| `upgrade_timeout` | 1800 seconds (30–21600) for trying the replacement worker when a previous runtime is available |
| `tools`, `structured` | true for native function tools; false for [structured JSON](SPEC.md#local-inference) |
| `vision`, `autostart`, `auto_update` | All false. Allow inline pictures; start managed server at proxy startup; check for runtime updates at managed launch at most weekly. |

## Read routes

`GET /ui/api/providers` (local or trusted WireGuard peer) → `{settings, providers}` without starting a browser. `settings` contains only `qwen_concurrency`. The single Qwen row reports `id`, `name`, `enabled`, `auth` (`signed_out`, `unknown`, `ready`), `message`, nullable `plan`, `models`, `capabilities`, `concurrency: {active, limit}`, `usage: {kind, tokens}`, `timing: {requests, failed, avg_ms, last_ms}` and recent `errors: [{at, status, code}]` (epoch seconds). While Freebuff is on there is a second row, `freebuff`, with the same fields: `auth` is always `unknown`, `limit` is 1, and `active` also counts the requests that wait. Its state is in [`GET /ui/api/freebuff`](#freebuff-api).

- `GET /ui/api/session` → `{"token", "version"}`
- `GET /ui/api/status` → `{"health": <the /health object>, "doctor": [{"id","label","state","detail","fix"}], "server": {"version","base_url","started_at","uptime_s","transport","wireguard"}}`.
  `doctor` rows: `config`, `transport`, `login`, `memory`, `custom_instruction`, `tools`, `update`, from what the server
  last read (nothing is sent to Qwen by this GET). `login` is `unknown` until the server or a recheck has looked.
  On the primary listener, `health.mcp_url` gives the local Streamable HTTP endpoint when available.
  For trusted WireGuard peers, `server.base_url` uses the tunnel address and port with `/v1`. The response
  replaces `health.mcp_url` with the tunnel's `/mcp` URL and adds `server.mcp_url` with the same value.
  Both MCP fields are `null` if MCP is unavailable.
  `server.wireguard` **(addition)**: null when there is no WireGuard address or for a caller that is not trusted, else `{"address","url","state","message"}`
  (`tunnel.py`). `state`: `listening`; `waiting` (this computer has not had the address since the start), `away` (it had it) or `port` (another
  program has the port there), each with a sentence in `message`. The server looks every 3 seconds and goes on by itself.
  `health.tool_calls` is the number of tool calls returned in completed chat replies across the web and Qwen Code
  routes since server start. It includes calls read by the normal parser and does not count downstream tool executions.
  `health.mlx` reports the local assistant's `mode`, `state`, managed MLX-VLM `version`, `model`, `auto_update` and `error`.
  `health.mlx.attempts`, `repaired` and `rejected` count only local repair attempts and their outcomes.
  Answer review has its own mode (`review`), counts (`reviews`, `flagged`) and `last_verdict`.
  `last_ms` is the duration in milliseconds of the most recent repair attempt or review.
- `GET /ui/api/logs?after=&limit=(1-500)&level=` → `{"lines": [{"seq","t","level","logger","message"}], "next", "dropped"}`.
  An `after` beyond the newest line (the server restarted) starts again from the oldest.
- `GET /ui/api/logs/stream?after=` → SSE, one line object per `data:` event, `: keep-alive` after 15 s of
  silence. It ends when the client leaves and when the server stops (also on Ctrl+C while the page is open).
- `GET /ui/api/requests?limit=(1-200)` (once there are accounts, a caller that `/health` does not tell of them gets no `account`, `account_label`,
  `moves` or `backend_reason`, and of `error` only the code) → `{"requests": [...]}` newest first, fields as in the contract plus
  `"queued_ms"` **(addition)**: time spent waiting for a concurrency slot and for send pacing, summed over every
  send of the request (re-sends and the re-run after a 401 included), and `"timing"` **(addition)**: null for a
  request that sent no chat turn to Qwen, else, in ms on a monotonic clock (`qwen_proxy/timing.py`, measured in
  `QwenClient` where the upstream chunks are decoded, not after the server's holds):

  | field | what |
  |---|---|
  | `total_ms` | the request's whole duration (`duration_ms`) |
  | `queued_ms` | as above |
  | `retry_ms` | attempts that did not answer (429 re-sends, backup models, refusal re-sends, attempts the stall guard ended, the run before a 401 re-run) and the waits between them, pacing excluded |
  | `rollover_ms` | asking the outgrown chat for a handoff summary before the new chat's turn (`QWEN_PROXY_ROLLOVER`); 0 when the conversation did not move or `QWEN_PROXY_ROLLOVER` is `full` (a summary that failed still counts the time it took). That turn's sends are not counted in `attempts`; a captcha in it is in `captcha_ms` |
  | `upload_ms`, `uploads` | uploading the turn's tool results over 30 000 characters and its images, summed over the request (re-uploads for a move to a new chat included), and how many uploads were made. A request that met Qwen's daily upload limit also has, outside `timing`, `upload_limit: {daily, recovers_at, inlined, shortened, left_out_chars, missing, uploads}`: the daily limit or a short one, the reset time, the files that went into the prompt as text, how many of them were shortened to fit and by how many characters, the older files only named in it (the last three only when it happened), and the uploads made; the details show it as *Upload limit*. A turn that [moved](ACCOUNTS.md#moving-at-a-limit) has, also outside `timing`, `moves: [{from, to, event, ms}]` (account ids; `route: "code"` for one between Qwen Code accounts, `backup: true` when a backup model then answered, `project`: what was done about the project there); the details show it as *Moved* |
  | `attempts` | sends of the turn to Qwen |
  | `setup_ms` | the answering attempt: from its start (after pacing) to its completion request: creating the chat when there is none yet (with a captcha on `chats/new`), the prompt and payload; on a follow-up and on the Qwen Code route about 0 |
  | `first_byte_ms` | the answering attempt: from its completion request to Qwen's first SSE data line (in browser mode the tab's login check and readiness gate before the in-page fetch included) |
  | `waiting_ms` | from Qwen's first SSE data line to the first reasoning, answer or tool call (to the end of the stream when none came): the model reading the prompt and thinking in silence. On the web route Qwen shows its thinking only as a later summary, so most of a thinking turn's wait is here |
  | `thinking_ms` | first reasoning event to the first answer event; 0 without reasoning, and 0 when the reasoning came with or after the first answer chunk; the silent time before it is `waiting_ms` |
  | `answer_ms` | first content, tool call (Qwen's own `function_call` included), or image/video generation chunk to the end of the stream; for a video, the task polling too |
  | `captcha_ms` | time spent in `captcha.wait_for_human` during this request; it is inside the phase it interrupted, not added to the others |
  | `reasoning_chars`, `answer_chars` | characters decoded (counts only, never text) |
  | `tool_calls` | tool calls in the answering attempt's reply (Qwen Code: all choices of the assembled answer, or distinct calls per choice in a stream, not argument fragments) |
  | `finish_reason` | the upstream's own `finish_reason` of the answering attempt (`stop`, `tool_calls`, `length`, ...); only the Qwen Code route gives one, else null |
  | `thinking_mode` | the thinking mode sent (`Auto`, `Thinking`, `Fast`, `off`; on the Qwen Code route `code off` or `code budget N`) |
  | `bytes` | bytes Qwen sent on the web route's completion streams, summed over the request's attempts (0 for a turn Qwen Code answered from the start) |
  | `empty_chunks` | of those, SSE chunks of the reply in use that decoded to nothing: no reasoning, answer, tool call or media (Qwen's `response.created`, usage-only and empty deltas, search or memory phases) |
  | `alternative_chunks` | chunks of another response than the reply in use (an A/B alternative), set aside |
  | `stalls` | web attempts the stall guard ended (`QWEN_PROXY_STALL_TIMEOUT`): Qwen had sent nothing usable for that long after its first byte |

  What no field covers is `total_ms` minus the others, never below 0; the page shows it as "other". It is the
  proxy's work before the first attempt (the login check, an API-key token refresh that is due, the project lookup,
  the chat-reuse lookup), the image upload of `/v1/images/edits`, and the end of the response after the stream.
  Each finished chat request also logs one INFO line whose phases add up to the total, e.g.
  `timing qwen4-max@rt_sp: total 35.2s = wait 0.0 + first byte 0.8 + waiting 3.3 + thinking 18.7 + answer 12.4 + other 0.0 (attempts 1, captcha 0.0, mode Auto)`
  (`+ retry N` joins the sum when an earlier attempt failed, `+ rollover N` when the old chat was asked for a
  summary, `+ upload N` when the turn uploaded files (`, uploads N` in the brackets), `, upload limit (N as text, M shortened, K missing)`
  in the brackets when Qwen took no more uploads, `, stalls N` in the brackets
  when the stall guard ended an attempt, `+ setup N` from 0.05 s on, and `, rollover summary` or `, rollover full`
  closes the brackets when the conversation moved to a new chat).
  `/health.timing` is
  `{"requests", "total", "wait", "upload", "setup", "first_byte", "waiting", "thinking", "answer"}`: medians in ms
  over the latest 50 requests with a `timing` (failed ones included; `wait` is `queued_ms`), null before the first.
  `"backend"` and `"backend_reason"` **(addition)**: for a chat request, the route that answered (`"code"`, the
  Qwen Code route, or `"web"`) and why (`code/router.py`), e.g. `"weekly Agent limit 80% left > 20% reserve"`;
  null for the other endpoints. A reason can gain a suffix: `"; asked again after an empty reply"` when the first
  Qwen Code reply had no content and no tool call and it was sent once more, or `"; without the project's
  instruction: WHY"`. A turn that moved to the web route before any answer reads `"backend": "web"`,
  `"backend_reason": "Qwen Code failed before output: REASON"`; REASON is `"empty reply"` after a second empty
  reply, `"empty reply, finish_reason length"` after one that ran out of tokens (never asked again: it would end the
  same way), or `"the retry after an empty reply failed: CODE"` (a `code/` id is never moved: its client gets the
  empty reply). A streamed turn moves inside the response it began: its client already has Qwen Code's
  `X-Qwen-Backend: code` header and reasoning, and the web route's answer goes on in that stream with its `id` and
  `model` and no second role chunk. After the web route stalled twice (`QWEN_PROXY_STALL_TIMEOUT`) a turn Qwen Code
  takes reads `"backend": "code"`, `"backend_reason": "web route stalled, weekly Agent limit ..."` (a streamed one
  goes on in the web route's stream the same way); one it may not take reads `"backend": "web"`,
  `"backend_reason": "web route stalled; WHY"` (WHY as for any turn that stays on the web route). A resend after the
  first stall is in `"switches"` as `{"from": M, "to": M, "reason": "stall"}`.
  `"rollover"` **(addition)**: `"summary"` or `"full"` when the conversation outgrew its chat and this request
  moved it to a new one (with a handoff summary, or with the whole history: `QWEN_PROXY_ROLLOVER=full`, a failed
  summary, or a summary asked fewer than 3 turns before), else null. Also `"summary"` when the conversation went to another
  account or a smaller backup model with one (`QWEN_PROXY_HANDOFF`); `rollover_ms` has the time it took.
  `"tokens"`: `{"prompt", "completion"}` from the upstream's usage, plus `"cached"` **(addition)** on the Qwen Code
  route when the gateway reports `prompt_tokens_details.cached_tokens` (the prompt tokens its prompt cache served,
  see `QWEN_CODE_CACHE`); set back to null when an empty Qwen Code reply is dropped.
  `"history"` **(addition)**: for a turn the Qwen Code route served (the gateway answered, and the turn did not
  then go to the web route), `{"chars", "duplicate", "deduped"}`: the characters of the messages as the client sent
  them (content, reasoning, tool call arguments), the part of them in tool results that repeat an earlier one
  exactly (2000+ characters; counted whether or not `QWEN_CODE_DEDUPE` is on), and what the pointers took out (0
  while it is off; a repeat whose first copy cannot be named unambiguously goes up whole and is not in it); null for
  other requests, web-route requests included.
  `"tab"` **(addition)**: how the Qwen tab was at the request's last send in browser mode (`tab_state.py`, read by
  the readiness gate's own evaluate), else null: `{"state": visibilityState, "hidden", "focus": document.hasFocus(),
  "input_s": seconds since the page's last trusted input (a person's or the proxy's mouse moves; null = none since
  the page loaded), "tick_s": seconds since the proxy's own last mouse move (null = none yet)}`. Focus emulation
  makes `focus` true while Neura is attached. The request's details show it as "Qwen tab at send".
- The captcha banner asks you to solve a pending captcha in the browser window. After a verification block, the red banner and the
  Status tile (*Web cooldown*) count down `health.captcha.blocked.remaining`, not the pending captcha's timer.
  Only the proxy's web sends are paused locally. Qwen Code has a separate quota.
  Choose **Show the browser**, complete any verification in the attached Qwen tab, refresh that tab, then choose
  **Recheck proxy tab**. Your regular Chrome window may use a different profile.
  With several accounts the banner names the account (*Account work: ...*) and lists the others that wait for you; click one
  to change to it. The one that has waited longest comes first, and the one shown stays until it is over. Its buttons and its link act on the named account. A login that is left to you
  (`health.login.waiting`, or the account's) shows there too.
- `GET /ui/api/control` **(addition)** → `{"id", "restart": {"possible","reason","message","under_way"}, "running_requests", "signing_in": [label],
  "waiting": [{"key","label","secret","pending"}], "after": {"url","moves","message"}|null, "put_back": [{"key","label","secret","refused","back","why","at"}]}`
  (`server/control_api.py`). `id` is new at each start of the server. `reason` is null or `terminal`, `no_app`, `old_app` or `not_allowed`
  (`control_api.may_restart`: this computer or a trusted WireGuard peer), with a sentence in `message`. `running_requests` counts the `/v1`
  requests without a complete answer. `signing_in` names the sign-ins that a restart would end: `Qwen Code` for the default Qwen Code login, else the
  account's label; empty for a viewer that may not use the accounts. `waiting` is every row of `GET /ui/api/settings` with a `pending` that no flag, environment or `.env` file
  overrides. `after` is where the caller finds the dashboard after a restart; `moves`: not here. `put_back` lists what the app undid after
  a failed start, whoever asked for that start, from `~/.neura/put-back.json`; a secret is only `"set"`.
- `GET /ui/api/projects` →
  `{"default", "allowed", "map", "from_prompt", "header", "known", "last", "warning", "models": [str], "restart": bool, "entries": [...], "note": str|null}`.
  `entries` cover every configured name (allowed, mapped, default), each
  `{"name", "directories", "default", "allowed": bool, "qwen_id", "last_used", "models": [str]}`
  **(addition: `allowed`, per-entry `models`, and `note`)**. `models` lists `base@name`,
  `base-thinking@name`, `base-fast@name` and `base-nothink@name` for the live (else built-in) base models, only while `QWEN_PROJECT_HEADER=1`.
- `GET /ui/api/chats?older_than=&project=` → as in the contract. `total` counts all recorded chats of this
  login before the filters **(clarification)**. `prunable` is false for ids that are not UUIDs, running chats and records with no confirmed owner.
  With `&account=all` or the id of one account (`default` too) **(addition)** it covers the added accounts: each chat has `"account"`, and there are
  `"accounts": [{"id","label","chats","reason"}]` for all of them and `"accounts_error"` (accounts.json cannot be read, so only the default
  account's chats are listed). `reason` (of the accounts asked for) is why nothing can be deleted there now, else null: `closed` (its Chrome does not
  run), `signed_out`, `unchecked`, `off`, `removed` (`label` null, its chats are not `prunable`), `no_login` (`QWEN_BROWSER=0` without a key).
  A chat can itself have `prunable:false` with `reason` of `running`, `owner_unknown` (no login confirmed at creation) or `wrong_login` (a different login is known).
  Nothing is asked of Qwen
  and no Chrome is started for it. A caller who may not use the added accounts gets the default one only, and 403 for another id.
- `GET /ui/api/mcp` → `{"path", "servers": [...], "warning"}`; each server
  `{"name","transport","target","command","args","env","headers","url","disabled","timeout","auto_approve","allowed_tools","is_self"}`.
  `args` and `url` are masked as in `neura mcp list`; `env` and `headers` values are always `"***"`.
  A mask is `***` or `***` + the last 4 characters (values over 12 characters). Masked: arguments after a
  `--key`/`--token`-like flag, `KEY=value` with a secret-looking key, known key prefixes (`sk-`, `ghp_`, ...), and in
  every URL the userinfo password (or a bare userinfo), every query value, the fragment, path segments of 16+
  characters with at least 2 letters and 2 digits, and the segment after one named like key/token/secret.
- `GET /ui/api/settings` → `{"path", "locked_note", "groups": [{"name", "description", "settings": [row]}]}`. `kind` is `"str"` for path
  and decimal (`QWEN_PROXY_MIN_INTERVAL`) settings **(deviation)**. Secrets show `"set"` or null and their `default` is
  null. Each row also has `"locked": bool` and `"locked_why"` **(addition)**: `"expert"` for the settings nobody changes here, `"not_allowed"` for those
  that this caller may not change (see `POST /ui/api/settings`), else null. `"locked_note"` beside `groups` is the sentence for the first kind.
  A bad flag, environment or `.env` value still overrides config.env even when the running value fell back to a default.
  `QWEN_PROXY_BROWSER_PATH` is a `select` of the four browser names, plus the path that is set, if one is. `QWEN_PROXY_URL` has no row: nothing reads it. **(Addition)** What the page needs to draw a fitting control, all from `settings.SETTINGS`
  (`SettingSpec.choices`, `minimum`, `maximum`, `step`, `unit`, `placeholder`, `input_type`):

  | field | what |
  |---|---|
  | `input` | `toggle` (a bool), `select` (a fixed set of values), `number`, `text`, `secret`, `list` (comma-, `;`- or `;;`-separated values) |
  | `choices` | for `select`: `[{"value", "label", "hint"}]` in display order (`hint`: one sentence on what picking it does); else null. On/off settings are bool toggles stored as `"1"`/`"0"`, never selects |
  | `min`, `max`, `step`, `unit` | for `number` (each may be null; `unit` is `s`, `%`, `chars` or `per min`); all null otherwise |
  | `placeholder` | a short example for `text`/`list` inputs, or null |
  | `separator` | for `list`: what the items are separated by, as the setting is parsed (`SettingSpec.list_separator`): `","`, `";;"` (`QWEN_PROXY_TITLE_SKIP`, `QWEN_PROXY_REFUSAL_PATTERNS`, whose regexes may hold commas) or `";"` (`QWEN_PROJECT_MAP`); null otherwise |
  | `pending` | the value config.env holds when the running server uses another one (a restart-only setting saved since the start, or one a flag, the environment or `.env` overrides), in `value`'s form; a key the file no longer holds while the running value came from it shows its default. Secrets show `"set"`, or `""` for a value removed. Null when nothing is pending. Values are compared parsed, so `~/x` or `on` vs `1` are not pending |

  `description` is one sentence about what the group is for. Every setting is in a named group (no "Other").
  **Local assistance** groups the eight `QWEN_PROXY_MLX_*` settings. A change on the page is used at once (`MLX.follow`): a managed
  model stays as it is when only the review, the timeout or the updates change, even after a failed installation.
  `external` uses a running OpenAI-compatible server on loopback, such as llama.cpp on Windows.
  On Apple Silicon, `managed` authorizes installing MLX-VLM and downloading weights.
  [Answer review](GUIDE.md#optional-answer-review) is a separate opt-in: unlike masked punctuation repair,
  `suspicious` and `all` send potentially sensitive assistant text excerpts to the local model. `all` also delays
  streaming by buffering web text answers.
  Choices and ranges are checked by `settings.check_value`, the same check `neura config set` and server start use.
- `GET /ui/api/alerts` **(addition)** → `{"on","server","changeable","message","device","target","targets": [{"value","label","needs","ready","note"}]}`
  (`server/setup_api.py`). `server` is the host alerts go to, null for a caller that is not trusted. `message` says why `changeable` is false.
  `device` is the name alerts use: the label, else this computer's name; `""` when they name none, null for a caller that is not trusted. `targets` are
  the choices of `QWEN_PROXY_NTFY_TARGET` with what each needs, and in `note` what is missing now. The topic is never in it.
- `GET /ui/api/local-model` **(addition)** → `{"changeable","message","managed": {"possible","message","installed"},"settings": {"mode","port","url","model","model_id",
  "review","auto_update","timeout"},"overridden": {field: where},"state","says","progress","error","running": {"model","version"}|null}`. `state` is that of
  `health.mlx`, `says` a sentence on it, `error` one while it is `unavailable`. `progress`, only while a managed model starts:
  `{"step": "environment"|"packages"|"model","number","of","since","downloaded"}`; `downloaded` is the size of the model's files in Hugging Face's cache.
- `GET /ui/api/code` → the `/health.code` object (`mode`, `logged_in`, `plan`, `reserve`, `remaining_pct`,
  `remaining_read_at`, `remaining_pct_age_s`, `exhausted_until`, `cooldown_until`, `requests`, `fallbacks`,
  `empty_replies` (Qwen Code replies that finished with no text and no tool call), `last_error`, `prompt_tokens`
  (the prompt tokens of every Qwen Code attempt since the start), `cached_tokens` (the part of them its prompt cache
  served), `history_chars`, `duplicate_chars` and `deduped_chars` (the request record's `history` added up since the
  start, once per turn; `duplicate_chars / history_chars` is the share `QWEN_CODE_DEDUPE` could remove))
  plus `"login"`: the dashboard's Qwen Code login (`code/login_flow.LOGIN.snapshot()`):
  `{"state": "idle"|"pending"|"ok"|"failed"|"expired", "user_code", "authorization_url", "expires_at" (epoch s),
  "opened": "chrome"|"browser"|"none"|null, "plan", "error"}` **(addition)**. Read from memory and the login file; nothing
  is sent to auth.qwen.ai, api.qwen.ai or Qwen. No token is ever in it.
- `GET /ui/api/usage` → the `/v1/usage` object as last read **(addition)**. It never reads Qwen (no GET does); the
  page reads with `POST /ui/api/usage/refresh`. `available` is null until the first read. `models`: the models Qwen
  refuses now, `[{"model", "exhausted", "recovers_at" (ISO or null), "seen_at", "message"}]`; empty, or absent on an
  older server, when none is (the page treats both the same). `uploads`: the daily file-upload limit,
  `{"exhausted", "recovers_at" (ISO, approximate, or null), "seen_at", "message"}`; the Usage dialog shows it.
- `GET /ui/api/accounts` **(addition)** → `{"configured", "error", "rotation": {"on","captcha","order","return","events"}, "browser": [...],
  "code": [...], "groups": [{"name","browser","code","projects","other_projects"}], "moves": [...]}`, times ISO in UTC, unknown values null.
  A browser row: `{"id","label","default","enabled","running","signed_in","login_problem","group","limits": [{"kind","model","since","until"}]}`; a Qwen Code
  row has `logged_in`, `verified`, `linked_browser` and `weekly_left_pct` in place of `running`, `signed_in` and `login_problem`. An added account also has
  `deletable` (false: its profile folder or login file is the person's own and is never deleted) and, a browser one, `chats` (how many are recorded). Every row has
  `signin`, null or `{"state": "opening"|"waiting"|"confirmed"|"failed", "reason": null|"timeout"|"cancelled"|"closed"|"wrong_login"|"same_login"|"no_answer"|
  "no_chrome"|"refused", "message", "since", "until", "url", "code"}`: the [sign-in](#routes-that-start-something-and-write-routes) that is waited for, or how the
  last one ended, for 10 minutes. `message` is one sentence for the person, or null; `until` is null while a Qwen Code login is opening and once it is over; `url`
  and `code` are what a Qwen Code login is approved with while it waits. `asked_by` is there only when a linked computer asked for that sign-in: its name. The page then says who asked, and that *Cancel* stops it. `signin` is always null on the default Qwen Code row, and on every row for a viewer that may not use the
  accounts. Limit kinds: chat, model, upload,
  captcha, block, code_quota, code_rate, reserve. It starts no Chrome and asks Qwen nothing: `running` is true while a tab is attached or a Chrome that the server started runs, false for a
  minute after a Chrome could not be started, else null; `signed_in` is what the last check said, and
  `login_problem` one sentence on why it did not confirm the login (null when it did): `signed_in` is then false when nobody is signed in or Qwen
  refuses the sign-in, and null when Qwen did not say. For the default account, whose chats go on, it is only told; `weekly_left_pct` is null when older than 30
  minutes. After a restart `limits` is empty until a turn meets one again. `moves`: `{"time","request_id","route","model","from","to","reason","note"}`,
  the newest 20 of the kept requests that are over. No email, path or token is in it.
  - **Accounts of [linked computers](ACCOUNTS.md#accounts-of-another-device)** are rows too, with `device`: `{"id","name","state","seen","number","note"}`, null or absent for an
    account of this computer, and `actions`: what this caller can do with it (`toggle`, `rename`, `remove`, `signin`, `signin_cancel`, `ask_again`, `confirm`, `cancel`).
    `state`: `online`, `offline`, `not_granted`, `unsupported`, `unpaired`, and for a link that is no account yet (id `l-…`) `waiting`, `confirm`, `denied`, `expired`
    or `missing`. Their ids stand in the lists of `groups`. `loose`: the order for requests in no group, only while such an account is there; `devices_error`: why none can be used.
    The routes of an added account take their `node-…` id as well, but only on this computer's own dashboard. `PUT /ui/api/accounts/loose` with `{"browser","code"}` sets that order.
- `GET /ui/api/usage/estimate` **(addition)** → `{"recording","since","rows": [{"account","route","model","period_start","sends","prompt_tokens","tokens_complete",
  "periods","limit","used_pct","at_least","confidence","reason"}]}`, web chat models only. `limit` is `{"sends": [low, high]|null, "prompt_tokens": ...}`; it and
  `used_pct` are null, and `confidence` is "none", until the limit was reached often enough to learn it, and again when more was sent than it allowed. `limit` can be there with
  `used_pct` null: while the limit holds, and when something since the last limit is not known. `confidence`: none or low, never more. `used_pct` is a range, never one number; with
  `at_least` true only its low end says something (the high one is 100). `reason` is one or more whole sentences for the person, with times of the computer Neura runs on. `period_start` is since when `sends` counts: the end of the last limit, or 24 hours ago when that is later; null while the limit holds.
- Callers that `/health` does not tell of the accounts get the default account only from these routes and from `usage/history`, and a fixed sentence in
  `error`. `GET /ui/api/logs` and `/ui/api/logs/stream` are a 403 for them once there is an `accounts.json`, or was one since the server started; a stream that
  is open then ends.
- `GET /ui/api/usage/history?days=30` (1-180) → what `neura usage history --json` prints **(addition)**, read from
  `sends.db`; the *Usage history* dialog shows it. `{"since","days","path","recording","accounts": [{"account","label","models","limits",
  "uploads"}]}`. A model has `route`, `model`, `sends`, `refused`, `unsure`, the token sums (null when Qwen reported none),
  `tokens_unknown`, `tokens_complete`, `chars`, `first` and `last`; a limit has `route`, `kind`, `model`, `times`,
  `last_met`, `recovers_at` and `ended`, and for the chat, model and weekly limits `periods` and `since_then`. A web model also has `estimate`, the fields of a row of
  `/ui/api/usage/estimate` without account, route and model.
- `GET /ui/api/usage/tokens` **(addition)** → `{"enabled","reason","since","windows": {"24h": W, "30d": W, "all": W},"providers": [{"id","since","windows"}]}`, W =
  `{"requests","sent","received","cached","sent_unknown","received_unknown","cached_unknown"}`. The top-level `windows` counts the tokens Qwen reported for all accounts, both routes
  and callers with an API key together, from `sends.db`. `sent` are prompt tokens, `cached` the part of them served from cache (null when no request of the
  window reported it), `received` completion tokens. `requests` are those of clients: the retries, moves, backup models and summaries of one are not counted
  again, but their tokens are added. A request made only of refused sends without tokens is not counted. `*_unknown`: how many requests have a send whose number
  is missing, so the sum is too low by those; the audio stream of `/v1/audio/speech` never has one and does not count as missing. `since` is the oldest counted send. Rows that `sends.db` has dropped still count, in the short windows to a
  whole hour; those dropped before this version do not. `enabled` false (`since`, `windows` and `providers` null): `reason` is "off" (`QWEN_PROXY_SEND_LOG=0`) or "unreadable",
  else null. `since` and `windows` are Qwen's alone, and a turn on a paired device's account is counted on that device. 403 for callers that are neither this
  computer nor a trusted WireGuard peer.
  `providers`: the same numbers for each of `qwen`, `freebuff` and `local`, in that order, that was used at least once; [] when none was. Freebuff and local models are
  counted from this version on: one request of a client when it ends, with all its messages, by the tokens that were reported. One that was not sent or was refused does not count; one that
  failed later does, its numbers unknown. A local model of a paired device counts as `local` on the computer that asked, and not on the device. A device does not tell
  what came from its cache, nor any number for a stream with `stream_options.include_usage` false. Speed tests and checks of a local model are no requests.
- `GET /ui/api/desktop` **(addition)** → `{"id","available","message","login":{"enabled","revision","message"},"update":{"message","offer"},"crash"}`.
  On this computer or a trusted WireGuard peer, read the app status without checking GitHub. `id` is the start in `/control`. Unknown login state:
  `enabled` and `revision` null. `crash` is null or `{"at","message"}`. `offer` is null or `{"sha","installed","offer","expires"}`:
  two full commit ids, an opaque offer and the expiry in Unix seconds. The background check below never authorizes an installation.
- `GET /ui/api/update` → `{"enabled","repo","installed": {"version","commit","short","kind","where"},"latest": {"sha","short","date","message"}|null,"behind","ahead","checked_at","error","command"}`
  from the last check **(addition)**; nothing is sent to GitHub.
- `GET /ui/api/models` → as in the contract, each model with `"project": name|null` **(addition)**;
  `model@project` ids are listed while `QWEN_PROJECT_HEADER=1` and `QWEN_PROXY_LIST_PROJECT_MODELS=1`.
  While Freebuff is on, its rows have `"provider": "freebuff"` and `"source": "freebuff"`.

## Routes that start something, and write routes

- `POST /ui/api/providers` takes `{"qwen_concurrency":4}` (integer 0–64, default 0 = no additional cap). It requires the normal dashboard write checks and a local or trusted WireGuard peer. It returns the same snapshot as `GET /ui/api/providers`. Obsolete fields in `providers.json` are ignored on read.

- `POST /ui/api/control/restart` `{"id"}` **(addition)** → 202 `{"id","after"}` once the app that runs the server has said that it restarts it (at most 10 s). `id` is the
  one of `GET /ui/api/control`: a page that has missed a restart gets a 409 `other_start` instead of a second one. Who asks at the same time gets the same answer. 403
  `not_allowed`; 409 `terminal`, `no_app`, `old_app`, `update`, `stopping`, `busy` or `no_answer`, each with a sentence. The server asks on the pipe on which it
  reported its start, and the app answers on the server's stdin, so no other program or user can ask the app (`restarting.py`). With the
  request goes what the server runs on for each waiting setting. If the start fails, the app writes back those that can be the cause and that
  nobody has changed since, and starts again. If that start fails too, only what is proven stays back (a port in use, a value that cannot be used); the others are the
  person's again and are not in `put_back`. For its own **Restart** and **Start** it compares with `config.env` as of the last start that worked
  ([desktop.md](desktop.md#use-the-window-and-menu)).
- `POST /ui/api/control/put-back/seen` `{}` → the control object, after `put_back` was cleared.
- `POST /ui/api/accounts` `{"kind": "browser", "label", "take_over"?}` or `{"kind": "code", "label", "browser": id|null, "take_over"?}` **(addition)** → the new
  `GET /ui/api/accounts` object with `"added": id`. Adds the account and starts its sign-in, as the next route does. `take_over` (default false): it joins, as the last
  one, the group of the account with the same Qwen login, else the default account's, else the one for other projects; without any, a group `main` is made, the default
  account first, for every project that is in none. 400 with `error.fields` (`label`, `browser`, ...).
- `POST /ui/api/accounts/{id}/login` `{}` → the object. It returns at once; the server waits (`signin.py`), and closing the page changes nothing. A browser account
  (`default` too): its Chrome opens with a window on the computer the server runs on, for at most 10 minutes, until Qwen names the login; while that goes on, a second
  call only brings the window forward. The default account has none with `QWEN_BROWSER=0` (409). A Qwen Code account: the login it has is checked first; when Qwen does not
  confirm it, a device login starts, with its approval page in the Chrome of the linked browser account. A login that is another account's is not kept.
- `POST /ui/api/accounts/{id}/login/cancel` `{}` → the object. Ends the waiting; the account stays, and a Chrome that is open too.
- `DELETE /ui/api/accounts/{id}` `{"delete_profile"?, "forget_chats"?}` for a browser account, `{"delete_credentials"?}` for a Qwen Code one (each default false) → the
  object with `"notice"`: what stays and what is gone. It ends the sign-in that is waited for and the account's Chrome, also one that a command started, when it has that
  account's profile. 409, and the account stays: it answers a request, or one waits at its captcha; the files to delete are the person's own; with `delete_profile`, its
  Chrome could not be closed. Nothing is deleted at Qwen; `delete_credentials` revokes the login there. Once
  the account is out of accounts.json the answer is a 200 whatever happens, and `notice` names what could not be deleted. With the last added account the groups go too, unless one still
  matters ([ACCOUNTS.md](ACCOUNTS.md#undoing-it)).
- `PUT /ui/api/accounts/groups/{name}` `{"browser": [ids], "code": [ids], "projects": [names], "other_projects": bool}` (all four), `DELETE` of the same path, and
  `PATCH /ui/api/accounts/{id}` `{"label"?, "enabled"?, "take_over"?}` (`take_over`: true as above, false takes it out of its group) **(addition)** → the new `GET /ui/api/accounts` object, with `"notice"`: a sentence about chats that stay
  behind or a Chrome that stays open. 400: the body or a rule; 409: the account or group is gone, another command holds the file for 10 s, or accounts.json cannot be
  used; 403 `account_forbidden` for callers that may not use the accounts.

- `POST /ui/api/mcp/{name}/tools` starts the server. `{}` or no body → `{"ok","tools": [{"name","description","allowed","auto"}],"error"}`.
  Send `{"bulk":true}` to request the opaque `revision` needed for [atomic permission changes](#mcp-servers). If absent, bulk controls are unavailable.
- `POST /ui/api/mcp/import/claude/list` (body `{}` or none) →
  `{"candidates": [{"key","name","transport","target","source","status","note"}]}` **(deviation: was
  `GET /ui/api/mcp/import/claude`)**. Each listing makes new keys (a hash of a random listing id, the source, the
  name and the target); keys of an earlier listing stop working, and every key expires after 5 minutes.
- `POST /ui/api/settings` `{"key","value"|null,"confirm"?: true}` → `{"ok", "applied", "restart", "note"}`. A value outside the
  setting's `choices` (compared case-insensitively) or its `min`/`max` is 400 `invalid_request`, e.g.
  `QWEN_CODE_MODE: must be one of off, explicit, prefer, fallback` or `QWEN_CODE_RESERVE: must be from 0 to 100%`,
  and nothing is stored.
  Settings that widen access or choose a program, profile, folder or config are refused with 403 `setting_locked` ("… change this with
  `neura config set`"), set or unset: `QWEN_HOST`, `QWEN_PUBLIC_URL`, `QWEN_PROXY_ALLOWED_HOSTS`, `QWEN_PROXY_ALLOWED_ORIGINS`,
  `QWEN_PROXY_UI`, `QWEN_CHROME`, `QWEN_BROWSER_PROFILE`, `QWEN_PROXY_MCP_CONFIG`, `QWEN_PROXY_URL`, `QWEN_PROXY_DUMP_SSE`,
  `QWEN_PROXY_ALLOW_API_RESET`, `QWEN_PROXY_UPDATE_REPO`, `QWEN_PROXY_PORT_MANAGER` (`dashboard.LOCKED`).
  **(Addition)** Only this computer or a trusted WireGuard peer changes `QWEN_PROXY_WIREGUARD`, `QWEN_PROXY_BROWSER_PATH`, `QWEN_PROXY_NTFY_URL`,
  `QWEN_PROXY_NTFY_TARGET` and the `QWEN_PROXY_MLX_*` other than the timeout (`setup_api.TRUSTED`); others get 403 `not_allowed`. `QWEN_PROXY_CAPTCHA_VIEW` and the four `QWEN_PROXY_FREEBUFF*` are changed only at this computer itself, not by a peer. Where a slip
  costs something the answer is a 409 `needs_confirmation`, and nothing is saved: `message` is the question, and the same request with
  `"confirm": true` is the yes. Asked about are: the managed local model and another model for it, its automatic updates, the review of replies, every change of
  the WireGuard address, a new topic in place of one, and another browser. `QWEN_PROXY_BROWSER_PATH` takes `chrome`, `edge`, `brave` or `chromium` when it is
  installed, never a path; the managed model is a 409 `not_here` on anything but a Mac with Apple silicon.
  `applied` is true only when the running server now uses the value. When a flag, the environment or a `.env`
  file wins, the answer is `applied: false, restart: false` with a `note` saying which source wins
  **(deviation: a restart would not help)**; settings read only at start give `restart: true`.
- `POST /ui/api/alerts/topic` `{"confirm"?: true}` **(addition)** → the `GET /ui/api/alerts` object with `"subscribe"`: makes a random topic on ntfy.sh and uses it at once.
  `POST /ui/api/alerts/subscribe` `{}` → `{"topic","server","web","app"}`: the topic, its web page and the link that opens ntfy's Android app. These two
  answers are the only ones that hold it. `POST /ui/api/alerts/test` `{}` → `{"ok","message"}`: one test alert, as `neura notify-test` sends it, and what became of it.
  `POST /ui/api/alerts/off` `{}` → the object. 403 `not_allowed`; 409 `alerts_off` without a topic; 409 `overridden` when a flag, the environment or `.env` sets it.
- `POST /ui/api/local-model` `{field: value|null, ..., "confirm"?}` **(addition)** → the `GET /ui/api/local-model` object: saves the fields in one write and uses them at once.
  `{"mode": "off"}` also ends an installation. Sending `{"mode": "managed"}` again after a failure asks before retrying. 400 with `error.fields`.
  `POST /ui/api/local-model/test` `{}` → `{"ok","message"}`: one short question to it, which counts as no repair.
- `POST /ui/api/chats/prune` `{"ids","confirm": "DELETE <n>","older_than"?}` → `{"deleted","gone","failed","errors"}`;
  ids must be UUIDs in this login's record, at most 200, no repeats; deletion goes through `chats.delete_chats`. A login that was refused, a captcha or
  a WAF block ends it early, with `"stopped: WHY"` last in `errors`. It can take minutes (a captcha waits up to 3; one by one, a second apart, after
  a refused batch), so the page waits up to 15 minutes for the answer.
  With `older_than` (as for `GET /ui/api/chats`, e.g. `7d`; 400 when it cannot be read) a chat is deleted only if it is still unused for that
  long at the moment the request to Qwen leaves: looked at before a batch, again after a captcha or another wait, and before each single one.
  A chat used since, one with a turn running in it now and one no longer in the record stay, and are counted in `"kept"`. Without the
  field the server still checks the login, the record and running turns. Without either field (`account`, `older_than`) it reports any kept chats in `errors` instead of `kept`.
  With `"account"` (an id, or `default`) **(addition)** all ids must be chats of that account, and they are deleted with its login only: an added account's
  Chrome must run and be signed in with the login that is known for it, asked again after every wait. No Chrome is started. The answer then
  always has `kept` (a chat with a turn running stays, also without `older_than`) and `"stopped"`: null or `{"reason","message"}`, with the reasons above and
  `owner_unknown`, `wrong_login`, `unchecked` (Qwen did not say whose sign-in it is, or it is not known whose it should be), `unreadable`, `captcha`, `limit`, `error`.
  A stop leaves the untried chats in the record; they aren't counted as used (`kept`). A limit (429)
  stops the run, here and without `account`. Unknown and removed accounts have different 400 messages. Without the field it is the default login's chats, as before.
- `POST /ui/api/chats/retitle/preview` `{"account","ids"}` **(addition)** → `{"account","changes","skipped","stopped"}`. One account, up to 200 ids.
  Each proposed change is `{"id","before","title","proof"}`. `POST /ui/api/chats/retitle` `{"account","changes","confirm":true}` sends the changes
  exactly as previewed → `{"account","renamed","skipped","failed","stopped"}`. `renamed` lists ids; `skipped` and `failed` list `{"id","reason"}`.
  `stopped` is null or `{"reason","message"}`. The page does not retry a confirmed rename automatically.
- `POST /ui/api/chats/forget` `{"ids"}` → `{"forgotten"}`. Rechecks for running turns at submission and skips those chats, adding `"kept"` with their count when nonzero. `running` takes precedence over other row reasons, even on older records.
- `POST /ui/api/mcp/{name}` → the server object. For [atomic permission changes](#mcp-servers), include `revision`. Without it, the original `{"disabled"?, "auto_approve"?: {tool: bool}, "allowed"?: {tool: bool}}` still works. Blocking a tool without `allowedTools` may start the server to list its tools.
- `POST /ui/api/captcha/focus` `{"account"?: id}` → `{"ok"}`; false when no browser tab is open (it never launches one).
  `account` is an added account; without it, or with `default`, it is the default one. Also false for an unknown or removed id, and for
  any added account when the caller is not shown them (`health.accounts`).
- `POST /ui/api/captcha/recheck` `{"account"?: id}` → `{"state": "clear"}` or state `cooldown`, `verification` or
  `unavailable`. `account` as above; where `focus` answers false for it, this answers `unavailable`.
  Only *Recheck proxy tab* sends this request ([token and same-origin checks](#tokens-and-origins)),
  not the status poll. It inspects the attached tab without launching or refreshing it or sending a chat.
  The recheck can end a cooldown only if the same tab loaded a new Qwen page after the block and no verification
  is detected. Neither `clear` nor an elapsed timer guarantees Qwen will accept the next web request.
- `POST /ui/api/usage/refresh` `{"refresh"?: true}` → the usage object. Reads Qwen when the last read is over 3 min old;
  `refresh: true` reads now, at most every 30 s **(addition)**.
- `POST /ui/api/usage/reset` `{"grantId", "confirm": "USE <grantId>"}` → `{"ok", "grant_id", "note", "usage"}`. Spends the
  reset card (it must be one Qwen lists now); restores the weekly Agent limit only. 400 `fields.confirm` without the exact
  text, 404 `unknown_reset_card`, 409 `reset_conflict`. Logged at WARNING. Works whatever `QWEN_PROXY_ALLOW_API_RESET`
  says (that setting is for `POST /v1/usage/reset` only, and is locked here) **(addition)**.
- `POST /ui/api/desktop/check` `{"id"}` and `POST /ui/api/desktop/login` `{"id","enabled":boolean,"revision"}` **(additions)** → the desktop object.
  Check for an update or set Launch at Login using the last revision read. `POST /ui/api/desktop/install` `{"id","offer","sha","confirm":true}`
  → 202 `{"id","after"}` when the app accepts the request, not a promise the installation will succeed. The page sends the original offer and
  commit only after confirmation. It never repeats these writes automatically, even after a change of server.
- `POST /ui/api/update/check` → the update object after asking GitHub (at most every 30 s; otherwise the last check)
  **(addition)**.
- `POST /ui/api/code/login` → the login object of `GET /ui/api/code` **(addition)**. Starts Qwen Code's device login
  (`LOGIN.start()`): asks auth.qwen.ai for a code, opens the approval page in a new Chrome window (`code/tab.py`, so the Qwen tab
  is not hidden) and polls in the
  background; it answers once the code is shown. While one is pending it returns that one. Already logged in: `state`
  `ok` without a request.
- `POST /ui/api/code/login/cancel` → the login object, after a pending login is stopped **(addition)**.
- `POST /ui/api/code/logout` → the `GET /ui/api/code` object plus `"logged_out"` (false: there was no login) and
  `"error"` **(addition)**. Stops a pending login, forgets the stored login and revokes its refresh token at
  auth.qwen.ai (`CodeAuth.logout`, as `neura code logout`). When the revoke fails the login is still forgotten here
  and `error` says so (200).
- `POST /ui/api/account/recheck` → a bare JSON array of doctor rows **(deviation: not wrapped in an object)**;
  reads Qwen at most once per 30 s.

### MCP servers

The MCP tab and `/ui/api/mcp` manage the servers Qwen can call (stdio, Streamable HTTP or SSE).
Other agents call Qwen at `/mcp` on the running proxy (Streamable HTTP, [SPEC §10](SPEC.md)).

**Atomic permission changes** (one tool, prefix category or server):

1. `POST /ui/api/mcp/{name}/tools` with `{"bulk":true}`. Review the names and descriptions.
2. `POST /ui/api/mcp/{name}` with that `revision` and **one** nonempty map, e.g. `{"revision":"<revision>","allowed":{"files_read":true,"files_list":true}}`. Use exact listed names, not a prefix or `*`. The server runs again to verify the list. The response includes the next `revision`.
3. For **Always allow**, use `auto_approve` instead of `allowed` with the latest revision. Only allowed tools can be approved. Blocking clears approval; allowing again doesn't restore it.

`409 stale_mcp_tools`: Neura couldn't verify the same server and tools. No permissions were saved. List and review again. This revision is separate from [paired device grants](#paired-mcp-api).

**Server configuration**

- `POST /ui/api/mcp` body `{"name","transport","command","args","env","url","headers","timeout","disabled"}` →
  the new server object. Unknown fields are a field error. A new server never has auto-approved tools.
  400 with `fields` for invalid input; 409 `mcp_exists` for a taken name. On add or edit, the recursion guard
  returns 400 `mcp_self` for this proxy's own `/mcp` URL (field `url`) or a command that would run the legacy
  `qwen-proxy-mcp` or `qwen-portal-mcp` server (field `command`).
- `PUT /ui/api/mcp/{name}` same body, every field optional → the updated object. Fields left out keep their
  value; a new `name` renames the server in place (409 if taken). Unknown keys of the entry,
  `autoApprove` and `allowedTools` are kept. For `env`/`headers`: `"***"`, `""` or the mask of the stored value keeps
  it, `null` removes the key, a key left out is kept. **(Addition)** A mask in `args` or `url` stands for the stored
  secret it was shown for, wherever it now is: a masked argument goes back to the stored one after the same flag,
  else at the same index, else the only one shown that way; a masked piece (a whole argument, a `KEY=` value, a URL
  password, path segment, query value or fragment) to the stored piece with that mask at the same place, else the
  only one with that mask. A value in the exact mask form that matches no stored secret, or several that nothing
  tells apart, is a 400 field error (`fields.args`/`url`/`env`/`headers`: "re-enter the secret value for …") and
  nothing is saved; the same holds for `POST /ui/api/mcp`, which has no stored secrets. A value stored as it is
  (even one that looks like a mask) is kept. Changing `transport` clears the fields of the old one.
- `DELETE /ui/api/mcp/{name}` body `{"confirm": "<name>"}` → `{"removed": true}`; 400 (`fields.confirm`) otherwise, 404 if missing.
- `POST /ui/api/mcp/import/claude` body `{"keys": [...]}` → `{"imported": [name], "skipped": [{"name","reason"}]}`.
  An unknown, expired or superseded key is 400 `stale_import` and nothing is imported. Only candidates that
  were `new` when listed AND are still new against the file are imported (`merge_candidates`); used keys stop working.
- Each add, edit, delete and import is logged at WARNING with the name and the masked target, never `env` or `headers`.

### Projects

- `POST /ui/api/projects` `{"name", "directory"?, "make_default"?}` → the `GET /ui/api/projects` object.
  Adds the name to `QWEN_PROJECTS_ALLOWED`, maps `directory=name` in `QWEN_PROJECT_MAP` (replacing another
  mapping of the same folder), and with `make_default` sets `QWEN_PROJECT` and drops `QWEN_PROJECT_ID`
  (a pinned id would otherwise still win). 400 `fields.name` for an empty name, over 150 characters, spaces at
  either end, or one with `=` `;` `,` `@` `/` `\` `?` `#` `%`, `..` or a control character (`projects.check_project_name`,
  the same check `config set` applies to `QWEN_PROJECT`, `QWEN_PROJECTS_ALLOWED` and the `QWEN_PROJECT_MAP` names;
  `/v1/models` and the dashboard never list a name it refuses); `fields.directory` for a folder with `=` or `;`.
  The page puts names into paths with `encodeURIComponent`.
- `DELETE /ui/api/projects/{name}` → the updated object; removes the name from the allowed list, the map and
  the default (case-insensitively). 404 when no setting names it. Nothing is created or deleted at Qwen.
- Values are written with `settings_store.set_values` (the checks of `config set`, one write) and applied to
  the running server unless a flag, the environment or a `.env` file sets that key; then `restart` is true
  (until a later save applies it) and `note` names the winning source.
