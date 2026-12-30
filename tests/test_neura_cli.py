import argparse
import runpy
import sys
from contextlib import contextmanager
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest
import uvicorn

from qwen_proxy import __version__, cli
from qwen_proxy.errors import ConfigError


def test_distribution_and_console_commands():
    tomllib = pytest.importorskip("tomllib")
    package = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    project = package["project"]
    assert project["name"] == "qwen-proxy"
    assert project["description"] == "Neura — Centralized Intelligence Network"
    assert project["urls"]["Repository"] == "https://github.com/get2work/neura"
    assert "neura-icon.png" in package["tool"]["setuptools"]["package-data"]["qwen_proxy"]
    for name in ("neura", "qwen-proxy"):
        assert EntryPoint(name, project["scripts"][name], "console_scripts").load() is cli.main


@pytest.mark.parametrize("command,product", [("neura", "Neura"), ("neura.exe", "Neura"), ("qwen-proxy", "qwen-proxy")])
def test_console_identity(command, product, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", [f"/bin/{command}", "--version"])
    assert cli.main() == 0
    assert capsys.readouterr().out.strip() == f"{product} {__version__}"
    assert cli.main(["--help"]) == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert f"usage: {product.lower()} " in help_text
    assert "Neura — Centralized Intelligence Network " in help_text
    assert "migrate" in help_text
    assert cli.main(["serve", "--help"]) == 0
    assert ("NEURA_PORT" if product == "Neura" else "QWEN_PORT") in capsys.readouterr().out


@pytest.mark.parametrize("module,product", [("neura", "Neura"), ("qwen_proxy", "qwen-proxy")])
def test_module_entry(module, product, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["-m", "--version"])
    with pytest.raises(SystemExit) as exit:
        runpy.run_module(module, run_name="__main__", alter_sys=True)
    assert exit.value.code == 0
    assert capsys.readouterr().out.strip() == f"{product} {__version__}"


def test_migrate_dispatch(monkeypatch):
    from qwen_proxy import data_migration

    calls = []

    def migrate(*, dry_run, undo):
        calls.append((dry_run, undo))
        return 7

    monkeypatch.setattr(data_migration, "run", migrate)
    monkeypatch.setattr(sys, "argv", ["neura", "migrate"])
    assert cli.main() == 7
    assert cli.main(["migrate", "--dry-run"]) == 7
    assert cli.main(["migrate", "--undo"]) == 7
    assert cli.main(["migrate", "--dry-run", "--undo"]) == 2
    assert calls == [(False, False), (True, False), (False, True)]


def test_serve_holds_guard_from_settings_to_shutdown(monkeypatch):
    from qwen_proxy import data_migration

    events = []
    load = cli.settings_from_args

    @contextmanager
    def guard():
        events.append("enter")
        try:
            yield
        finally:
            events.append("exit")

    def settings(args):
        events.append("settings")
        return load(args)

    def serve(app, **kwargs):
        events.append((app, kwargs["port"]))
        raise KeyboardInterrupt

    class TrayServer:
        def __init__(self, config):
            self.port = config.port

        def run(self, *, sockets):
            events.append(("tray", self.port))
            self.started = True

    monkeypatch.setattr(data_migration, "service_guard", guard)
    monkeypatch.setattr(cli, "settings_from_args", settings)
    monkeypatch.setattr(uvicorn, "run", serve)
    monkeypatch.setenv("QWEN_PORT", "8101")
    monkeypatch.setenv("NEURA_PORT", "8102")
    monkeypatch.setattr(sys, "argv", ["neura"])
    assert cli.main() == 0
    assert cli.main(["--port", "8103"]) == 0
    assert cli._serve(argparse.Namespace(log_level=None), server_type=TrayServer) == 0
    assert events == ["enter", "settings", (cli.SERVER_APP, 8102), "exit",
                      "enter", "settings", (cli.SERVER_APP, 8103), "exit",
                      "enter", "settings", ("tray", 8102), "exit"]


def test_busy_migration_does_not_start_server(monkeypatch, capsys):
    from qwen_proxy import data_migration

    def busy():
        raise ConfigError("migration in progress")

    monkeypatch.setattr(data_migration, "service_guard", busy)
    monkeypatch.setattr(cli, "settings_from_args", lambda args: pytest.fail("read settings during migration"))
    assert cli.main(["serve"]) == 1
    assert "migration in progress" in capsys.readouterr().err


def test_config_echo_uses_stored_value(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["neura"])
    assert cli.main(["config", "set", "neura_port", "8100"]) == 0
    output = capsys.readouterr().out
    assert "NEURA_PORT=8100" in output and "next time Neura starts" in output
    assert cli.main(["config", "unset", "NEURA_PORT"]) == 0
    assert "removed NEURA_PORT" in capsys.readouterr().out
    assert cli.main(["config", "set", "NEURA_API_KEY", "abcdefghijklmnopqrst"]) == 0
    output = capsys.readouterr().out
    assert "NEURA_API_KEY=***qrst" in output and "abcdefgh" not in output
