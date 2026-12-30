"""Synthetic homes only. No service, browser, provider or HTTP probe."""

import errno
import json
import os
import socket
import sys
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock, Mock, call

import pytest
import uvicorn

from qwen_proxy import accounts, cli, data_migration as migration, settings
from qwen_proxy.chat_log import chats_path
from qwen_proxy.code.auth import credentials_path
from qwen_proxy.errors import ConfigError
from qwen_proxy.send_log import sends_path

_CONFIG = b"# Keep even comments and newlines\r\nQWEN_PORT=8123\r\nQWEN_API_KEY=SECRET\r\n"


@pytest.fixture(autouse=True)
def offline(isolated_home, monkeypatch):
    monkeypatch.delenv("QWEN_PROXY_CONFIG", raising=False)
    monkeypatch.setattr(sys, "argv", ["neura"])

    def unexpected(*args, **kwargs):
        pytest.fail("unexpected socket bind or server start")

    monkeypatch.setattr(uvicorn, "run", unexpected)
    monkeypatch.setattr(uvicorn.Server, "run", unexpected)
    Path(".env").touch()
    real = migration._port_free, cli._bound
    monkeypatch.setattr(migration, "_port_free", lambda host, port: True)
    monkeypatch.setattr(cli, "_bound", unexpected)
    return real


@pytest.fixture
def legacy(isolated_home):
    root = isolated_home / ".qwen-proxy"
    root.mkdir(mode=0o700)
    (root / "config.env").write_bytes(_CONFIG)
    for name in ("chats.json", "sends.db", "accounts.json", "code_credentials.json", "accounts/a/browser-profile/data",
                 "local-inference/models/test.gguf", "local-inference/engines/runtime", "mcp.json", "providers.json"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"SECRET")
    return root


def snapshot(root):
    return {p.relative_to(root): (p.stat().st_ino, p.stat().st_mtime_ns, p.stat().st_size) for p in root.rglob("*")}


def test_dry_run_is_read_only_even_without_a_lock_file(legacy, capsys):
    before = snapshot(legacy.parent)
    assert cli.main(["migrate", "--dry-run"]) == 0
    out, err = capsys.readouterr()
    assert "in place" in out and "backup" in out and "Nothing written" in out and "SECRET" not in out + err
    assert snapshot(legacy.parent) == before and not migration.migrated()


def test_cli_pin_backup_retry_and_undo(legacy, capsys):
    root = legacy.parent / ".neura"
    before = snapshot(legacy)
    assert settings.config_dir() == legacy and not migration.migrated()
    assert cli.main(["migrate"]) == 0
    assert migration.migrated() and snapshot(legacy) == before
    marker = root / "migration.json"
    doc = json.loads(marker.read_bytes())
    backup = root / "migration-backups" / doc["backup"] / "config.env"
    assert backup.read_bytes() == _CONFIG and "SECRET" not in marker.read_text()
    assert {p for p in root.rglob("*") if p.is_file()} == {marker, backup}
    if os.name != "nt":
        assert all(p.stat().st_mode & 0o077 == 0 for p in (backup, backup.parent, marker))
    adopted = snapshot(root)
    assert cli.main(["migrate"]) == 0 and snapshot(root) == adopted
    assert settings.load_settings().port == 8123
    assert credentials_path() == legacy / "code_credentials.json" and accounts.accounts_path() == legacy / "accounts.json"
    assert sends_path() == legacy / "sends.db" and chats_path() == legacy / "chats.json"
    assert snapshot(legacy) == before
    # The pin wins even if separate Neura settings appear later. Undo neither restores nor deletes any settings.
    (root / "config.env").write_bytes(b"NEURA_PORT=8888")
    (legacy / "config.env").write_bytes(b"QWEN_PORT=8889")
    assert settings.load_settings().port == 8889
    assert cli.main(["migrate", "--undo"]) == 0
    assert cli.main(["migrate", "--undo"]) == 0 and not migration.migrated()
    assert backup.read_bytes() == _CONFIG and not marker.exists()
    assert (legacy / "config.env").read_bytes() == b"QWEN_PORT=8889" and settings.load_settings().port == 8888
    out, err = capsys.readouterr()
    assert "SECRET" not in out + err


def test_data_only_home_and_explicit_config_override(legacy, monkeypatch):
    (legacy / "config.env").unlink()
    path = legacy.parent / "alternate.env"
    path.write_bytes(b"NEURA_PORT=8201")
    monkeypatch.setenv("NEURA_CONFIG", str(path))
    before = snapshot(legacy)
    assert migration.run() == 0 and migration.migrated()
    assert settings.load_settings().port == 8201 and settings.config_dir() == legacy
    assert not (legacy.parent / ".neura/migration-backups").exists()
    assert migration.run(undo=True) == 0 and snapshot(legacy) == before


def test_no_source_never_creates_an_empty_data_home(isolated_home):
    assert migration.run() == 1
    assert not (isolated_home / ".qwen-proxy").exists() and not (isolated_home / ".neura").exists()


@pytest.mark.parametrize("name", ["config.env", "sends.db", "migration.json", "unknown"])
def test_collision_never_merges_or_unlinks(legacy, name, capsys):
    root = legacy.parent / ".neura"
    root.mkdir(mode=0o700)
    (root / name).write_bytes(b"SECRET")
    before = snapshot(root)
    assert migration.run(dry_run=True) == migration.run() == 1
    assert migration.run(undo=True) == (1 if name == "migration.json" else 0)
    assert snapshot(root) == before and (root / name).read_bytes() == b"SECRET"
    out, err = capsys.readouterr()
    assert "SECRET" not in out + err
    (root / name).unlink()


@pytest.mark.parametrize("name", [".qwen-proxy/config.env", ".neura-service.lock", ".neura/migration.json"])
def test_hard_links_are_not_read_or_replaced(legacy, name):
    link = legacy.parent / name
    link.parent.mkdir(exist_ok=True)
    link.unlink(missing_ok=True)
    target = legacy.parent / "unrelated"
    target.write_bytes(b"SECRET")
    os.link(target, link)
    assert migration.run() == 1
    assert target.samefile(link) and target.read_bytes() == b"SECRET"
    link.unlink()


@pytest.mark.parametrize("name", [".neura", ".neura/migration-backups", ".qwen-proxy/accounts"])
def test_linked_directory_rejected(legacy, name):
    link = legacy.parent / name
    if link.exists():
        link.rename(legacy.parent / "kept")
    link.parent.mkdir(exist_ok=True)
    target = legacy.parent / "other"
    target.mkdir()
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
    assert migration.run() == 1 and not list(target.iterdir())


def test_missing_source_cannot_be_recreated_by_startup(legacy):
    assert migration.run() == 0
    legacy.rename(legacy.parent / "offline")
    with pytest.raises(ConfigError, match="Missing"):
        settings.config_dir()
    assert cli.main(["serve", "--port", "0"]) == 1 and not legacy.exists()
    assert cli.main(["migrate", "--undo"]) == 0 and not migration.migrated()


def test_damaged_backup_fails_closed(legacy):
    assert migration.run() == 0
    backup, = (legacy.parent / ".neura/migration-backups").glob("*/config.env")
    backup.write_bytes(b"changed")
    assert migration.run() == migration.run(undo=True) == 1
    assert cli.main(["serve"]) == 1 and backup.read_bytes() == b"changed"
    backup.write_bytes(_CONFIG)


def test_backup_write_failure_never_publishes_a_pin(legacy, monkeypatch, capsys):
    def fail(fd):
        raise OSError("SECRET")

    before = snapshot(legacy)
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail)
        assert migration.run() == 1
    assert not migration.migrated() and snapshot(legacy) == before
    out, err = capsys.readouterr()
    assert "SECRET" not in out + err
    assert migration.run() == 0 and migration.migrated()


def test_active_legacy_lock_refuses_migration_then_stale_file_is_harmless(legacy):
    with accounts._locked(legacy / "tray.lock", 0, "busy"):
        assert migration.run(dry_run=True) == migration.run() == 1
    assert migration.run() == 0
    with accounts.changing():
        assert migration.run(undo=True) == 1
    assert migration.run(undo=True) == 0


def test_service_lock_covers_start_and_releases_on_exception(legacy):
    assert migration.run() == 0
    with pytest.raises(RuntimeError, match="stop"):
        with migration.service_guard():
            assert cli.main(["serve", "--port", "0"]) == 1
            assert migration.run(undo=True) == migration.run(dry_run=True) == 1
            raise RuntimeError("stop")
    with migration.service_guard():
        assert settings.config_dir() == legacy
    assert migration.run(undo=True) == 0


@pytest.mark.parametrize("platform", ["darwin", "linux", "win32"])
def test_service_guard_reuses_time_wait_only_on_macos_and_refuses_listeners(legacy, offline, monkeypatch, platform):
    probe, bind_socket = offline
    monkeypatch.setattr(migration, "_port_free", probe)
    monkeypatch.setattr(cli, "_bound", bind_socket)
    probes = []
    listening = False

    def make(family, kind):
        assert (family, kind) == (socket.AF_INET, socket.SOCK_STREAM)
        sock = MagicMock()
        sock.__enter__.return_value = sock
        sock.__exit__.side_effect = lambda *args: sock.close()
        sock.close.return_value = None

        def bind(address):
            if address[1] == 8123 and (listening or not sock.setsockopt.called):
                raise OSError("address in use")

        sock.bind.side_effect = bind
        probes.append(sock)
        return sock

    monkeypatch.setattr(socket, "socket", make)
    monkeypatch.setattr(sys, "platform", platform)
    for listening in (False, True):
        probes.clear()
        busy = listening or platform != "darwin"
        with pytest.raises(ConfigError, match="Port 8123") if busy else nullcontext():
            with migration.service_guard():
                assert not busy
        reuse = [call.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)] if platform == "darwin" else []
        assert [sock.method_calls for sock in probes] == [
            [*reuse, call.bind(("127.0.0.1", port)), call.close()] for port in (8090, 8123)
        ]


@pytest.mark.parametrize("code", [errno.EADDRINUSE, errno.EACCES, errno.EPERM])
def test_bind_failure_keeps_dry_run_read_only(legacy, offline, monkeypatch, capsys, code):
    probe, _ = offline
    monkeypatch.setattr(migration, "_port_free", probe)
    monkeypatch.setattr(cli, "_bound", Mock(side_effect=[nullcontext(), OSError(code, "SECRET")]))
    before = snapshot(legacy.parent)
    assert cli.main(["migrate", "--dry-run"]) == 1
    out, err = capsys.readouterr()
    assert "Port 8123 is busy or unavailable. Data in use" in err and "SECRET" not in out + err
    assert snapshot(legacy.parent) == before


@pytest.mark.parametrize("port", [8090, 8123, 8108])
def test_busy_default_configured_or_env_port_blocks_even_before_adoption(legacy, monkeypatch, port):
    monkeypatch.setenv("QWEN_PORT", "8108")
    with monkeypatch.context() as patch:
        patch.setattr(migration, "_port_free", lambda host, n: n != port)
        assert cli.main(["serve", "--port", "0"]) == migration.run() == 1
    assert migration.run() == 0
    monkeypatch.setattr(migration, "_port_free", lambda host, n: n != port)
    assert cli.main(["serve", "--port", "0"]) == migration.run(undo=True) == 1


@pytest.mark.parametrize("host,port", [("127.0.0.2", 8124), ("127.0.0.3", 8125)])
def test_neura_file_and_env_addresses_also_guard_shared_data(legacy, monkeypatch, host, port):
    (legacy / "config.env").write_bytes(_CONFIG + b"NEURA_HOST=127.0.0.2\nNEURA_PORT=8124\n")
    monkeypatch.setenv("NEURA_HOST", "127.0.0.3")
    monkeypatch.setenv("NEURA_PORT", "8125")
    monkeypatch.setattr(migration, "_port_free", lambda h, p: (h, p) != (host, port))
    assert migration.run(dry_run=True) == migration.run() == 1
    assert cli.main(["serve", "--port", "0"]) == 1


@pytest.mark.parametrize("layer", [".env", "QWEN_PROXY_CONFIG", "NEURA_CONFIG"])
def test_busy_override_blocks_migration_and_explicit_serve(legacy, monkeypatch, layer, capsys):
    if layer == ".env":
        Path(".env").write_text("LISTEN=8500\nQWEN_PORT=${LISTEN}\n", encoding="utf-8")
        Path("child").mkdir()
        monkeypatch.chdir("child")
    else:
        Path("custom.env").write_bytes(b"QWEN_PORT=8500\n")
        monkeypatch.setenv(layer, "custom.env")
    assert settings.load_settings().port == 8500
    runner = Mock()
    monkeypatch.setattr(uvicorn, "run", runner)
    monkeypatch.setattr(migration, "_port_free", lambda host, port: port != 8500)
    before = snapshot(legacy.parent)
    preview = cli.main(["migrate", "--dry-run"])
    assert snapshot(legacy.parent) == before
    serve = cli.main(["serve", "--port", "8501"])
    assert (preview, serve) == (1, 1)
    runner.assert_not_called()
    assert cli.main(["migrate"]) == 1 and not migration.migrated()
    out, err = capsys.readouterr()
    assert err.count("Data in use") == 3 and "SECRET" not in out + err


def test_guard_keeps_shadowed_addresses_and_combines_layers(legacy, monkeypatch):
    (legacy.parent / "old.env").write_bytes(b"QWEN_HOST=127.0.0.2\nQWEN_PORT=8500\nNEURA_PORT=8501\n")
    monkeypatch.setenv("QWEN_PROXY_CONFIG", "~/old.env")
    Path("new.env").write_bytes(b"NEURA_HOST=' ::1 '\nNEURA_PORT=8502\n")
    monkeypatch.setenv("NEURA_CONFIG", "new.env")
    Path(".env").write_bytes(b"QWEN_PORT=8503\nNEURA_PORT=8504\nNEURA_HOST=127.0.0.3\nQWEN_HOST=SECRET.invalid\n")
    monkeypatch.setenv("NEURA_PORT", "8505")
    probe = Mock(return_value=True)
    monkeypatch.setattr(migration, "_port_free", probe)
    assert migration.run(dry_run=True) == 0
    hosts = {"127.0.0.1", "127.0.0.2", "127.0.0.3", "::1"}
    ports = {8090, 8123, 8500, 8501, 8502, 8503, 8504, 8505}
    assert {call.args for call in probe.call_args_list} == {(h, p) for h in hosts for p in ports}


def test_guard_does_not_pass_arbitrary_ipv6_scope_to_bind(legacy, monkeypatch, capsys):
    Path(".env").write_bytes(b"NEURA_HOST=::1%SECRET.invalid\n")
    probe = Mock(return_value=True)
    monkeypatch.setattr(migration, "_port_free", probe)
    assert migration.run(dry_run=True) == 1
    probe.assert_not_called()
    out, err = capsys.readouterr()
    assert "NEURA_HOST" in err and "SECRET" not in out + err


def test_guard_ignores_zero_blank_and_project_config_selectors(legacy, monkeypatch):
    Path("ignored.env").write_bytes(b"QWEN_PORT=SECRET\n")
    Path(".env").write_bytes(b"NEURA_CONFIG=ignored.env\nQWEN_PROXY_CONFIG=ignored.env\nQWEN_PORT=0\nNEURA_PORT=\n")
    monkeypatch.setenv("NEURA_CONFIG", "")
    monkeypatch.setenv("QWEN_PORT", "")
    monkeypatch.setattr(migration, "_port_free", lambda h, p: p != 0)
    assert settings.load_settings().port == 0
    assert migration.run() == 0


@pytest.mark.parametrize("layer", [".env", "NEURA_CONFIG", "QWEN_PROXY_CONFIG", "legacy"])
def test_guard_refuses_invalid_port_without_echoing_it(legacy, monkeypatch, layer, capsys):
    if layer in ("NEURA_CONFIG", "QWEN_PROXY_CONFIG"):
        monkeypatch.setenv(layer, "SECRET.env")
        path = Path("SECRET.env")
    else:
        path = legacy / "config.env" if layer == "legacy" else Path(".env")
    monkeypatch.setenv("SECRET", "8500")
    path.write_bytes(b"QWEN_PORT=SECRET\n" if layer == ".env" else b"QWEN_PORT=${SECRET}\n")
    assert cli.main(["migrate", "--dry-run"]) == 1
    assert cli.main(["serve", "--port", "8501"]) == 1
    out, err = capsys.readouterr()
    assert err.count("Invalid QWEN_PORT") == 2 and "SECRET" not in out + err


@pytest.mark.parametrize("port", [0, 8123])
def test_fresh_home_explicit_port_does_not_probe_legacy(monkeypatch, port):
    sock = Mock()
    sock.getsockname.return_value = ("127.0.0.1", 49152)
    bind = Mock(return_value=nullcontext(sock))
    called = []

    def run_reserved(server, *, sockets):
        assert sockets == [sock]
        called.append(("reserved", server.config.port))
        server.started = True

    monkeypatch.setattr(migration, "_port_free", lambda *a: pytest.fail("checked a legacy port"))
    monkeypatch.setattr(cli, "_bound", bind)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: called.append(("direct", kw["port"])))
    monkeypatch.setattr(uvicorn.Server, "run", run_reserved)
    assert cli.main(["serve", "--port", str(port)]) == 0
    if port:
        bind.assert_not_called()
        assert called == [("direct", port)]
    else:
        bind.assert_called_once_with("127.0.0.1", 0)
        assert called == [("reserved", 49152)]
