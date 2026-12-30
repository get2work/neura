"""On-disk device pairings; the TLS handshake stays entirely in memory."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import ssl
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding

from qwen_proxy.local import pair_store as store
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.settings import config_dir

EMPTY = {"port": 0, "address": "", "inbound": [], "outbound": []}
BIND = {"port": 1024, "address": "172.31.2.3"}
FLAGS = {"allow_management": False, "allow_inference": True, "allow_automatic": True}


def inbound(index=0):
    token = hashlib.sha256(f"in:{index}".encode()).hexdigest()
    return dict(FLAGS, id=f"d-{index:032x}", name="入", digest=hashlib.sha256(token.encode("ascii")).hexdigest())


def outbound(index=0):
    return dict(FLAGS, id=f"d-{index + 100:032x}", name="Studio", token=hashlib.sha256(f"out:{index}".encode()).hexdigest(),
                endpoint=f"https://192.168.0.{index + 1}:65535", sha256="ab" * 32)


@pytest.fixture
def folder():
    return config_dir() / "local-pairing"


def test_default_is_fresh_without_creating_even_a_lock(folder):
    before = set(folder.parent.parent.rglob("*"))
    store.read()["inbound"].append(None)
    assert store.read() == EMPTY
    assert not folder.exists() and set(folder.parent.parent.rglob("*")) == before


def test_update_round_trip_private_repr_and_no_certificate(folder):
    result = object()

    def add(data):
        assert data == EMPTY
        data.update(BIND, inbound=[inbound()], outbound=[outbound()])
        return result

    assert store.mutate(add) is result
    assert not (folder / "identity.pem").exists()
    expected = dict(BIND, inbound=[inbound()], outbound=[outbound()])
    data = store.read()
    assert data == expected
    assert outbound()["token"] not in repr(data) and inbound()["digest"] not in repr(data)
    data["inbound"].clear()
    assert store.read() == expected
    store.mutate(lambda d: d["outbound"][0].update(allow_management=True))
    assert store.read()["outbound"][0]["allow_management"] is True


@pytest.mark.parametrize("change", [
    {"unknown": True}, {"address": "127.0.0.1"}, {"address": "0.0.0.0"}, {"address": None}, {"port": False},
    {"port": 1023}, {"port": 65536}, {"port": 1024.0}, {"outbound": {}}, {"inbound": [None]},
    {"inbound": [dict(inbound(), digest="x" * 64)]}, {"inbound": [dict(inbound(), token="no")]},
    {"inbound": [dict(inbound(), allow_automatic=1)]}, {"inbound": [dict(inbound(), allow_management=None)]},
    {"outbound": [{k: v for k, v in outbound().items() if k != "allow_inference"}]},
    {"inbound": [inbound(), dict(inbound(1), digest=inbound()["digest"])]},
    {"outbound": [outbound(), dict(outbound(1), token=outbound()["token"])]},
    {"outbound": [outbound(), dict(outbound(1), id=outbound()["id"])]},
    {"outbound": [outbound(), dict(outbound(1), endpoint=outbound()["endpoint"])]},
    {"outbound": [outbound()], "inbound": [dict(inbound(), name=outbound()["token"])]},
    {"inbound": [dict(inbound(), name=hashlib.sha256(b"in:0").hexdigest())]},
])
def test_invalid_changes_roll_back(change):
    store.mutate(lambda d: d.update(BIND))
    with pytest.raises(ProviderError) as error:
        store.mutate(lambda d: d.update(change))
    assert error.value.code == "local_pair_store" and error.value.http_status == 503
    assert store.read() == {**EMPTY, **BIND}


@pytest.mark.parametrize(("key", "bad"), [
    ("id", ["here", "d-" + "A" * 32, "d-" + "a" * 33]), ("name", ["", " leading", "trailing ", "\0", "a" * 65]),
    ("token", ["00" * 32, outbound()["token"].upper(), outbound()["token"] + "00"]), ("sha256", ["xx" * 32, "ff" * 31]),
    ("allow_inference", [0, False]), ("allow_management", ["true"]), ("allow_automatic", [1]),
    ("endpoint", ["http://10.0.0.2:1024", "https://10.0.0.2:443", "https://10.0.0.2:01024", "https://10.0.0.2:65536",
                  "https://10.0.0.2", "https://10.0.0.2:1024/", "https://user@10.0.0.2:1024", "https://localhost:1024",
                  "https://127.0.0.1:1024", "https://[::1]:1024", "https://172.32.0.1:1024", "https://8.8.8.8:1024"]),
])
def test_device_fields(key, bad):
    for value in bad:
        with pytest.raises(ProviderError):
            store.mutate(lambda d: d.update(outbound=[{**outbound(), key: value}]))
    assert store.read() == EMPTY


def test_limits_apply_separately():
    full = dict(BIND, inbound=[inbound(i) for i in range(32)], outbound=[outbound(i) for i in range(32)])
    store.mutate(lambda d: d.update(full))
    for direction, row in (("inbound", inbound(32)), ("outbound", outbound(32))):
        with pytest.raises(ProviderError):
            store.mutate(lambda d: d[direction].append(row))
    assert store.read() == full


@pytest.mark.parametrize("raw", [b"", b"\xff", b"{}", b"[" * 4096, b" " * 131072 + json.dumps(EMPTY).encode(),
                                 b'{"port":1234,' + json.dumps(EMPTY).encode()[1:],
                                 json.dumps(dict(EMPTY, outbound=[dict(outbound(), allow_automatic=1)])).encode()])
def test_corruption_is_not_empty_or_repaired(folder, raw):
    store.mutate(lambda d: d.update(BIND))
    path = folder / "pairs.json"
    path.write_bytes(raw)
    edit = Mock()
    for operation in (store.read, lambda: store.mutate(edit)):
        with pytest.raises(ProviderError) as error:
            operation()
        assert outbound()["token"] not in repr(error.value) and error.value.__context__ is None
    edit.assert_not_called()
    assert path.read_bytes() == raw


def test_failed_write_and_rejected_edit_do_not_commit(folder, monkeypatch):
    store.mutate(lambda d: d.update(BIND))
    rejection = ProviderError("local_stale", "Refresh.", 409)
    with pytest.raises(ProviderError) as error:
        store.mutate(Mock(side_effect=rejection))
    assert error.value is rejection
    monkeypatch.setattr(os, "replace", Mock(side_effect=OSError(outbound()["token"])))
    with pytest.raises(ProviderError) as error:
        store.mutate(lambda d: d.update(outbound=[outbound()]))
    assert outbound()["token"] not in repr(error.value) and error.value.__context__ is None
    assert store.read() == {**EMPTY, **BIND} and not list(folder.glob("*.tmp"))


@pytest.mark.parametrize("filename", ["pairs.lock", "pairs.json", "identity.pem", "identity.sha256"])
def test_refuses_hardlinks(folder, filename):
    store.identity()
    store.mutate(lambda d: d.update(BIND))
    path = folder / filename
    alias = folder / "alias"
    os.link(path, alias)
    operation = store.identity if filename.startswith("identity") else lambda: store.mutate(lambda d: d.update(BIND))
    with pytest.raises(ProviderError):
        operation()
    assert path.samefile(alias)
    if filename == "pairs.json":
        with pytest.raises(ProviderError):
            store.read()


def test_missing_ancestor_is_empty_without_creating_it(tmp_path, monkeypatch):
    from qwen_proxy.local import devices

    missing = tmp_path / "missing" / "home"
    monkeypatch.setenv("USERPROFILE" if os.name == "nt" else "HOME", str(missing))
    assert store.read() == EMPTY and devices._roster() == []
    assert not missing.parent.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows ACLs")
def test_private_creation_when_mkdir_ignores_mode(folder, monkeypatch):
    folder.parent.mkdir(exist_ok=True)
    icacls = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
    subprocess.run([icacls, folder.parent, "/grant", "*S-1-1-0:(OI)(CI)R"], check=True, capture_output=True)
    before = subprocess.check_output([icacls, folder.parent])
    mkdir = os.mkdir

    def legacy(path, mode=0o777, **kwargs):
        return mkdir(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "mkdir", legacy)
        store.mutate(lambda data: data.update(BIND))
        pin = store.identity()[1]
    assert store.read() == {**EMPTY, **BIND} and store.identity()[1] == pin
    assert subprocess.check_output([icacls, folder.parent]) == before


@pytest.mark.skipif(os.name != "nt", reason="Windows ACLs")
@pytest.mark.parametrize("principal", ["user", "owner"])
def test_inherited_private_acl_survives_restart(folder, principal):
    import csv

    system = Path(os.environ["SystemRoot"]) / "System32"
    icacls = system / "icacls.exe"
    sid = "S-1-3-4"  # OWNER RIGHTS
    if principal == "user":
        info = subprocess.check_output([system / "whoami.exe", "/user", "/fo", "csv", "/nh"])
        sid = next(csv.reader([info.decode(errors="replace")]))[1]
    folder.parent.mkdir(exist_ok=True)
    subprocess.run([icacls, folder.parent, "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F",
                    "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F"], check=True, capture_output=True)
    folder.mkdir()  # Existing directory from a Python that inherited the parent ACL.
    before = subprocess.check_output([icacls, folder])
    assert store.read() == EMPTY
    store.mutate(lambda data: data.update(BIND))
    assert store.read() == {**EMPTY, **BIND}
    assert subprocess.check_output([icacls, folder]) == before


@pytest.mark.skipif(os.name != "nt", reason="Windows junctions")
def test_windows_junction_is_not_a_missing_store(folder):
    import _winapi

    store.mutate(lambda data: data.update(BIND))
    moved = folder.rename(folder.with_name("moved"))
    _winapi.CreateJunction(str(moved), str(folder))
    with pytest.raises(ProviderError):
        store.read()
    with pytest.raises(ProviderError):
        store.identity()


@pytest.mark.skipif(os.name != "nt", reason="Windows ACLs")
@pytest.mark.parametrize("target", ["folder", "file"])
def test_private_windows_acl(folder, target):
    store.mutate(lambda d: d.update(BIND))
    path = folder if target == "folder" else folder / "pairs.json"
    icacls = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
    subprocess.run([icacls, path, "/grant", "*S-1-1-0:R"], check=True, capture_output=True)
    with pytest.raises(ProviderError):
        store.read()
    with pytest.raises(ProviderError):
        store.mutate(lambda d: d.update(outbound=[outbound()]))


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes and unprivileged symlinks")
def test_private_modes_and_no_links(folder):
    store.identity()
    store.mutate(lambda d: d.update(BIND))
    for path in [folder, *folder.iterdir()]:
        mode = path.stat().st_mode & 0o777
        assert mode == (0o700 if path == folder else 0o600)
        path.chmod(mode | 0o004)
        with pytest.raises(ProviderError):
            if path.name.startswith("identity"):
                store.identity()
            else:
                store.mutate(lambda d: d.update(BIND))
        path.chmod(mode)
    moved = folder.rename(folder.with_name("moved"))
    folder.symlink_to(moved, target_is_directory=True)
    with pytest.raises(ProviderError):
        store.read()
    with pytest.raises(ProviderError):
        store.identity()


def _restart(locked, done):
    from qwen_proxy.code.auth import _try_lock

    fd = os.open(config_dir() / "local-pairing" / "pairs.lock", os.O_RDWR)
    try:
        assert not _try_lock(fd)
    finally:
        os.close(fd)
    locked.set()
    store.mutate(lambda d: d["inbound"].append(inbound()))
    done.send(store.identity()[1])
    done.close()


def test_restart_and_process_serialization():
    fingerprint = store.identity()[1]
    ctx = multiprocessing.get_context("spawn")
    locked = ctx.Event()
    reader, writer = ctx.Pipe(duplex=False)
    child = ctx.Process(target=_restart, args=(locked, writer))

    def change(data):
        child.start()
        assert locked.wait(60)
        data.update(BIND)

    try:
        store.mutate(change)
    finally:
        child.join(60)
        if child.is_alive():
            child.terminate()
            child.join(60)
        writer.close()
    assert child.exitcode == 0 and reader.recv() == fingerprint
    reader.close()
    assert store.read() == dict(BIND, inbound=[inbound()], outbound=[])


def test_listener_presents_the_pinned_leaf(folder):
    context, fingerprint = store.identity()
    assert context.minimum_version >= ssl.TLSVersion.TLSv1_2
    cert = x509.load_pem_x509_certificate((folder / "identity.pem").read_bytes())
    cert.verify_directly_issued_by(cert)
    trust = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    trust.load_verify_locations(cadata=cert.public_bytes(Encoding.PEM).decode())
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = trust.wrap_bio(incoming, outgoing, server_hostname="Neura device")
    server = context.wrap_bio(outgoing, incoming, server_side=True)
    for _ in range(10):
        for side in (client, server):
            try:
                side.do_handshake()
            except ssl.SSLWantReadError:
                pass
        if client.version() and server.version():
            break
    assert client.version() and server.version()
    assert hashlib.sha256(client.getpeercert(binary_form=True)).hexdigest() == fingerprint


@pytest.mark.parametrize("damage", ["missing key", "missing checksum", "both missing", "broken", "substitution"])
def test_identity_cannot_silently_rotate(folder, damage):
    store.identity()
    store.mutate(lambda d: d.update(BIND, inbound=[inbound()]))
    path = folder / "identity.pem"
    if damage in ("missing key", "both missing"):
        path.unlink()
    if damage in ("missing checksum", "both missing"):
        (folder / "identity.sha256").unlink()
    if damage in ("broken", "substitution"):
        path.write_bytes(b"broken" if damage == "broken" else store._generate())
    before = {p: p.read_bytes() for p in folder.iterdir()}
    with pytest.raises(ProviderError):
        store.identity()
    assert {p: p.read_bytes() for p in folder.iterdir()} == before
