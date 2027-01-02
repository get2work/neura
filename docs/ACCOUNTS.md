# Several Qwen accounts

Paths under `~/.neura` assume a new installation. See [Migration](MIGRATION.md) for existing data and custom paths.

Neura can use more than one Qwen account. Then you can:

- send one project's work to one account and another project's work to another;
- choose the account for a single request;
- go on when one account is at a limit: another account of the same group takes the turn, [with a summary](#what-is-kept) when the conversation is too long for it. That is [on by default](#moving-at-a-limit) and does nothing until a group has a second account;
- [link another computer](#accounts-of-another-device) and use its Qwen accounts as further ones, when the person there allows it;
- do all of it on the dashboard's **Accounts** page: add accounts, sign in, make groups, see limits, remove. Nothing needs a terminal or a restart. The commands stay as the second way, but not for the accounts of other devices.

Without added accounts nothing changes.

> **Using several accounts to get past limits may break Qwen's terms. Qwen could restrict or close any of them, the one you already use included.** That goes for the accounts on other devices too, also when they belong to another person: theirs can be restricted because of what you send. Neura cannot tell you whether it is allowed for you. Nothing here hides that the accounts are used from the same computer. Try it first with an account you can afford to lose.

> **Not seen for real yet: a move at a limit, a move at a captcha, and Qwen Code with two logins.** Before the Neura migration, on 24 December 2026 two real accounts were tried on a Mac. Both answered, also at the same time, and nothing was shared. A conversation moved from one account to the other with its file, picture, project instruction and history; its reason was `return` (going back to the first account), not a limit. The second account's closed Chrome was opened and was still signed in. Everything else is only tested against simulated accounts. Nobody has checked that two real accounts have separate limits, that a captcha or block on one leaves the other alone, or how Qwen reacts to the moves. [Live test with two real accounts](LIVE_TEST.md) leads you through trying it, step by step. The accounts of another device were tested with two simulated devices only, not with two real ones or with real Qwen limits.

Words used here: the **default account** is the original login: the [Chrome it opens at its first start](GUIDE.md#chrome-login-default) (or an API key) and, if you use it, one Qwen Code login. A **browser account** is a chat.qwen.ai login with its own Chrome. A **Qwen Code account** is a Qwen Code login. A **group** is a list of accounts that may stand in for each other.

## Set-up

You need Neura ([how to install it](#installing-and-the-same-in-a-terminal)), Chrome (or Chromium, Edge, Brave) and one Qwen login per account.

### On the dashboard

1. Open the dashboard (*Open dashboard* in the menu bar app, or <http://127.0.0.1:8090/ui>) and its **Accounts** page. If the default account is not signed in, click **Sign in** there first: its Chrome opens.
2. Click **Add account** and give it a name, for example `spare`. A new Chrome window opens, always on the computer that Neura runs on, also when you use the page from your phone.
3. Sign in there with the **other** Qwen login. The page says when Qwen confirmed it. Leave that window open, like the first one.
4. Let the account take over when the other one meets a limit. That puts both into one [group](#groups), the default account first, for every project that is in no group. If you do not want turns to move, [switch it off](#moving-at-a-limit) or make groups without it.

That is all: the next request can use it. Nothing is lost when you close the page while it waits. It waits for 10 minutes; after that, or after **Cancel**, the account stays added and is not used until somebody signs in: click **Sign in** on it. When you quit Neura it closes the Chromes that it opened. The sign-ins stay in them, and it opens a Chrome again when a request needs it.

If the page says that it is the same login as another account, you signed in with the wrong one: sign out in that window, sign in with the other login, and click **Sign in** again.

### Installing, and the same in a terminal

#### Mac

1. Install Neura, in a virtual environment you keep:

   ```sh
   python3 -m venv ~/neura-venv
   source ~/neura-venv/bin/activate
   pip install "qwen-proxy[mcp] @ git+https://github.com/get2work/neura.git"
   ```

2. Sign in the default account, then leave that Chrome window open:

   ```sh
   neura warmup
   ```

3. Add a second account. A new Chrome window opens. Sign in there with the **other** Qwen login, and leave that window open too:

   ```sh
   neura accounts add browser spare
   neura accounts list
   ```

4. Put both in a group. The first one is used first. `rest` makes the group take every project that is in no group, and requests without a project:

   ```sh
   neura accounts group add main
   neura accounts group use main default spare
   neura accounts group rest main
   ```

5. Start the server (restart it if it runs):

   ```sh
   neura
   ```

   When one account is at a limit, the other one now takes the turn. If you do not want that, [switch it off](#moving-at-a-limit).

If you use the menu bar app, install it from the same environment ([how](GUIDE.md#menu-bar-and-notification-area)) and restart it after a `config set`.

In a new Terminal window, type the `source` line again first, or `neura` is not found. To update later, see [Updates](GUIDE.md#updates).

#### Windows

In PowerShell, run the programs in the virtual environment directly. No activation script is needed.

1. Install:

   ```powershell
   py -m venv "$HOME\neura-venv"
   & "$HOME\neura-venv\Scripts\python.exe" -m pip install "qwen-proxy[mcp] @ git+https://github.com/get2work/neura.git"
   & "$HOME\neura-venv\Scripts\neura.exe" --version
   ```

2. Sign in to the default account and leave its Chrome window open:

   ```powershell
   & "$HOME\neura-venv\Scripts\neura.exe" warmup
   ```

3. Add the second account. Sign in with the other login, leave its window open, then list the accounts:

   ```powershell
   & "$HOME\neura-venv\Scripts\neura.exe" accounts add browser spare
   & "$HOME\neura-venv\Scripts\neura.exe" accounts list
   ```

4. Make the group:

   ```powershell
   & "$HOME\neura-venv\Scripts\neura.exe" accounts group add main
   & "$HOME\neura-venv\Scripts\neura.exe" accounts group use main default spare
   & "$HOME\neura-venv\Scripts\neura.exe" accounts group rest main
   ```

5. Start the server (restart it if it runs):

   ```powershell
   & "$HOME\neura-venv\Scripts\neura.exe"
   ```

   When one account is at a limit, the other one now takes the turn. If you do not want that, [switch it off](#moving-at-a-limit).

In the examples below, replace `neura` with `& "$HOME\neura-venv\Scripts\neura.exe"` in every PowerShell window, including new ones.

### Qwen Code accounts

Only if you use the [Qwen Code route](GUIDE.md#qwen-code-route). On the page: **Add account**, *Also use Qwen Code with it*, or **Sign in** on a Qwen Code account. The approval page opens in the Chrome of the browser account it belongs to, and the page shows the link and the code as well. The login needs a Plus or Pro plan.

In a terminal:

```sh
neura accounts add code spare-code --link spare
neura accounts login spare-code      # Qwen Code's device login, approved in the Chrome of "spare"
```

The linked browser account (`--link`) has the same Qwen login. Its weekly limit and projects are then used for both. The Qwen Code account belongs into the same group; in a terminal: `neura accounts group use main default spare spare-code`.

### What the page does, and the commands

| On the Accounts page | Command | What it does |
|---|---|---|
| The cards | `accounts list` | Every account with its state. The command also says where its login is kept |
| **Add account** | `accounts add browser LABEL` | A free DevTools port and a new profile folder, then Chrome to sign in. In a terminal it waits, at most 10 minutes, until Qwen confirms the sign-in; Ctrl+C stops the waiting and keeps the account. `--profile PATH`, `--port N`, `--no-open` |
| **Add account**, with Qwen Code | `accounts add code LABEL` | A Qwen Code account. `--link ACCOUNT`, `--credentials PATH` |
| **Sign in** | `accounts login ID` | Opens the account's Chrome and waits in the same way, or runs the device login. `--no-browser` only prints the link |
| **Rename** | `accounts rename ID LABEL` | The id stays the same |
| The switch | `accounts enable ID`, `accounts disable ID` | A disabled account refuses requests |
| **New group**, **Edit**, the arrows | `accounts group ...` | Which accounts a project uses: see [Groups](#groups) |
| **Remove** | `accounts remove ID` | See [Undoing it](#undoing-it) |

`ID` is the id or the label. Both ways follow the same rules, and a running server uses every change at the next request.

Only the commands have `--profile`, `--port` and `--credentials`. Without a wish of your own you never need them: a new folder and a free port are always right, Chrome does not let another program drive the profile you use every day, and a folder of your own is never deleted by Neura.

While somebody signs in in an account's Chrome, requests for that account get a 401 that says so, and nothing is sent. The default account goes on, as it always does.

Each account needs a Qwen login of its own. The first login the proxy sees in an account's Chrome stays that account's. Another login there, or one that another account already has, is refused with an error. So is every request while Qwen does not say whose login it is.

## Accounts of another device

Say you have a Mac and a Flow Z13, each with its own Qwen login. **Link** the Mac to the Z13, and the Z13's Qwen chat and Qwen Code accounts that the person there allows stand among the accounts on the Mac. They are spares like any other: with limits, a switch and a place in a [group](#groups). The Z13 answers with its own login, in its own Chrome. No password, cookie or token leaves it.

Linking works in one direction. The Z13 can use the Mac's accounts only when the Mac allows that too. A computer never passes a turn on to a third one. Without a link everything works as before.

Below, the **main** is the computer that sends a request, here the Mac. The **node** is the one whose account answers, here the Z13. Nobody chooses these parts: a link makes them, and with a link each way each computer is both.

> **Read the [warning](#several-qwen-accounts) first.** Using the accounts of another device to get past limits may break Qwen's terms, and Qwen could restrict or close any of the accounts, the other person's included. Ask that person before you use theirs.

> **Tested with two simulated devices only**: not with two real computers, and not with real Qwen limits or captchas.

> **Link only devices and people you trust.** The answers of another device become part of your conversation. Qwen on the main reads them later and may act on them with the main's tools. When your own client brings the tools, the device's answer decides which of them are called, and with what.
>
> Neura runs the main's own MCP tools only for answers of the main's own accounts, never for a call that a device's answer asks for. That does not protect you from what an earlier answer of the device says in the conversation.

### Link a Mac and a Flow Z13

Here the Mac is to use the Z13's accounts. Open each dashboard on its own computer (`http://127.0.0.1:8090/ui`), not over WireGuard.

1. **Both:** Update Neura and restart it. An older version cannot do this. Connect WireGuard, and sign in to Qwen on the Z13.
2. **Mac:** Open **Accounts → Add account**. Under **From another computer** Neura looks for your other computers. Choose **Link** beside the Z13. Tick *Let Flow Z13 use my accounts too, if it asks* when the Z13 may use the Mac's accounts as well.
3. **Z13:** At the top of its page Neura says that the Mac wants to use your Qwen accounts. Compare the six-digit number with the one on the Mac. Untick what the Mac may not use, then choose **Allow**. *Also use Mac mini's accounts from here* links the other way too.
4. **Mac:** It asks whether the Z13 shows the same number. Choose **Yes, use it**. Until then nothing is sent to the Z13.

The account is now on the **Accounts** page of the Mac, as the last one of the default account's group. It takes over when the others meet a limit, as long as [**Moving at a limit**](#moving-at-a-limit) is on. Change the order with the arrows under **Groups**. If the numbers differ, choose **No** on the Mac and **Don't allow** on the Z13: another computer may have answered in its place.

- **Two computers that are already paired** ask for no number.
- **Both computers look only in your WireGuard network.** Neura knows it when `QWEN_PROXY_WIREGUARD` is set ([WireGuard](GUIDE.md#wireguard)). Else the page names the network it sees and asks whether it is yours.
- **Not listed?** Choose **Type an address** and give the WireGuard address of the Z13, or use a code.
- **With a code**, also without WireGuard, in the same private network: on the Z13 choose **Accounts → Let another computer use my accounts → Show a code**. On the Mac choose **Add account → Enter a code**, paste it and choose **Link** below it. It works once and for a few minutes. Whoever has it can use these accounts.
- **The firewall** of the Z13 must let port 47873 in from your WireGuard network. When nothing answers, Neura looks at this port on the Mac too and says so when it is closed there. With the [ports and firewall manager](GUIDE.md#ports-and-firewall-manager) on, **Check ports and firewall** leads to it.
- **Switch off being found** with *Let my other computers find this one*, under **Computers that use my accounts**. Computers that are linked already go on working.

If you want a backup model, switch on *When Qwen4-max is used up everywhere, use Qwen3.8-max on this computer* under **Adjust moving**. *Then try Qwen3.8-max on the other accounts and devices too* below it is on already. Above it the page says the order in words, for example "Qwen4-max: Mac mini, then Flow Z13. Then Qwen3.8-max: Mac mini, then Flow Z13.", and which accounts are skipped now and why. With a backup rule of your own it names your models instead of Qwen3.8-max.

### The card of such an account

It has the name of its computer and these controls. They count on this computer only:

- **The switch** stops or starts its use here.
- **Rename** gives it another name here.
- **Remove** stops its use here. The Z13 keeps its login. When it was the last account of the Z13, the Z13 is told and takes the permission back. Later you can link it again.
- **Sign in on Flow Z13** opens a sign-in window there, so somebody has to be there. It needs the permission **Manage accounts**.
- **Ask again** asks the other person once more, after a refusal or when the permission is gone.

### The three permissions

The person at the node gives them, for each main and each account. Each one is off until then. **Allow** at a link gives the first two for the ticked accounts. **Change** under **Computers that use my accounts** shows all three.

| Permission | What the main can do with it |
|---|---|
| **Use accounts** | Send chats and agent turns to Qwen on the ticked accounts. They use up those accounts' limits |
| **Manage accounts** | Switch added accounts off and on, and have a sign-in window opened there. The default account cannot be switched off, and the default Qwen Code login cannot be managed at all |
| **Run MCP tools** | Let turns on those accounts run the ticked MCP servers of the node ([more](#mcp-tools-on-two-computers)). Works only together with **Use accounts** |

A permission is for one Qwen login. When another login is signed in to that account, it ends, and the page says that the login has changed. For an MCP server it ends when its command, arguments, folder or address changes. Allow it again if you still want it. If the earlier login or server comes back, the permission counts again, unless you took it away. Permissions for local models (**Chat inference**, **Automatic**, **Manage**), for shared MCP tools and for the [text chat](#text-chat-through-another-computer) do not count here.

**An account cannot be ticked?** The page says why. Usually Neura has not confirmed its login: sign in to it on the node first. A default account that runs on an API key cannot be shared.

**The default Qwen Code login** can be shared for use, not for management. Nothing in it says whose login it is, so Neura asks Qwen when another computer asks for it, and when you open the permissions with **Change**. That can take up to 20 seconds. The permission is for the login that Qwen names, and Neura checks it again before each request that it sends for the main.

- **When Qwen does not say whose login it is**, it cannot be shared for now. The dialog says what to do; usually it is enough to open it again after a minute.
- **When nobody is logged in to Qwen Code** on the node, choose **Log in to Qwen Code** on the node first, beside the account or on its **Overview**. Only the person there can do that. When it is logged in, the node asks once whether the main may use it too.
- **Its weekly limit** counts only when the default Chrome on the node runs and is signed in with the same Qwen login. Else it is unknown: `code/<model>` requests still go there, but `QWEN_CODE_MODE=prefer` passes it over.

**A Qwen Code account added on the node** is passed over by `QWEN_CODE_MODE=prefer` too while its weekly limit is unknown. That is so until its linked Chrome was used there since Neura's last start. `code/<model>` requests go there at once.

**When the main asks for a sign-in**, a Chrome window opens on the node, or the approval page of a Qwen Code account. The account's card there says why, for example "Sign-in asked for by Mac mini". If you do not want it, choose **Cancel** on that card. The main has **Cancel that sign-in** for it, which works only for a sign-in that this main asked for. Any other one can only be cancelled on the node. The main sees whether the sign-in is open or how it ended, never the link or code.

### What each side sees

- **The main** sees of each allowed account: its name, whether it is signed in, running or waits for a captcha, its limits and when they end, its models, the weekly Agent limit left or the estimate of the chat limit, the replies and errors. It does not see the login, the email, or other chats and files of the node, except for files and data in the results of an MCP tool that you allow.
- **The node and its Qwen account** get the full text of each turn that goes there: system prompt, history, tool definitions and results, attached files. The chats appear in that account's history on chat.qwen.ai. For a turn in a project the node also gets the project's name, instruction and list of files, and [makes a project of its own for it](#projects-and-chats-on-the-node). The person at the node can read all of it. The node's **Requests** tab lists these turns as `node turn from <name>`.
- That account's memory and personalization at Qwen can show up in the replies.

### Projects and chats on the node

**A main never gets into the projects of the person at the node.** For each project of the main, the node makes a separate one in its Qwen account, named like `app (Mac mini)`. Web requests of that main run only in there, also when the person has a project `app`. The main does not learn which other projects there are.

- **A project with files** is passed over on the node, because Qwen would answer without them. The log says so: `project app has files; projects with files cannot be used on another device yet, so this device is passed over`. Neura has no way yet to give those files to the separate project.
- **Some projects stay free for the person there.** Qwen allows each account a limited number of projects (10 in our measurement). Neura on the node makes a new one for a main only when at least 3 more can still be made afterwards. Else the node is passed over, and the log says `the account there has too few free projects`. Projects that were made before are still used.
- **The instruction** goes along when the project is made. If you change it on the main later, the separate project keeps the first one, and each new chat gets the new one as text too.
- **A new permission** gets new chats, but no new projects: those made before for this main and the same login are used again. A permission is new when it was taken away and given again, not when you only add another account.
- **Another login** in that account gets new projects and new chats.
- **Old ones stay** in the Qwen account until the person there deletes them. When one that is in use is deleted, the next request makes a new one.
- **Qwen Code requests** use no project there. The instruction goes along as text.

**Deleted chats:** when the person at the node deletes a chat of the main on Neura's **Qwen chats** page there, or chooses **Forget locally** for it, it is not continued. The main's next message starts a new chat with the history.

### Take it back

- **On the node:** **Accounts → Computers that use my accounts**. **Revoke** ends all three permissions of that main; **Change** lets you untick single ones. It works at once, also in the middle of an answer, a captcha or a tool. What Qwen already has stays at Qwen, and what a tool already did is not undone.
- **On the main:** the switch on the account's card, or **Remove**.
- **Don't allow** keeps that computer from asking again for 24 hours, **Don't ask again** for good. **Unblock** under **Computers that use my accounts** ends that.
- To end everything, revoke the pairing on the node under **Local models → Devices → Can access this computer**. That ends the text chat and shared tools too.

### Captchas on the node

The person at the device where a captcha appears solves it there, in that device's Chrome. The window, the sound and, if [phone alerts](GUIDE.md#mobile-alerts-with-ntfy) are set up on that device, the alert all come from there. The main only shows that the node waits for a captcha. Through the pairing it cannot show, open or solve it.

If **Captchas on your phone** is on at the node, you can also [solve it from your phone](GUIDE.md#solve-it-from-your-phone). You then open the node's own WireGuard address, not the main's. Each computer has its own switch.

What the request does meanwhile is the main's setting [**At a captcha**](#captchas-and-blocks): it waits there, waits and then moves, or moves at once. A message that Qwen may already have never moves.

### Which account and model answers

The accounts of other devices take part in the order of their [group](#groups), or of the requests in no group. Each way to get an answer is tried on every device before the next way. Requests to the API, `ask_qwen` and `qwen_agent` all go the same way. This is the whole order for Qwen4-max:

1. Qwen Code on the main, with Qwen4-max.
2. Qwen Code on the other devices, with Qwen4-max.
3. The web chat on the main, with Qwen4-max.
4. The web chat of the other accounts and devices, with Qwen4-max.
5. The web chat on the main again, with Qwen3.8-max. Only its first account that is on.
6. The web chat of the other accounts and devices, with Qwen3.8-max, in the order of the list.

**To get the whole order**, set these three. [**Moving at a limit**](#moving-at-a-limit) must be on too, as it is by default.

| Steps | Setting | Default |
|---|---|---|
| 1 and 2 | `QWEN_CODE_MODE=prefer`: *Qwen Code first* under *When to use it*, in the Qwen Code card of the **Overview** | off |
| 5 | *When Qwen4-max is used up everywhere, use Qwen3.8-max on this computer*, under **Adjust moving** | off |
| 6 | *Then try Qwen3.8-max on the other accounts and devices too*, below it (`QWEN_PROXY_ROTATE_BACKUP_DEVICES`) | on |

- **Steps 1 to 4 follow your list.** Accounts of other devices join it as the last ones. Move one up with the arrows, and it is asked earlier.
- **Step 5 also comes** when the conversation is on a device with a captcha or a block, your settings let the request move there, and the main is out of Qwen4-max.
- **Step 6 needs a backup model** (the switch of step 5, or a rule of your own) and a web account of another device in the list. Without one, nothing changes for the accounts of this computer: the backup model answers on one of them only.
- **Step 6 comes** when the main's own account is at its limit for Qwen3.8-max too, or at a limit for all its models. It also comes after a captcha or a block on the main, when no other account can answer with Qwen4-max and your settings let the request move. For a captcha that is `QWEN_PROXY_ROTATE_CAPTCHA`: `now` moves at once, `wait` after its wait, and with `never`, the default, the request waits for you. For a block it is `block` in `QWEN_PROXY_ROTATE_ON`, off by default. Other accounts that are at a limit for all their models, or that could not take the request before, are left out. When Qwen3.8-max was asked and fails in another way than at a limit, the request ends there.
- **With several backup models**, the main's own account tries all of them first. Then each other account in the list tries all of them.
- **With web search** (`search=true` in `ask_qwen`, or a model id with `-search`) the order starts at step 3. Qwen Code has no web search.
- A `code/<model>` request stays with the Qwen Code accounts.
- **With `QWEN_CODE_MODE=fallback`**, Qwen Code is not asked at a limit, only at a captcha or a block, or after two stalls. When your settings let the request move there, the order is: the web chat with Qwen4-max on all accounts, then Qwen Code on all, then the web chat with Qwen3.8-max ([more](#qwen-code)). It goes on to Qwen3.8-max also when the reply of Qwen Code stays empty.
- With **Least used first**, the accounts of other devices come after your own, because their use is not known here.
- A device that is offline, busy, too old or does not allow the account any more is skipped before anything is sent.
- A conversation that moved to the node goes on there, by [the same rules](#moving-at-a-limit) as between accounts of one computer.
- The switch adds the rule `qwen4-max=qwen3.8-max` to your [backup models](GUIDE.md#backup-models-and-refusals) and keeps your other rules. When a rule of your own already says what stands in for Qwen4-max, that one counts and the switch cannot be changed. The order above then has your models in place of Qwen3.8-max, and so has the name of the second switch. A backup model also answers when Qwen4-max fails in other ways: it is unavailable, there are too many requests, an error at Qwen, a refusal.
- When a device reports a limit, a captcha or a block, the message you get has Neura's own fixed words for it, not those of the device.

### MCP tools on two computers

**Tools of your own client stay in the client.** When your editor or agent sends its tools with a request, it runs them itself, whichever computer's Qwen answers. The node needs nothing for that. But an answer of the node then decides which of your tools are called, so [trust that device](#accounts-of-another-device) or keep your client asking before it runs one.

One kind of request with tools goes to no other device: its body has an `agent_id` of 32 hex characters (0-9, a-f), and Neura on this computer does not know that id as a tool run. `qwen_agent` sends such ids, and without knowing the run Neura cannot tell where its tools belong. An account here answers, or you get the ordinary error. If your client sends such an id, give it another form, for example `garden-7`, or send it only in the header `X-Agent-Id`. Requests without tools are not affected.

**Tools that Neura runs for Qwen** ([`qwen_agent`](GUIDE.md#let-qwen-use-tools)) run on the computer whose Qwen asked for them. A turn of such a run goes to the node only when Neura on this computer knows the run, and every tool that the run offers

- is there under the same server name and tool name, with the same input schema;
- is set to **Allow** and **Always allow** on the node. The main cannot approve anything there;
- belongs to a server that is ticked under **Run MCP tools**.

Else the node is skipped before anything is sent, and the answer of `qwen_agent` says why, for example `Flow Z13 (default) skipped: git__commit needs approval there`. [**Share**](LOCAL.md#copy-an-mcp-server) copies a server's configuration to the other computer, without its approvals. Name fewer `servers` in the call to offer fewer tools.

`qwen_agent` registers its runs with Neura by itself, when it runs on the same computer and uses the same config folder. A run that is not registered, for example of an older `qwen_agent` or of one that runs on another computer, uses no other device. Neura's log says so then: `Neura on this computer does not know the run`. So does the error, when no account here can answer.

> **The same tool does not mean the same files.** Neura compares names and input schemas. It cannot see that a repository, a folder or a running program differs between the two computers. Allow servers that change files or other data only on the computer that has the right copy.

A run can go on at the other computer when a limit is met between two steps, and come back later. Each time, before a tool runs there, Neura tells the model that the tools run elsewhere now. From then on each result names its computer, and the answer ends with a line such as `Tools ran on: Mac mini (2), Flow Z13 (3)`. A call that already ran on one computer is not run again unchanged on the other. Results of tools on the node go back to the main and into the chats of the Qwen accounts that continue the conversation.

**"Whether ... ran on Flow Z13 is unknown"** means that the connection was lost, the permission was revoked or the time ran out during that call. The tool may have done its work or not. Neura ends the run and does not repeat the call. Look on that computer, for example whether the commit is there, before you ask for it again.

### Limits of this version

- **A device has no backup model of its own.** It runs exactly the model that the main asks it for. Whether Qwen3.8-max is tried there is [decided on the main](#which-account-and-model-answers).
- **No retry after a refusal** for turns that run on the node (`QWEN_PROXY_REFUSAL_RETRIES` does not apply there): you get the refusal as it is.
- **When the connection drops** after the request left, you get an error, and the turn is not sent anywhere else, because Qwen may have it already. The rest of the reply is lost on the main. It may be in the node account's history at Qwen. When the device cannot be reached to begin with, the next account takes the turn.
- **4 turns at once per device**, for all its mains together. When more come, the next account takes them.
- **Adding, removing and renaming accounts**, their order and groups, projects and settings of the node stay at the node.
- **A project with files** does not go to the node ([more](#projects-and-chats-on-the-node)).
- What [never moves](#what-never-moves) does not go to another device either. Nor does a request with a file or picture given as a web link, or one larger than 32 MiB.
- You cannot name an account of another device in `X-Qwen-Account`. A reply from there names it as `node-...` and has no `conversation_id`.

## Text chat through another computer

This is an older, separate feature: a chat page of its own, in the last card of the Accounts page. The page shows it only when one of your computers shares such a chat already. [Linked accounts](#accounts-of-another-device) took its place; neither gives the other any permission. To chat from a Mac through a Flow Z13 that's already signed in, [pair the computers and share from the Z13](LOCAL.md#qwen-on-separate-computers). Don't add the Z13's login on the Mac. Use **Accounts** directly on each computer. Pairing alone leaves this sharing off, including for existing pairs.

- **On the host**, under **Share from this computer**, choose one enabled, signed-in browser account per trusted hub. The default browser account works too. Keep the chosen account's browser running for the hub to use it. If the account is missing, open its Chrome on the host, check the sign-in and choose **Refresh sharing**. **Switch account** replaces the previous choice. **Revoke** ends this text chat for that hub without unpairing it, and leaves what you allowed under **Computers that use my accounts** as it is.
- **On the hub**, use **Chat** beside the host under **Chat through another computer**, or **Chat → Qwen on device**. This opens a separate text conversation. It doesn't add an account to the hub's groups or change where ordinary requests go. This chat has no tools, Qwen Code, API key, group rotation or fallback to another account.

**Trust both computers.** Neura doesn't copy existing chat history, but the host and Qwen receive the full text of this dialog on every send. Anyone using the hub can spend the host account's quota. The hub can't browse the host's profile or old chats, and the login stays on the host. But Qwen's memory and personalization can reveal information in replies, and the conversation may stay in the host account's history.

## Groups

A group is a list of accounts, and the projects that use them. What a project sends goes only to accounts of its group, except when you [name an account yourself](#choosing-an-account).

On the Accounts page, **New group** and **Edit** set the accounts, their order and the projects. Letting an account take over puts it at the end of the default account's group, and makes that group when there is none.

In a terminal:

```sh
neura accounts group add office
neura accounts group use office work home work-code   # the first one is used first
neura accounts group projects office app site
neura accounts group add private
neura accounts group use private default
neura accounts group rest private                     # everything else
```

| Command | What it does |
|---|---|
| `accounts group list` | Every group with its accounts, in order, and its projects |
| `accounts group add NAME`, `accounts group remove NAME` | Accounts and chats stay. The projects of a removed group go to the `rest` group or the default account |
| `accounts group use NAME ACCOUNT...` | Sets the accounts and their order. `default` is both default logins, browser and Qwen Code |
| `accounts group drop ACCOUNT` | Takes an account out of its group |
| `accounts group projects NAME PROJECT...` | Sets the projects; none given clears them |
| `accounts group rest NAME` | The group also takes every project that is in no group, and requests without a project. `--off` ends that |

Rules:

- An account is in one group at most. So is a project.
- A browser account and its linked Qwen Code account are in the same group. So are the two default logins.
- A running server uses a change at the next request.

The Chrome of an account you switch off stays open until Neura stops.

**Which account answers.** The request's project is found as [always](GUIDE.md#qwen-projects) (`X-Qwen-Project`, `model@project`, the prompt, `QWEN_PROJECT`). The first enabled account of its group answers, on every endpoint: web requests by the first browser account, `code/<model>` and Qwen Code turns by the first Qwen Code account.

- A **disabled or removed** first account gives the next one. If all are disabled the answer is a 403, and with none left a 400.
- A first account that is **not signed in** is an error (401) that says so. The next one does not take over. With moving on, a Qwen Code account that is not logged in is passed over instead ([more](#qwen-code)).
- An account outside the group, the default one included, never answers instead of one in it. For the same reason requests get a 503 when `accounts.json` [may have groups that cannot be read](#if-accountsjson-is-damaged).
- A request with a Qwen API key of its own is in no group.
- `X-Qwen-Group: NAME` picks a group for a request whose project is in none. For a project of another group it is a 409.
- A client that may not choose an account gets the default account if the project's group has it. Else, and for any `X-Qwen-Group`, it gets a 403 that does not say which groups there are.

**A project that already has chats** on an account outside its new group keeps them there: nothing is moved, copied or deleted. The command and the server's log say how many. The next turn of such a conversation starts a new chat in the group, with the history your client sends, so that history then also goes to the group's account. A request with the old `conversation_id` still goes on in the old chat.

## Choosing an account

Send its id or label in a header:

```sh
curl http://127.0.0.1:8090/v1/chat/completions -H "X-Qwen-Account: work" \
  -H "Content-Type: application/json" -d '{"messages": [{"role": "user", "content": "hi"}]}'
```

- Only a client on this computer or a [trusted WireGuard peer](GUIDE.md#wireguard) may send it (else 403).
- **Two explicit choices win over the group:** `X-Qwen-Account`, and the `conversation_id` of a chat on another account. That request goes to that account, with what it sends, even when its project belongs to a group without it. Leave both out to stay in the group. With both `X-Qwen-Account` and `X-Qwen-Group`, the account must be in that group (else 409).
- An unknown account is a 400, a disabled one a 403, a wrong login a 409, a signed-out one a 401, one whose login Qwen does not say a 503. The default account never answers instead.
- A request with a Qwen API key of its own cannot name an account (409). `QWEN_API_KEY` belongs to the default account.
- A `conversation_id` stays on the account its chat was made on, with or without the header.
- `code/<model>` uses the Qwen Code account, or the one linked to the browser account you name.

## Moving at a limit

**On by default** for a group with a second enabled account, and for the [accounts of another device](#accounts-of-another-device) that you use. The next account takes the turn with the same model and the whole history your client sent. Without either nothing changes.

**To switch it off:** *Move at a limit* in the dashboard's Settings, or `neura config set QWEN_PROXY_ROTATE 0`, then a restart. `neura config unset QWEN_PROXY_ROTATE` brings the default back. The switch *Moving at a limit* on the Accounts page works at once; the [other controls](#adjust-moving) are below it.

| Event | What the proxy does, with moving on | Setting | Default |
|---|---|---|---|
| Chat limit of the account | Moves the turn | `chat_limit` in `QWEN_PROXY_ROTATE_ON` | moves |
| One model's limit | Moves the turn, same model. When every account is out of it, a [backup model](GUIDE.md#backup-models-and-refusals), if you set one, answers once, in the conversation's old chat. With web accounts of another device in the list it answers on the first account of this computer, [then on the others](#which-account-and-model-answers) | `model_limit` in `QWEN_PROXY_ROTATE_ON` | moves |
| Daily upload limit | Moves only when the turn would fail: a new PDF, Office file or image. Text goes into the prompt, as without a group | `upload_limit` in `QWEN_PROXY_ROTATE_ON` | moves |
| Qwen Code weekly limit used up (402) | Moves to the next Qwen Code account | `code_quota` in `QWEN_PROXY_ROTATE_ON` | moves |
| Qwen Code rate limit (429) | Error, or the web route, as without a group. Moves only if you add it | `code_rate` in `QWEN_PROXY_ROTATE_ON` | stays |
| Qwen Code's reserve reached, or weekly % not known | Turns that you did not ask for with a `code/` id move. A `code/` id may use the reserve, and so may [one summary](#what-is-kept) for a conversation that leaves | `QWEN_PROXY_ROTATE_RESERVE`, `QWEN_CODE_RESERVE` | `1`, `20` |
| Conversation too long for where it would go | Goes on there with a summary. [More](#what-is-kept) | `QWEN_PROXY_HANDOFF` | `auto`: on for a turn that can move |
| Every account of the group is out | One error with the time the first account is back (`Retry-After`): a 429 when at least one of them is at a limit, also when the others are blocked; a 503 when none is. A captcha that nobody solved on the conversation's own web account is told as a captcha (503) while Qwen Code is not at a limit too | | |
| Captcha that needs you | The request waits for you, as without a group. It moves only if you choose that. [More](#captchas-and-blocks) | `QWEN_PROXY_ROTATE_CAPTCHA` | `never` |
| Hard block (Qwen refuses this Chrome for a while) | Error, as without a group. Moves only if you add it. [More](#captchas-and-blocks) | `block` in `QWEN_PROXY_ROTATE_ON` | stays |
| Plain rate limit, stall, other Qwen error | No move. Retries and backup models work as without a group | | |

- **The next account's Chrome is started when it does not run**, once for all turns that need it, and never for a turn that could not go there anyway (limited, disabled, too long, a project it cannot carry) or for an account that is known to be signed out. A turn waits for it 60 seconds at most. A slower start goes on, and a later turn uses it. A start that failed is tried again after a minute.
- **Nobody is signed in there:** the turn does not go there, not even as a guest. **Sign in** on the Accounts page (or `neura accounts login ID`) opens its Chrome: sign in and leave it open. With `QWEN_PROXY_AUTO_LOGIN=google` the proxy tries that first.
- **Many turns at once:** one of them goes to the next account first. The others wait for its first word (60 seconds at most), so an account that is limited too costs one message, not ten.
- **All waits of a request share one limit:** 240 seconds for an answer in one piece, 420 for a stream, of which at most 180 for you at a captcha; 60 are always kept for the move that may follow. The time Qwen takes to answer is not counted. When it is over, only an account that needs no waiting can still take the request; else it ends with the limit it met, and the message says for each account what kept it.
- **Only before anything of the reply reached your client**, reasoning and tool calls included. A limit in the middle of a reply is an error as before, and the next turn moves. A stream that so far sent only `: keep-alive` can still move, so its first chunk (the role) comes together with the reply.
- **The conversation stays on its new account** while the proxy runs, until 2 hours pass without a turn. Then it starts at the group's first account again. After a restart too: it starts on the first account, in a new chat with its whole history. The old chat stays in the old account.
- **An account that fails before the message is sent** (a new chat cannot be made, say) is passed over.
- **Least used first** (`QWEN_PROXY_ROTATE_ORDER=least_used`): a new conversation starts on the account that took the fewest messages for the same model in the last 24 hours, or since its last limit when that is over; on Qwen Code, for any model in 7 days. Refused ones do not count. Equal accounts stay in your order. The account must be ready: its Chrome runs, it is signed in, the project has the same files, the text fits. Else the next one is tried, and the group's first account is the last resort. None is started for the order alone. A conversation that exists ignores the order.
- **Going back** (`QWEN_PROXY_ROTATE_RETURN=1`): a conversation that moved returns to the group's first account with your next message, once no limit of that account is known any more and its Chrome runs. A limit without a reset time counts until another turn was answered there. Order and return work only while turns may move at all.
- **Changing a group counts at once:** an account you take out of the group or switch off while a request is under way is sent nothing more of it: no message, no question about its project, no request for a summary. When it is the account the request is on, the request ends with 403 `account_disabled`, which says what changed; asking again goes to the next account. When the request had left it already, it goes on with what was read of the project before; if nothing was, it stays with its limit error.
- **At most 8 messages are sent to the web chat per request**, over all accounts and with the summaries. One case can add 2, so 10 at the very most: a conversation leaves Qwen Code, and the web chat of that same account [writes the summary](#what-is-kept). When the next account got the message and fails with something that is no limit, you get that error: asking again can work.

### Adjust moving

The card **Adjust moving** on the Accounts page has the settings for it. Each change is saved at once. The card is there once you have a second account, here or on a linked computer.

| Control | What it sets |
|---|---|
| Switches *Chat limit*, *Model limit*, *Upload limit*, *Weekly Qwen Code limit*, *Qwen Code rate limit*, *Block by Qwen* | Which limits move a turn: `QWEN_PROXY_ROTATE_ON` |
| Switch *Qwen Code reserve* | `QWEN_PROXY_ROTATE_RESERVE` |
| *Wait for you*, *Wait, then move*, *Move at once* | At a captcha: `QWEN_PROXY_ROTATE_CAPTCHA` (`never`, `wait`, `now`) |
| Slider *Wait at a captcha before moving*, 30 to 180 seconds | `QWEN_PROXY_ROTATE_CAPTCHA_WAIT`. Only used with *Wait, then move* |
| Slider *Weekly Qwen Code reserve*, 0 to 100% | `QWEN_CODE_RESERVE`: at or below this part of the weekly Agent limit, turns without a `code/` id go elsewhere |
| *Your order*, *Least used first* | `QWEN_PROXY_ROTATE_ORDER` |
| Switch *Go back to the first account once it works again* | `QWEN_PROXY_ROTATE_RETURN` |
| Switch *When Qwen4-max is used up everywhere, use Qwen3.8-max on this computer* | The rule `qwen4-max=qwen3.8-max` in `QWEN_PROXY_FALLBACK_MODELS` |
| Switch *Then try Qwen3.8-max on the other accounts and devices too* | `QWEN_PROXY_ROTATE_BACKUP_DEVICES`. With a backup rule of your own it names your models. Can be changed only while Qwen4-max has a backup model that answers at a limit, and a web account of another device is used here |

**Why there is no slider for the chat limit:** Qwen reports how much of the weekly Agent limit is left, but nothing about chat use. Neura only has an estimate from the messages it sent itself. That is a wide range at best and often not known at all, so a slider would move turns too early or never. The page shows the estimate, but nothing follows from it.

### Qwen Code

- A limit that is already known costs no request: the account is passed over until the limit should be over.
- **An account that cannot be used is passed over**, the first one too: not logged in, signed in with another Qwen login than its own, or **not verified**, because Qwen did not say whose login it is. The log says so once.
- Once the first event of a stream went out, nothing moves. A reply that is not streamed can still move when it breaks off at a limit.
- **The conversation stays on its new account** as on the web, which also keeps its prompt cache. With `QWEN_PROXY_ROTATE_RETURN=1` it goes back to the group's first Qwen Code account with your next message once that one's limit is over, but never between a tool call and its result.
- **When every Qwen Code account is out**, `code/<model>` gets one 429 with the time the first is back. With `QWEN_CODE_MODE=prefer` or `fallback` other turns go on to the web accounts of the group, which move by themselves. When those are at a limit too, `Retry-After` is the earliest time of both.
- **`QWEN_CODE_MODE=fallback`** uses Qwen Code only while the conversation's own web account has a captcha or a block. With several web accounts that means: the other ones cannot take the turn either, because the settings do not let it move at a captcha or block, or because each has something in the way too. The web chats of [other devices](#accounts-of-another-device) count as well: when the settings let the request move, a device's free web chat takes it before Qwen Code does. When that device refuses the request before it went to Qwen, the request does not end: Qwen Code is asked next, on all accounts of the list, and then the backup model in the web chat. It is the same when the conversation is on a device with a captcha or a block and this computer is out of Qwen4-max: Qwen Code comes before the backup model. What Qwen may already have is not sent again. With the default settings nothing moves at a captcha or block, so Qwen Code takes it. A request that [stalled twice](GUIDE.md#when-qwen-stalls) goes to Qwen Code either way.
- **The project's instruction** is read once, from the group's first web account, and every Qwen Code account gets the same one, also one without a linked browser account. While that web account has a captcha or a block, or was switched off, the instruction it was read with last is used. Without one the turn goes without it, and the log and the dashboard's row say so. Project files are not carried, as always.
- A failure that is no limit (a 5xx, a refused request) does not move: `code/` gets the error, other turns go to the web.
- Qwen Code turns are not paced and are not among the 8 messages, nor is a summary it writes. A request asks each account once at most.
- A request that has waited 4 minutes (streamed: 7) asks no further account. Neither the time Qwen Code takes to answer nor what it had the request for is taken from the web accounts' time.
- An account that is taken out of the group or disabled while a turn waits gets nothing any more.
- A conversation that was on Qwen Code so far goes to the web with its whole history, or [with a summary](#what-is-kept) when that is too long for the first web account. Its own Qwen Code account writes it from the reserve, or the web chat of that account does. When there can be none, nothing is sent there: the answer is the limit of the account that is back first, or, when no time is known, a 400 that says it is too long.

**A group with one usable Qwen Code account** has nowhere to move a Qwen Code turn: it runs as without a group, login problems included. These still follow the group:

- With two or more web accounts, `fallback` looks at those, not at the linked one.
- With two or more web accounts, a conversation that Qwen Code cannot take now is measured, with its project's instruction, before it goes to the first of them, as in the last point above. Without a summary (`QWEN_PROXY_HANDOFF=off`) one that is too long gets the 429, where without a group it would be sent all the same. When all web accounts are at their limits, `Retry-After` counts the Qwen Code account too.
- In a group without any browser account, a `prefer` turn gets the 429 with the time Qwen Code is back, also with `QWEN_PROXY_ROTATE=0`.

### Captchas and blocks

**Off by default:** with `QWEN_PROXY_ROTATE_CAPTCHA=never` a request waits for you at a captcha, as it always did.

- **`wait`** (the one to pick): requests behind the same captcha share one wait, up to 3 minutes, or as set in `QWEN_PROXY_ROTATE_CAPTCHA_WAIT` (30 to 180 seconds), from when it appeared. If you solve it in time they go on in their chats. If not they move, and later requests move at once until it is solved.
- **`now`**: requests move at once.
- **A person solves every captcha**, at the computer where it appears or, if you switch that on there, [from a phone](GUIDE.md#solve-it-from-your-phone). It stays open in its account's Chrome, and `/health` and the dashboard show it until it is solved, also after the 3 minutes. The alert on your phone opens that account's page. For the same captcha it goes out once in 3 minutes, however often clients ask again; one that did not get through is sent again. The sound stops after the 3 minutes.
- **Nobody else can take a later request** (the other account is at its limit, say): it waits for you at that captcha, 3 minutes whatever the setting, and you are led there again: its window comes forward, the sound goes on while somebody waits, and one more alert goes to your phone, for all requests that wait together. When clients give up and come back, the sound goes on again; the window and the alert come again after another 3 minutes, and the window also when another account's came forward meanwhile.
- If two accounts need you, the second window comes to the front once the first is done or its 3 minutes are over; a click on the dashboard brings either one at once.
- With no other account to go to, a request waits for you in both settings. So does one that may not move (`X-Qwen-Account`, a group with one account, no group); its captcha is no longer shown once it gave up.
- **A message that Qwen may already have does not move**, or it could be answered twice. That is so when a captcha comes up while Qwen has the message but has not begun to answer. The request waits for you as before; when it fails and your client asks again, that one moves.
- **`block`** in `QWEN_PROXY_ROTATE_ON` moves requests away from an account that Qwen has blocked for a while.
- **Two accounts within 10 minutes:** if a second account meets a captcha or a block too, it is probably your computer or its network. Then no request moves because of one for 10 minutes, on any account. The log, `/health` (`rotation.breaker`) and the error say so. Limits still move. A captcha that you solved does not count. One that only went away because you [reloaded the page from your phone](GUIDE.md#solve-it-from-your-phone) does. Each running proxy counts for itself and only until it stops.
- A project goes along only if the proxy has read its instruction and file list before the captcha. With these settings on it does so at the project's first request and every 10 minutes.

## What never moves

- A request that names an account (`X-Qwen-Account`).
- The [text chat through another computer](#text-chat-through-another-computer).
- A request with a `conversation_id` or `parent_id`, or Qwen `files` ids. They belong to one login.
- A request with its own Qwen API key.
- A request in no group, unless you use [accounts of another device](#accounts-of-another-device) for those.
- A request from a client that may not choose an account.
- Images, video, speech and `/v1/completions`.
- Chat types other than plain chat and search.
- A reply that has already started.
- With `QWEN_PROJECT_ID` set, nothing moves: the id belongs to one login. Use project names.

## What is kept

**When a conversation moves**, the next account gets a new Qwen chat with:

- the whole history your client sent, with the same model, tools and thinking mode;
- the files you sent, uploaded again. If one cannot be, the turn does not go there;
- the project, found by name or created with the same instruction. A project there with no instruction gets yours. One with another instruction stays as you set it up, and your instruction goes along as system text, once per chat. On another device it is always [a separate project](#projects-and-chats-on-the-node).

Not kept: the old Qwen chat itself (it stays in the old account), that account's memory and settings, and Qwen Code's prompt cache.

**Project files are not copied.** Every file must already be in the other account's project, with the same name and size. If one is missing, or the files cannot be read, the turn does not go there: Qwen would answer without them. The log says so once.

**A conversation that is too long** for where it would go is carried on there with a summary (`QWEN_PROXY_HANDOFF`: `auto`, the default, does it for turns that have another account to go to). The new chat gets the system text, your first task and your open question as you wrote them, a summary of the earlier part, and the latest messages word for word with their tool calls and results. Files of the summarized part are attached again.

- The whole history goes whenever a chat there can hold it.
- When only the model is limited, another model of the old account writes the summary in the old chat, which still holds everything: with qwen4-max used up, qwen3.8-max summarizes and qwen4-max of the next account goes on. Only the model you asked for, your backup models and qwen3.8-max are asked.
- **From Qwen Code at its reserve:** the Qwen Code account the conversation was on writes it, as it can still take the whole history. **This is one message from the reserve**, and the log says so. It is sent once each time a conversation leaves Qwen Code, also when no usable summary comes of it or several requests of it run at once, and only while the weekly % is known, above 0 and at or below `QWEN_CODE_RESERVE`. An account that is used up, rate limited, signed out, switched off or out of the group is not asked, nor one of another device. A `code/` id at the reserve gets no more than this one message for a summary either.
- **From Qwen Code that is used up**, or when that message gave no summary: the web chat of the same account writes it (the linked browser account, or the default one for the default Qwen Code login), with the model you asked for, then with qwen3.8-max. It must be on and in the same group. Its Chrome must be running and signed in, without a known limit, captcha or block. Nothing is started for this.
- When nobody of those can, the next account writes it itself, from pieces that each fit it. So it is when the whole old web account is limited. Each piece is a chat of its own, titled "Handoff summary 1 of 2"; **these chats stay in the history of the account that wrote it**, also for the web chat above.
- **To another Qwen Code account** the whole history goes: it takes as much as the first one, about twice what a web chat is sent. Only when Qwen Code says that the history is too long, as it can be after a long web chat, and you asked for a `code/` id or no web chat can take the turn as it is, it gets a summary too: from the old web chat, else written by itself. A web chat that holds the conversation simply goes on. A streamed client gets `: keep-alive` comments once that takes more than 5 seconds, for up to 3 minutes; its headers then do not name the account, and an error comes inside the stream. What ends sooner has its usual status. **Without `stream` the wait ends after 45 seconds**, and you get what you would get without a summary. Together with the 4 minutes such a request may wait, that stays below the 5 minutes of `ask_qwen` and `qwen_agent`, and alone below the 60 seconds after which many MCP clients give up. The Qwen Code account of another device gets one that was written here, or none. In a group with one Qwen Code account and nothing else there is no summary: you get the error of Qwen Code.
- A conversation that has a summary already takes that one along, and nothing is asked. The next turns go on in the new chat without another one.
- **A summary that [another device](#accounts-of-another-device) wrote** is used for that device only. An account here or a third device gets a new one, or is passed over as too long when there can be none. A summary written on this computer may also go to another device.
- **A summary that was begun for Qwen Code, from its reserve or in the web chat of its account goes on** (3 minutes at most) when your client leaves. The next try of the same request uses it, or waits for it, instead of asking again. One in the conversation's old web chat stops as soon as you go on in that chat and nobody waits for it.
- Summaries take at most half of the messages the request has left, and at most 3 minutes. Qwen Code from its reserve and the web chat of the same account take nothing of that from the next account: they have a time of their own (90 seconds together, 45 without `stream`; after one that took too long no other is asked), and that web chat gets at most 2 messages, which are not among the 8. They are paced as all messages there, and a captcha, block or limit ends them at once. When it would need more than 2 pieces, it is sent nothing. While an account here could still take the request, a summary that another device writes does not use up that share. It has its own: the messages left beside that half and the two answers that may follow, and at most half of the time left, never more than 3 minutes.
- A reply in which the model refuses to write one is not used. One that lists five or more files, numbers or settings, spread over at least three lines, still passes for a summary. A real summary that opens with something its writer "cannot" do and has its facts on fewer lines is taken for a refusal.
- Without a usable summary the turn does not move: you get the limit error.
- When a captcha appears while a summary is written, that account is asked nothing more for this request: the next account writes it, or you get the captcha error (503) if no other can.
- A conversation that comes back from Qwen Code to the web account it was on before, or to the group's only web account, gets a summary when the model is known to take less. Without a usable one, or when nobody says how much the model takes (qwen3.8-flash, say), the whole history is sent there. With one account of each kind it always is.
- Kept summaries are in memory, and so is which Qwen Code account a conversation was on. After a restart, or 2 hours without a turn, the conversation starts at the group's first account again, with a new summary if that one cannot take the whole.

`QWEN_PROXY_HANDOFF=off` turns this off. Set to `summarize` it also works without a second account, for a [backup model](GUIDE.md#backup-models-and-refusals) with a smaller context window. It needs [chat reuse](GUIDE.md#chat-reuse).

## How to see it

- **Dashboard** (`/ui`): the *Accounts* page shows every account with its state and limits, the groups and the latest moves. The details of a request name its account, and *Moved* says from which account to which, and why. Filter for "moved".
- **`/health`**: `accounts`, and `rotation` when moving is on and a group has a second enabled account. `rotation` also says what goes on now: Chromes being started, captchas that wait, the 10 minutes after two of them. Only for this computer and trusted WireGuard peers. For anybody else the dashboard leaves the added accounts out everywhere, shows of an error only its code, and does not show the log once accounts were added: a line can name one.
- **The reply**: the `X-Qwen-Account` header and the `qwen_account` field name the account by id when a group was used. In a stream the header names the account at the start, the last chunk the one that answered. A reply of Qwen Code has the header only.
- **Log**: one line at the start that names the groups in which turns move, and one line per move.
- **Terminal**: `neura accounts list`; `neura usage history`, where the send that moved is a `move` and one that asked for a summary a `summary`.

A move is listed when the turn goes out to the other account. One that was only looked at is none; one whose Qwen Code login the gateway then refuses is. Emails and tokens are never shown.

## Problems and fixes

| What you see | Fix |
|---|---|
| Nothing moves | Check: `QWEN_PROXY_ROTATE` is not `0` (`neura config list`). If you did not set that yourself, the first version of the [live test](LIVE_TEST.md) left it so: `neura config unset QWEN_PROXY_ROTATE`, then restart. The group has a second enabled account; the request's project is in that group (or the group is `rest`); the request is not in [What never moves](#what-never-moves); the other account is signed in; its project has the same files |
| 401 `account_not_signed_in` | Nobody is signed in there, or Qwen says that the sign-in is no longer valid. **Sign in** on the Accounts page, or `neura accounts login ID`; leave the window open. It also says so while somebody is signing in there |
| 503 `account_login_unchecked` | Qwen could not be asked whose login it is, or gave no usable answer; the message has the HTTP status. Your sign-in may be fine: try again. If the log says the same of the default account, the check itself fails: update Neura |
| 409 `account_wrong_login` | The Chrome or Code login is another Qwen login than the account's. Sign in with the right one, or remove the account and add it again |
| A `--link`ed pair is refused | The two logins differ. The one seen second is refused: remove the wrong one and add it again |
| 403 `account_disabled` | Switch it on on the Accounts page, or `neura accounts enable ID` |
| 400 `unknown_account`, `unknown_group` | Look at the names on the Accounts page, or `accounts list` and `accounts group list` |
| 400 `account_error` | The message says what does not fit, for example a conversation that is too long for every account |
| 409 `account_conflict` | The request mixes things of two accounts or groups (a chat, project, API key). Drop one |
| 403 `account_forbidden` | Only this computer and trusted WireGuard peers may choose an account or group |
| 503 `accounts_unreadable` | See [If `accounts.json` is damaged](#if-accountsjson-is-damaged) |
| Qwen Code account is "unverified" | **Sign in** on it, or `neura accounts login ID`. Until Qwen says whose login it is, `code/<model>` works, but the linked account's weekly limit and project instructions are not used, and turns that can move pass the account over |
| "project ... lacks its files on account ..." in the log | Add the same files to that project on the other account |
| A disabled account's Chrome is still open, or that of one removed with the command | It gets no more requests. Quit that Chrome yourself. **Remove** on the page closes it |
| "Another program uses port ..." when you sign in | Something else on that computer took the account's port. Close it, or remove the account and add it again: it gets a free port |
| "Chrome closed again at once" when you sign in | Another Chrome has the account's profile open, without the door that Neura uses. Quit it and click **Sign in** again |
| Chrome opened behind other windows | Click **Sign in** again: it only brings the window to the front |

With accounts of another device:

| What you see | Fix |
|---|---|
| No other computer is found, or "Nothing answered at ..." | On that device: start Neura, update it, connect WireGuard, and let port 47873 in ([firewall](GUIDE.md#wireguard)). Or link [with a code](#link-a-mac-and-a-flow-z13) |
| "Neura does not know your WireGuard network yet" | Set the address of this computer under **Settings → WireGuard address**, or use a code |
| "Waiting for ...: choose Allow there" | Open the dashboard on that device itself and answer there. A request waits for an hour |
| The two numbers differ | Choose **No** here and **Don't allow** there, then link again |
| "... no longer lets this computer use this account" | Choose **Ask again**, and **Allow** on that device |
| "Update Neura on ..." | Update Neura on both computers and restart it |
| "... does not answer" | Check that the device is awake, that Neura runs there and that both are on the same network |
| "... does not know this computer any more" | The dashboard is switched off there, or the pairing was removed there. Look on that device whether the Neura dashboard opens. If not, set `QWEN_PROXY_UI` to `1` there and restart Neura. If it opens, choose **Ask again** here, or **Remove** and link it anew |
| "Its login has changed", so it is not allowed now | Another login is signed in there. **Change**, and tick the account again if that is right |
| An error that says Qwen may have the message already | The connection was lost. Look in the account's chats before you send it again |

## Undoing it

On the dashboard:

1. Stop moving: switch off *Move at a limit* in Settings. Groups still decide which account answers.
2. Drop the groups: **Delete** on each, on the Accounts page.
3. Remove an added account: **Remove** on it. You choose whether its Chrome profile (or its Qwen Code login, which is then also ended at Qwen) is deleted and its chats leave the list here. Its Chrome is closed first. With the last added account its groups go too, except when one of them still does something: a group without the default account keeps its projects off it, and a group without a project is there for requests that name it. While the account answers a request it is not removed: wait, or stop the program that asks.

In a terminal:

1. `neura config set QWEN_PROXY_ROTATE 0`, then restart.
2. `neura accounts group remove NAME` for each group.
3. Close the account's Chrome, then:

   ```sh
   neura accounts remove spare --delete-profile --forget-chats
   neura accounts remove spare-code --delete-credentials
   ```

   `remove` forgets the account, takes it out of its group and says what it leaves. `--delete-profile`, `--delete-credentials` (also revokes the login) and `--forget-chats` delete more. Only the folder or file that Neura made for this account is ever deleted. With a path of your own nothing is removed, and you are told why.

Removing does not delete anything at Qwen. Chats, and projects that a move created, stay in that account. To delete its chats there, do it before you remove it (dashboard, **Qwen chats**, choose the account); after that only on chat.qwen.ai. The same applies if Neura didn't confirm the original login when it created a chat. **Forget** removes the record here, not the chat at Qwen. The record of sends (`sends.db`) keeps its rows for that account.

## Technical details

### Per account

Each account has its own Chrome (started at its sign-in or first request; when the proxy ends, it closes the ones it started), limits, captchas and blocks, automatic log-in, model list, projects, chat reuse, sending pace, and its own record of refused Qwen Code cache markers. A captcha or limit on one does not stop another. Neura [simulates mouse movement](GUIDE.md#running-unattended) in the Qwen tab of each account it uses, on by default (`QWEN_PROXY_ACTIVITY=0` switches it off for all).

`QWEN_PROXY_MAX_CONCURRENT`, `QWEN_PROXY_MIN_INTERVAL`, `QWEN_PROXY_NEWCHAT_JITTER` and `QWEN_PROXY_MAX_PER_MINUTE` count per account. `QWEN_PROXY_ACCOUNT_GAP` (0.5 s) is the least time between web chats of two different accounts.

### On a Mac

- macOS may ask whether Neura or your terminal may control **System Events**. Allow or refuse it: it is only the second way to bring an account's Chrome to the front, for when macOS ignored the first. You can change it in **System Settings > Privacy & Security > Automation**.
- **Qwen Code login:** the approval page opens only in the Chrome of the linked browser account, or for the default login in the default one. If that Chrome is not running, or the account has no link, nothing opens: macOS would hand the link to any running Chrome, and the login signed in there would approve it. Open the printed link where you are signed in as that account, or in a private window.
- macOS can slow down a Chrome whose window is covered (App Nap), and Neura does not switch that off. If replies stall, keep that window partly visible.
- Bringing the right Chrome to the front has so far been tested only against stand-ins for macOS.

### Not per account yet

- The dashboard's Accounts page, the estimate in its Usage dialog, the captcha banner, the verification page, the request details and the Qwen chats tab cover every account. The rest of the dashboard, `neura usage` (except `usage history`), `doctor` and the command `neura chats` work on the default account only.
- `QWEN_PROXY_AUTO_LOGIN=password` is for the default account. `google` works for all.
- `QWEN_PROJECT_ID` names a project of one login. In a group whose first account is another login it is a 400.
- With `QWEN_PROXY_ROTATE=0`, or with one browser account in the group, `QWEN_CODE_MODE=fallback` looks at the captcha of the browser account linked to the Qwen Code account, not at the group's first browser account.
- Qwen file objects that a client sends itself (`files`) are not traced to the account they were uploaded with.
- The refusal and backup-model counters are shared.
- A Qwen Code login is compared with the other added accounts, not with the default Qwen Code login.

### Changes by hand

- A changed port or profile needs a restart (these can only be changed by editing the file), as does a changed credentials path.
- `accounts login` makes no new credentials file at a relative path other than the account's own. Use `--credentials PATH` for one of your own.
- Two changes at once, by commands or the page, wait for each other, up to 10 seconds.
- A Qwen Code login is checked at the login, and again at the server's first use.
- `QWEN_BROWSER_HEADLESS=1`: a sign-in needs a window, so the Chrome is opened with one, or closed and opened again when it runs without. It keeps the window until the next restart.
- An older Neura refuses an `accounts.json` with groups and turns the added accounts off.

### Where things are

Everything is in the config folder (`~/.neura`, or the folder of `QWEN_PROXY_CONFIG`):

| Path | Content |
|---|---|
| `accounts.json` | Ids, labels, ports, paths and groups. No password, token or email |
| `accounts/<id>/browser-profile` | The Chrome profile, **signed in to Qwen** |
| `accounts/<id>/credentials.json` | A Qwen Code login |
| `accounts/<id>/login.json` | A fingerprint of which login the account is |
| `local-pairing/nodes.json` | The accounts of other devices that are used here. No login |
| `local-pairing/nodes-page.json` | Those that are switched off or removed, their names here, links that wait, blocked computers and your WireGuard network. No login or token |
| `local-pairing/node-grants.json` | What other computers may use here, with a fingerprint of each login. No email or token |
| `local-pairing/node-projects.json` | Which projects this computer made for other computers. Ids only, no names |
| `chats.json` | The chats of all accounts, each with its account's id |
| `sends.db` | [What was sent and which limits were met](GUIDE.md#what-neura-sent), each row with its account's id |

If `nodes.json`, `nodes-page.json` or `node-grants.json` cannot be read, the page says so and what it stands for is off: nothing is sent to other devices, or no other computer has access here. If `node-projects.json` cannot be read, requests of other computers that belong to a project are refused, and only the log says so. Remove the file to begin again; for `node-projects.json` that means new projects.

Each path must be the account's own: one that is, holds or lies in another account's folder is refused, and so is anything else in `accounts/` (a removed account's folder too: move it out to use it again).

### If `accounts.json` is damaged

The added accounts are refused with the reason. The default account goes on only when the file surely has no [groups](#groups), for example when just one account in it is wrong. Otherwise requests that name no account get a 503 (`accounts_unreadable`) that names the file and the problem, **also when you never made a group**: the file does not parse or is empty, is not an object with `"version": 1`, has a field twice, has a field that looks like a misspelt one (`Groups`, `group`), or has groups with a mistake in them.

- Fix the file, or delete it to go on without added accounts. No file means no accounts.
- While a command is just replacing the file, Windows can refuse to open it for a moment: a request then waits up to 0.7 s before it gets the 503.
- While the server runs it remembers that the file had groups: if it disappears, requests get the 503 until it is back or you restart. After a restart a missing file counts as no accounts.
- Other fields Neura does not know are kept as they are.
