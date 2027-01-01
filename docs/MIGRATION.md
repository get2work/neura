# Move from qwen-proxy to Neura

**Install Neura separately. Keep your original environment and data.** Neura can discover an existing `~/.qwen-proxy` without a migration command. Optional adoption pins that location; it does not import a copy. The two installations can write to the same settings, accounts, history and models. Do not run them together.

This guide is for qwen-proxy. For the older qwen-portal format, see [Coming from qwen-portal](GUIDE.md#coming-from-qwen-portal).

## 1. Prepare the original installation

- Finish requests, sign-ins and downloads. Note your configured paths and port. Quit the original tray app, not just its window, and stop your terminal server with `Ctrl+C`. Prevent the old launcher from starting automatically while you use Neura.
- Keep a private backup of important data, including custom settings and any external stores. The migration backup is **not** a system snapshot. Protect browser profiles, account files, configuration, MCP credentials and backups like passwords. Do not commit them or paste them into issue reports.
- Open a fresh terminal as the same OS user, outside any project with an overriding `.env`. Use a new, unused environment path below. `~` means your user home (`$HOME` in PowerShell).

## 2. Install in a separate virtual environment

Use Python 3.11+ and Git. If your Neura environment still has Python 3.10, updates fail with "Install failed": [make it again with a newer Python](GUIDE.md#update-from-python-310). Both versions use the **same distribution name**, so installing into the original environment would replace the old code.

**Windows (PowerShell)**

```powershell
py -m venv "$HOME\neura-venv"
& "$HOME\neura-venv\Scripts\python.exe" -m pip install "qwen-proxy[mcp,tray] @ git+https://github.com/get2work/neura.git"
& "$HOME\neura-venv\Scripts\neura.exe" --version
& "$HOME\neura-venv\Scripts\neura.exe" config path
```

These commands use the new environment directly, even when PowerShell scripts are disabled. In the examples below, replace the command `neura` with `& "$HOME\neura-venv\Scripts\neura.exe"` in every PowerShell window, including new ones.

**macOS (Terminal)**

```sh
python3 -m venv "$HOME/neura-venv"
source "$HOME/neura-venv/bin/activate"
python -m pip install "qwen-proxy[mcp,tray] @ git+https://github.com/get2work/neura.git"
neura --version
neura config path
```

On macOS, check the executable with `command -v neura`.

On either platform, omit `tray` for terminal-only use, or omit `[mcp,tray]` if you need neither extension. Installation alone does not replace the old desktop shortcut.

## 3. Check which data Neura will use

Without an explicit configuration path or migration record:

| Existing data | Default behavior |
|---|---|
| Neither directory exists | `neura` and `python -m neura` start with `~/.neura`. Legacy entry points default to `~/.qwen-proxy`. |
| Only `~/.qwen-proxy` exists | Neura uses it **in place**. No pin is required. |
| Only `~/.neura` exists | Both commands in the Neura environment use `~/.neura`. |
| Both contain user data | Neura prefers `~/.neura`; the legacy command prefers `~/.qwen-proxy`. Adoption refuses to merge stores. Check paths before starting either server. |

The selected directory supplies the default `config.env`. `NEURA_CONFIG` or the older `QWEN_PROXY_CONFIG` in the process environment selects a specific settings file instead. This is not a general relocation of the data directory. Check `neura mcp path` and `neura chats path` separately. Preserve any existing profile, model or credential path overrides.

### Optional: adopt the original directory explicitly

```sh
neura migrate --dry-run
```

Review the result before continuing. A dry run checks for conflicts without writing the migration record or backup. If the original directory is missing on a fresh install, skip adoption. If data is in use, a port is unavailable, permissions or links are unsafe, or the destination contains data, stop and resolve the conflict. Do not delete locks or overwrite either directory. Old versions may not participate in Neura's locking; stop them even if the preview succeeds.

```sh
neura migrate
neura config path
```

When the default `~/.qwen-proxy/config.env` exists, Neura writes and verifies a private copy at `~/.neura/migration-backups/<id>/config.env`. It records the backup and SHA-256 digest in `~/.neura/migration.json`. With no default file, adoption records the pin without a backup. Custom configuration files are not backed up. Keep the marker and backup intact: an invalid record or failed backup check can prevent startup.

The pin selects `~/.qwen-proxy` for Neura. It does not move or copy browser profiles, databases, logins, model weights or runtimes. Repeating adoption with a valid pin does not create a second migration.

## 4. Check configuration and clients

Priority, highest first: **CLI flags → `NEURA_*` environment variables → legacy environment variables → nearest `.env` → selected `config.env` → defaults**. Within a settings layer the Neura spelling wins when both values are set. Most blank values count as unset; use an explicit off value rather than a blank to disable a feature. The configuration file selector itself comes from the process environment, not a project's `.env`.

| Existing key | Neura spelling |
|---|---|
| `QWEN_PORT` | `NEURA_PORT` |
| `QWEN_BROWSER` | `NEURA_BROWSER` |
| `QWEN_PROXY_UI` | `NEURA_UI` |
| `QWEN_CODE_MODE` | `NEURA_CODE_MODE` |
| `QWEN_PROXY_CONFIG` | `NEURA_CONFIG` |

No bulk rewrite is necessary. Keep legacy names in shared files if an older installation still needs to read them. See the [settings registry](GUIDE.md#all-settings). The `qwen-proxy` command, `python -m qwen_proxy` and `qwen_proxy` imports remain available. Check any custom update repository against [get2work/neura](https://github.com/get2work/neura).

When ready, start **one** server with `neura` or install the [Neura desktop launcher](desktop.md#update-an-existing-installation-once) from the new environment. Verify the printed address before connecting clients. At the default port, the dashboard is `/ui`, the OpenAI base URL is `http://127.0.0.1:8090/v1` and Streamable HTTP MCP is `/mcp` when enabled. Verify the expected model IDs in `/v1/models` before sending prompts. Startup can launch a browser or a configured worker. A placeholder API key is not access control; keep the listener on loopback.

## Roll back

Stop Neura and quit its tray app. If you adopted the old directory, run this in the **Neura** environment:

```sh
neura migrate --undo
```

Undo removes only the pin. Normal discovery resumes and can still select `~/.qwen-proxy`. The backup remains private on disk. Undo does **not** restore `config.env`, reverse later edits or downloads, revert an account action, remove a launcher or switch Python environments. Review shared settings before starting the old release. Return to the original virtual environment and launcher only after Neura has stopped. If verification fails, keep both stores and the backup intact and investigate the reported path or permission error before retrying.
