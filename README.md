# ![Neura — Centralized Intelligence Network](brand/banner.png)

**Neura** connects your apps to models on your computer, a paired device or Qwen online. Switch models in one dashboard or through one OpenAI-compatible chat API.

[Quick start](#quick-start) · [Connect a client](#connect-a-client) · [Visual tour](#visual-tour) · [User guide](docs/GUIDE.md)

![Neura Devices showing the status of a Mac mini and a Flow Z13, with host CPU, GPU and memory graphs](.github/readme/devices.png)

*All screenshots show the real Neura interface with sample data, not measured results.*

## Quick start

Already using `qwen-proxy`? [Migrate first](docs/MIGRATION.md). Neura keeps the package name.

With **Python 3.11+** and **Git** installed, copy one block. No activation or `PATH` changes needed. To restart without a Qwen browser, repeat the last two lines.

**Windows · PowerShell**

```powershell
py -3 -m venv "$HOME\neura-venv"
$package = "qwen-proxy[mcp,tray] @ git+https://github.com/get2work/neura.git"
& "$HOME\neura-venv\Scripts\python.exe" -m pip install $package
$env:NEURA_BROWSER = "0"
& "$HOME\neura-venv\Scripts\neura.exe"
```

**macOS or Linux · Terminal**

```sh
python3 -m venv "$HOME/neura-venv"
package="qwen-proxy[mcp,tray] @ git+https://github.com/get2work/neura.git"
"$HOME/neura-venv/bin/python" -m pip install "$package"
export NEURA_BROWSER=0
"$HOME/neura-venv/bin/neura"
```

Open the [dashboard](http://127.0.0.1:8090/ui). Use the printed **Web UI** port if different.

**Local chat needs no Qwen account or key.** In [Local models](docs/GUIDE.md#local-models), choose **Connect** for an existing server or **Managed** to install and start a model. Try it in **Chat → Local**.

<details>
<summary>Use Qwen web instead</summary>

Stop Neura with `Ctrl+C`, then run:

**PowerShell**

```powershell
$env:NEURA_BROWSER = "1"
& "$HOME\neura-venv\Scripts\neura.exe" warmup
```

**macOS or Linux**

```sh
export NEURA_BROWSER=1
"$HOME/neura-venv/bin/neura" warmup
```

[Sign in](docs/GUIDE.md#first-run) at chat.qwen.ai in the indicated browser. Leave it open and repeat the last line without `warmup`.

</details>

**Freebuff** is an optional third source, off by default. It needs your own account, and you should ask Freebuff first: [read this before you switch it on](docs/PROVIDERS.md#freebuff).

**Desktop:** Press `Ctrl+C`, then [install the Windows or macOS launcher](docs/desktop.md). It uses saved settings, not terminal overrides.

## Connect a client

In an [OpenAI-compatible Chat Completions client](docs/PROVIDERS.md#openai-clients), set:

- **Base URL:** Copy the **API base** printed at startup (default: `http://127.0.0.1:8090/v1`).
- **API key:** `neura` if required (placeholder, not access control).
- **Model:** Copy the full ID, including `local/` for [local requests](docs/PROVIDERS.md#local-requests).

`GET /v1/models?provider=local` lists this host’s models, not [paired devices](docs/LOCAL.md#select-a-device). `GET /v1/models` can contact Qwen and list built-in IDs even when signed out. Neither verifies readiness.

## Visual tour

[Pair two computers](docs/LOCAL.md#pair-in-the-app) in **Local models → Devices**. On the host, grant **Chat inference** and make sure a verified **Managed** model is running. Choose it in **Chat → Local → Remote**. **Connect** models aren’t available there. [MCP tool sharing](docs/LOCAL.md#share-mcp-tools) is opt-in.

One computer can also use the [Qwen accounts of another one](docs/ACCOUNTS.md#accounts-of-another-device) as spares: link the two on the Accounts page, and the person there allows it. Read the warning there first: this may break Qwen's terms.

When an account reaches its limit, the next one goes on. A conversation that is too long for it [goes along with a summary](docs/ACCOUNTS.md#what-is-kept).

The optional [Ports and firewall](docs/GUIDE.md#ports-and-firewall-manager) page shows whether your other devices can reach Neura and what else is open on this computer. It is off by default, and each change asks for an administrator.

### Follow a benchmark

Once your managed model is verified and idle, [optimize for context](docs/LOCAL.md#optimize-for-context) in **Local models → Benchmarks**. Trials pause local chat on that host. The ETA covers only the current phase.

![A running benchmark with the active stage highlighted, elapsed time, estimated phase time remaining and host CPU and GPU graphs](.github/readme/benchmark.png)

### Compare settings

In **Trial history → Optimizer finals**, pick two trials at the same context size, including the baseline. Choose [**Compare selected**](docs/LOCAL.md#compare-before-applying).

In this example, both trials passed 4/4 checks. Compare long input throughput and time to first token. These sample figures aren’t a speed claim or a general accuracy score.

![Two trial columns showing checks passed, long input rate, median generation speed and changes relative to the baseline](.github/readme/comparison.png)

## Privacy and help

Neura listens on loopback by default. Local requests never fall back to Qwen. `NEURA_BROWSER=0` doesn’t block networking. Selecting a paired host or Qwen sends the conversation there. Neura is independent of Qwen.

[Security](docs/GUIDE.md#security) · [Disclaimer](docs/GUIDE.md#disclaimer) · [MCP clients](docs/GUIDE.md#use-qwen-from-other-agents) · [Live checks](docs/LIVE_TEST.md) · [Troubleshooting](docs/GUIDE.md#troubleshooting) · [MIT license](LICENSE)
