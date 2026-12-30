"""The new entry and environment names must not split the existing data or schema."""

import io
import os
import sys
from pathlib import Path

import pytest
from dotenv.parser import Reader

from qwen_proxy import cli, identity, settings, settings_store as store
from qwen_proxy.errors import ConfigError


@pytest.mark.parametrize("entry", ["neura", "bin/neura.exe", "neura-script.py", "neura/__main__.py", "qwen_proxy/tray.py"])
def test_fresh_install_reads_create_nothing(entry, isolated_home, monkeypatch):
    monkeypatch.delenv("QWEN_PROXY_CONFIG")
    monkeypatch.setattr(sys, "argv", [entry])
    root = isolated_home / ".neura"
    assert identity.is_neura() and identity.data_dir() == settings.config_dir() == root
    loaded = settings.load_settings()
    assert loaded.config_path == root / "config.env" and loaded.mcp_config == root / "mcp.json"
    assert loaded.port == 8090 and loaded.browser_profile == isolated_home / ".qwen" / "browser-profile"
    assert not root.exists() and not (isolated_home / ".qwen-proxy").exists()


def test_programmatic_defaults_and_tray_child(isolated_home, monkeypatch):
    assert not any(name.startswith("NEURA_") for name in os.environ)
    monkeypatch.setattr(sys, "argv", ["qwen_proxy/tray_worker.py"])
    assert settings.config_dir() == isolated_home / ".qwen-proxy"
    assert settings.config_file_path() == Path(os.environ["QWEN_PROXY_CONFIG"])
    monkeypatch.setenv("NEURA_ENTRY", "neura")
    assert settings.config_dir() == isolated_home / ".neura"
    assert settings.config_file_path() == Path(os.environ["QWEN_PROXY_CONFIG"])


def test_legacy_and_separate_data_homes(isolated_home, monkeypatch):
    monkeypatch.delenv("QWEN_PROXY_CONFIG")
    monkeypatch.setattr(sys, "argv", ["neura"])
    old, new = isolated_home / ".qwen-proxy", isolated_home / ".neura"
    old.mkdir()
    original = b"# Keep my settings\r\nQWEN_PORT=8101\r\n"
    (old / "config.env").write_bytes(original)
    assert settings.load_settings().port == 8101 and not new.exists()
    (new / "migration-backups").mkdir(parents=True)
    (new / "tray.lock").touch()
    assert settings.config_dir() == old
    (new / "config.env").write_text("NEURA_PORT=8102\n")
    assert settings.load_settings().port == 8102
    monkeypatch.setattr(sys, "argv", ["qwen-proxy"])
    assert settings.load_settings().port == 8101
    assert (old / "config.env").read_bytes() == original


def test_existing_neura_home_shared_by_old_entry(isolated_home, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["qwen-proxy.exe"])
    new = isolated_home / ".neura"
    new.mkdir()
    (new / "accounts.json").touch()
    assert settings.config_dir() == new
    old = isolated_home / ".qwen-proxy"
    old.mkdir()
    (old / "tray.lock").touch()
    assert settings.config_dir() == new


def test_repo_defaults_and_explicit_override():
    spec = settings.SPECS_BY_KEY["QWEN_PROXY_UPDATE_REPO"]
    assert settings.Settings().update_repo == spec.default == spec.off == spec.placeholder == "https://github.com/get2work/neura"
    custom = "https://github.com/example/custom"
    assert settings.load_settings(environ={spec.key: custom}).update_repo == custom


def test_aliases_are_unique_without_changing_registry():
    keys = [spec.key for spec in settings.SETTINGS]
    aliases = [identity.env_name(key) for key in keys]
    assert all(key.startswith("NEURA_") for key in aliases)
    assert len(keys) == len(set(aliases)) and list(settings.SPECS_BY_KEY) == keys
    assert [settings.registry_key(alias) for alias in aliases] == keys
    assert settings.registry_key("NEURA_PORTAL_URL") == "NEURA_PORTAL_URL"
    assert settings.registry_key("NEURA_CODE_MODE") == "QWEN_CODE_MODE"
    with pytest.raises(ConfigError, match="unknown setting"):
        settings.load_settings({"NEURA_UNKNOWN": "1"})


def test_direct_environment_reads_do_not_revive_an_old_secret(monkeypatch):
    key = "QWEN_PROXY_LOCAL_PEER_TOKEN"
    monkeypatch.setenv(key, "test-old")
    assert identity.env(key) == "test-old" and identity.env(key, {}) is None
    monkeypatch.setenv("NEURA_LOCAL_PEER_TOKEN", "test-new")
    assert identity.env(key) == "test-new"
    assert identity.env(key, {key: "test-old", "NEURA_LOCAL_PEER_TOKEN": ""}) == ""


def test_cli_and_layers(monkeypatch, tmp_path):
    config = tmp_path / "config.env"
    config.write_text("NEURA_PORT=1\nQWEN_PORT=2\nNEURA_CODE_MODE=fallback\nNEURA_PROJECT=${NAME}\n")
    monkeypatch.setenv("NEURA_CONFIG", str(config))
    assert settings.load_settings().port == 1 and settings.load_settings().project == "${NAME}"
    monkeypatch.setenv("NAME", "expanded")
    Path(".env").write_text("NEURA_PORT=3\nQWEN_PORT=4\nNEURA_PROJECT=${NAME}\nNEURA_CONFIG=ignored\n")
    assert settings.load_settings().port == 3
    monkeypatch.setenv("QWEN_PORT", "5")
    assert settings.load_settings().port == 5
    monkeypatch.setenv("NEURA_PORT", "6")
    monkeypatch.setenv("NEURA_UI", "off")
    before = dict(os.environ)
    loaded = settings.load_settings()
    assert loaded.port == 6 and loaded.source_of("QWEN_PORT") == "env" and not loaded.ui
    assert loaded.config_path == config and loaded.code_mode == "fallback" and loaded.project == "expanded"
    args = cli._build_parser().parse_args(["serve", "--port", "7"])
    chosen = cli.settings_from_args(args)
    assert chosen.port == 7 and chosen.source_of("NEURA_PORT") == "flag"
    assert dict(os.environ) == before
    assert settings.load_settings(config_path=tmp_path / "override").code_mode == "off"


@pytest.mark.parametrize("reverse", [True, False])
def test_empty_and_private_aliases(reverse, tmp_path):
    config = tmp_path / "config.env"
    config.write_text("QWEN_PORT=2\nQWEN_PROXY_NTFY_URL=https://ntfy.sh/example\nQWEN_PROXY_NTFY_TARGET=verify\n")
    values = {"NEURA_CONFIG": "", "QWEN_PROXY_CONFIG": str(config), "NEURA_PORT": "", "QWEN_PORT": "3",
              "NEURA_NTFY_TARGET": "", "QWEN_PROXY_NTFY_TARGET": "jump", "NEURA_NTFY_URL": "",
              "QWEN_PROXY_NTFY_URL": "https://ntfy.sh/dummy", "NEURA_MLX_MODE": "bad", "QWEN_PROXY_MLX_MODE": "external"}
    loaded = settings.load_settings(environ=dict(reversed(values.items())) if reverse else values)
    assert loaded.config_path == config and loaded.port == 3
    assert loaded.ntfy_url == "" and loaded.ntfy_target == "none" and loaded.mlx_mode == "off"
    assert loaded.winning_source("NEURA_NTFY_TARGET") == loaded.winning_source("QWEN_PROXY_MLX_MODE") == "env"
    assert values["NEURA_PORT"] == "" and values["QWEN_PORT"] == "3"


def test_bom_before_first_setting_on_older_dotenv(monkeypatch, tmp_path):
    # Before python-dotenv 1.2.3 the parser kept the leading BOM as part of the key.
    init = Reader.__init__

    def keep_bom(self, stream):
        raw = stream.read()
        init(self, io.StringIO(raw))
        self.string = raw

    monkeypatch.setattr(Reader, "__init__", keep_bom)
    path = tmp_path / "config.env"
    monkeypatch.setenv("NEURA_CONFIG", str(path))
    untouched = b"# keep\r\nOTHER='${NAME}'\r\n"
    path.write_bytes(b"\xef\xbb\xbfQWEN_PORT=8123\r\nNEURA_PORT=8124\r\n" + untouched)
    assert settings.load_settings().port == 8124
    assert cli.main(["config", "set", "NEURA_PORT", "8125"]) == 0
    assert path.read_bytes() == b"\xef\xbb\xbfQWEN_PORT='8125'\r\n" + untouched
    assert settings.load_settings().port == 8125
    assert store.stored_values() == {"QWEN_PORT": "8125", "OTHER": "${NAME}"}

    monkeypatch.setenv("OVERRIDE_PORT", "8126")
    Path(".env").write_text("NEURA_PORT=${OVERRIDE_PORT}\n", encoding="utf-8-sig")
    assert ".env" in store.set_value("QWEN_PORT", "8127")
    assert settings.load_settings().port == 8126


def test_config_edits_remove_both_spellings_but_only_of_edited_key(monkeypatch, tmp_path):
    path = tmp_path / "config.env"
    monkeypatch.setenv("NEURA_CONFIG", str(path))
    untouched = b"# mine\r\nNEURA_LOGIN_PASSWORD='test-password'\r\nOTHER='multi\r\nNEURA_PORT=8\r\nline'\r\n"
    path.write_bytes(untouched + b"export 'NEURA_PORT'=9\r\nQWEN_PORT=10\r\n")
    assert store.stored_values()["QWEN_PORT"] == "9"
    store.set_value("qwen_port", "11")
    assert path.read_bytes() == untouched + b"QWEN_PORT='11'\r\n"
    assert settings.load_settings().port == 11
    store.set_values({"NEURA_PORT": "12", "NEURA_CODE_CACHE": "no"})
    assert settings.load_settings().port == 12 and not settings.load_settings().code_cache
    assert store.unset_value("neura_port") and settings.load_settings().port == 8090
    assert path.read_bytes().startswith(untouched)
    before = path.read_bytes()
    with pytest.raises(ConfigError, match="duplicate"):
        store.set_values({"NEURA_LOGIN_PASSWORD": "new", "QWEN_PROXY_LOGIN_PASSWORD": None})
    with pytest.raises(ConfigError, match="masked"):
        store.set_value("NEURA_LOGIN_PASSWORD", "***")
    assert path.read_bytes() == before


def test_alias_secrets_and_override_notes(monkeypatch):
    path = settings.config_file_path()
    path.parent.mkdir()
    path.write_text("NEURA_NTFY_URL=https://ntfy.sh/private\nNEURA_LOGIN_PASSWORD=private\n"
                    "NEURA_MLX_URL=http://private@example.com\nNEURA_LOCAL_DEVICE_A=private\n")
    assert store.mask("NEURA_NTFY_URL", "https://ntfy.sh/private") == "***"
    assert store.is_secret("NEURA_LOGIN_EMAIL") and store.is_secret("NEURA_LOCAL_DEVICE_A")
    for all_keys in (False, True):
        assert "private" not in "\n".join(store.list_lines(all_keys=all_keys))
    Path(".env").write_text("NEURA_NTFY_URL=\n")
    assert ".env" in store.set_value("QWEN_PROXY_NTFY_URL", "https://ntfy.sh/example")
    monkeypatch.setenv("NEURA_PORT", "7")
    assert "environment" in store.set_value("QWEN_PORT", "8")
