# ![Neura — Centralized Intelligence Network](brand/banner.png)

Neura gives your apps one OpenAI-compatible chat API for models on your computer, a paired device or Qwen. Switch models without changing your client’s base URL.

[Quick start](#quick-start) · [User guide](docs/GUIDE.md) · [API examples](docs/PROVIDERS.md) · [Migrate from qwen-proxy](docs/MIGRATION.md)

![Neura dashboard showing a Mac and a Flow Z13 with device status and activity graphs](.github/readme/devices.svg)

*Illustration with sample readings. Open the dashboard to see your devices and their current status.*

## Quick start

For a fresh install, use **Python 3.10+** and **Git**. If you already use `qwen-proxy`, [migrate first](docs/MIGRATION.md). Neura still uses `qwen-proxy` as its package name.

### macOS or Linux

```sh
python3 -m venv "$HOME/neura-venv"
. "$HOME/neura-venv/bin/activate"
python -m pip install "qwen-proxy[mcp,tray] @ git+https://github.com/get2work/neura.git"
neura --version
```

### Windows (PowerShell)

```powershell
py -m venv "$HOME\neura-venv"
& "$HOME\neura-venv\Scripts\python.exe" -m pip install "qwen-proxy[mcp,tray] @ git+https://github.com/get2work/neura.git"
& "$HOME\neura-venv\Scripts\neura.exe" --version
```

If PowerShell blocked activation, resume at the `python.exe` line. You don’t need to activate the environment, run as administrator or change `PATH` or the execution policy. In every PowerShell session, replace the `neura` command in examples with `& "$HOME\neura-venv\Scripts\neura.exe"`.

### Start Neura

In the same terminal, choose where to run your first chat:

- **Local model:** No Qwen account needed. To skip browser startup, run `export NEURA_BROWSER=0` on macOS or Linux, or `$env:NEURA_BROWSER = "0"` in PowerShell. This doesn’t block network access.
- **Qwen web:** Run `neura warmup` (PowerShell: `& "$HOME\neura-venv\Scripts\neura.exe" warmup`). Sign in at chat.qwen.ai in the indicated Chrome or Chromium-based browser and leave it open.

Start the server with `neura` on macOS or Linux, or in PowerShell:

```powershell
& "$HOME\neura-venv\Scripts\neura.exe"
```

Open the [dashboard](http://127.0.0.1:8090/ui) at the port printed in your terminal. For local chat, open **Local models** to [start or connect an engine](docs/GUIDE.md#local-models). Then choose a model in **Chat** and send a message.

Prefer the [desktop app](docs/desktop.md)? Stop the server with `Ctrl+C`. On Windows, run `& "$HOME\neura-venv\Scripts\neura.exe" tray install`, then open **Neura** from the Start menu. On macOS, follow the linked steps.

## Connect a client

![An app sends a request to Neura, which routes it to a local model, a paired private device or Qwen](.github/readme/workflow.svg)

| Client setting | Default setup |
| --- | --- |
| Base URL | `http://127.0.0.1:8090/v1` |
| API key | `neura` if required by your client (placeholder only) |
| Model | Copy an ID from `GET /v1/models`, including the `local/` prefix for local models. |

Neura listens only on this computer by default. Local requests never fall back to Qwen. Choosing a Qwen model sends your request to Qwen.

[Pair devices](docs/LOCAL.md#pair-in-the-app) · [Connect over MCP](docs/GUIDE.md#use-qwen-from-other-agents) · [Run live checks](docs/LIVE_TEST.md) · [Troubleshooting](docs/GUIDE.md#troubleshooting)

---

Neura is independent of Qwen. Review the [security model](docs/GUIDE.md#security) and [disclaimer](docs/GUIDE.md#disclaimer) before connecting an account or sharing access.

[MIT license](LICENSE)
