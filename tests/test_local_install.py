"""Private runtime provisioning, using fake GitHub releases, wheels and children only."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import stat
import sys
import tarfile
import threading
import traceback
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from qwen_proxy.local import hardware, install, llama_install as llama
from qwen_proxy.local.config import Config
from qwen_proxy.local.install import InstallError, installed_versions, provision


def host(monkeypatch, system, machine):
    python = SimpleNamespace(platform=system, executable=sys.executable, prefix=sys.prefix,
                             version_info=(3, 12), maxsize=2**63 - 1)
    monkeypatch.setattr(install, "sys", python)
    monkeypatch.setattr(llama, "sys", python)
    monkeypatch.setattr(install, "platform", SimpleNamespace(machine=lambda: machine))
    default = "metal" if system == "darwin" else "cpu"
    monkeypatch.setattr(hardware, "detect", lambda: {"recommended_accelerator": default})


def zipped(*names, symlink=False):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name in names:
            item = zipfile.ZipInfo(name)
            if symlink:
                item.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(item, b"binary")
    return out.getvalue()


def tarred(lib, alias, target):
    out = io.BytesIO()
    with tarfile.open(mode="w:gz", fileobj=out) as tar:
        for name in ("llama-server", lib):
            member = tarfile.TarInfo("llama-b13810/" + name)
            member.size = 6
            tar.addfile(member, io.BytesIO(b"binary"))
        member = tarfile.TarInfo("llama-b13810/" + alias)
        member.type, member.linkname = tarfile.SYMTYPE, target
        tar.addfile(member)
    return out.getvalue()


class Response:
    def __init__(self, body=b"", location=None):
        self.status = 302 if location else 200
        self.headers = {"Location": location} if location else {}
        self.content = self
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()

    async def iter_chunked(self, size):
        yield self.body[:32]
        yield self.body[32:]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


class GitHub:
    def __init__(self, root):
        self.root = root
        self.urls, self.progress, self.headers = [], [], []
        self.replies = {llama._API + "?per_page=5": []}
        self.release = self.publish()
        self.add(llama._CPU, zipped("llama-server.exe", "llama.dll", "llama-cli.exe"))

    def publish(self, tag="b13810", preview=False):
        self.release = dict(tag_name=tag, draft=False, prerelease=preview, published_at="today",
                            target_commitish="f" * 40, assets=[])
        self.replies[llama._API + "/latest"] = self.release
        return self.release

    def add(self, build, data, *, runtime=False):
        tag = self.release["tag_name"]
        name = f"llama-{tag}-bin-{build}"
        if runtime:
            name = "cudart-llama-bin-" + build if build.endswith(".zip") else "cudart-" + name
        url = f"{llama._DOWNLOAD}/{tag}/{name}"
        asset = dict(name=name, state="uploaded", size=len(data), browser_download_url=url,
                     digest="sha256:" + hashlib.sha256(data).hexdigest())
        self.release["assets"].append(asset)
        self.replies[url] = data
        return asset

    def __call__(self, **options):
        assert not options["trust_env"] and not options["auto_decompress"]
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def get(self, url, *, allow_redirects, headers):
        assert not allow_redirects
        self.headers.append(headers)
        self.urls.append(str(url))
        if str(url) not in self.replies:
            pytest.fail(f"unexpected request: {url}")
        body = self.replies[str(url)]
        return body if isinstance(body, Response) else Response(body)

    async def start(self, *, update=False, auto=True, **kwargs):
        return await provision("llama", self.root, update=update, auto_update=auto,
                               progress=self.progress.append, **kwargs)


@pytest.fixture
def github(tmp_path, monkeypatch):
    host(monkeypatch, "win32", "AMD64")
    (tmp_path / "System32").mkdir()
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    fake = GitHub(tmp_path / "llama")
    monkeypatch.setattr(llama.aiohttp, "ClientSession", fake)
    return fake


async def test_activate_only_after_ready_and_weekly_updates(github):
    marker = github.root / "current"
    first = await github.start()
    assert first.executable.read_bytes() == b"binary" and not first.previous and not marker.exists()
    assert not first.executable.with_name("llama-cli.exe").exists()
    first.commit()
    github.urls.clear()
    assert (await github.start()).version == "b13810"
    os.utime(github.root / "checked", (1, 1))
    assert (await github.start(auto=False)).version == "b13810"
    assert not github.urls
    github.publish("b13811")
    github.add(llama._CPU, zipped("llama-server.exe"))
    second = await github.start()
    assert second.previous == first and second.executable != first.executable
    # Failed launch: the worker uses previous instead of committing the new candidate.
    second.previous.commit()
    assert (await github.start()).executable == first.executable
    retry = await github.start(update=True, auto=False)
    retry.commit()
    assert (await github.start()).version == "b13811" and first.executable.exists()


async def test_activation_failure_preserves_active_runtime(github, monkeypatch):
    initial = await github.start()
    initial.commit()
    github.publish("b13811")
    github.add(llama._CPU, zipped("llama-server.exe"))
    staged = await github.start(update=True)

    def fail(*args):
        raise PermissionError("SECRET")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(InstallError, match="activate"):
        staged.commit()
    assert (await github.start()).executable == initial.executable


async def test_prerelease_only_until_stable_supports_muse(github, monkeypatch):
    monkeypatch.setattr(hardware, "detect", lambda: {"recommended_accelerator": "vulkan"})
    config = Config(vision=True, tools=False)
    build = github.publish(preview=True)
    github.add(llama._VULKAN, zipped("llama-server.exe", "ggml-vulkan.dll"))
    stable = github.publish("v1.2.0")
    link = "**Nightly build:** [{0}](https://github.com/ggml-org/llama.cpp/releases/tag/{0})"
    stable["body"] = link.format("b13368")
    github.replies[llama._API + "?per_page=5"] = [dict(build, draft=True, tag_name="b13812"),
                                                  dict(build, assets=[], tag_name="b13811"), build]
    first = await github.start(config=config)
    assert "prerelease" in first.notice and first.version == "b13810"
    assert github.urls[-1].endswith("win-vulkan-x64.zip")
    first.commit()
    assert (await github.start(config=config)).notice == first.notice
    stable["body"] = link.format("b13810")
    github.replies[llama._API + "/tags/b13810"] = build
    github.urls.clear()
    assert not (await github.start(update=True)).notice
    assert not any("per_page" in url for url in github.urls)
    build["target_commitish"] = "other"
    assert "Update failed" in (await github.start(update=True)).notice


async def test_driver_files_alone_are_not_hardware_evidence(github, tmp_path):
    for driver in ("vulkan-1.dll", "nvcuda.dll"):
        (tmp_path / "System32" / driver).touch()
    assert llama.backend("auto") == "win32:cpu"
    await github.start()
    assert github.urls[-1].endswith(llama._CPU)


async def test_cuda_requires_both_verified_archives(github, monkeypatch):
    monkeypatch.setattr(hardware, "detect", lambda: {"recommended_accelerator": "cuda"})
    github.add(llama._CUDA, zipped("llama-server.exe", "ggml-cuda.dll"))
    github.add(llama._VULKAN, zipped("llama-server.exe", "ggml-vulkan.dll"))
    with pytest.raises(InstallError) as error:
        await github.start(accelerator="cuda")
    assert error.value.code == "local_build" and not any(u.endswith(".zip") for u in github.urls)
    runtime = github.add(llama._CUDA, zipped("cudart64_12.dll", "cublas64_12.dll", "cublasLt64_12.dll"), runtime=True)
    result = await github.start()
    assert result.executable.with_name("cublasLt64_12.dll").exists()
    assert github.urls[-1].endswith("cudart-llama-bin-win-cuda-12.4-x64.zip")
    runtime["digest"] = "sha256:" + "f" * 64
    with pytest.raises(InstallError, match="SHA-256"):
        await github.start()


@pytest.mark.parametrize("system,machine,build,lib,alias", [
    ("linux", "x86_64", "ubuntu-x64.tar.gz", "libllama.so.1.2.0", "libllama.so.1"),
    ("darwin", "arm64", "macos-arm64.tar.gz", "libllama.1.2.0.dylib", "libllama.1.dylib"),
])
async def test_unix_soname_copied_not_linked(github, monkeypatch, system, machine, build, lib, alias):
    host(monkeypatch, system, machine)
    github.add(build, tarred(lib, alias, lib))
    result = await github.start(accelerator="metal" if system == "darwin" else "cpu")
    if system == "darwin":
        assert github.urls[-1].endswith("/llama-b13810-bin-macos-arm64.tar.gz")
    copied = result.executable.with_name(alias)
    assert not copied.is_symlink() and copied.read_bytes() == b"binary"
    assert os.access(result.executable, os.X_OK)
    github.publish()
    github.add(build, tarred(lib, alias, "../" + lib))
    with pytest.raises(InstallError):
        await github.start()


@pytest.mark.parametrize("name,link", [("../escaped", False), ("C:/temp/foo", False), ("..\\x.dll", False),
                                        ("a:ads.dll", False), ("CON.dll", False), ("link.dll", True)])
async def test_no_unsafe_archive_members(github, name, link):
    github.publish()
    github.add(llama._CPU, zipped("llama-server.exe", name, symlink=link))
    with pytest.raises(InstallError):
        await github.start()
    assert not (github.root / "escaped").exists() and not (github.root / "a").exists()


@pytest.mark.parametrize("damage", ["oversize", "short", "digest", "missing", "url", "redirect", "expansion"])
async def test_verification_before_extraction_and_safe_update_failure(github, monkeypatch, damage):
    active = await github.start()
    active.commit()
    github.publish("b13811")
    asset = github.add(llama._CPU, zipped("llama-server.exe"))
    if damage == "oversize":
        asset["size"] -= 1
    elif damage == "short":
        asset["size"] += 1
    elif damage == "digest":
        asset["digest"] = "sha256:" + "0" * 64
    elif damage == "missing":
        del asset["digest"]
    elif damage == "url":
        asset["browser_download_url"] = "https://SECRET.invalid/"
    elif damage == "redirect":
        github.replies[asset["browser_download_url"]] = Response(location="https://SECRET.invalid/")
    else:
        monkeypatch.setattr(llama, "_EXPANDED", 4)
    if damage != "expansion":
        monkeypatch.setattr(llama, "_unzip", lambda *a: pytest.fail("unverified extraction"))
    result = await github.start(update=True)
    assert result.executable == active.executable and not result.previous
    assert "Update failed" in result.notice and "SECRET" not in repr((result, github.progress))
    assert not (github.root / "b").exists()
    github.urls.clear()
    assert (await github.start()).version == "b13810" and not github.urls


async def test_cancel_download_keeps_previous_and_resumes_verified_prefix(github):
    active = await github.start()
    active.commit()
    started = asyncio.Event()

    url = github.urls[-1]
    data = github.replies[url]

    class Slow(Response):
        async def iter_chunked(self, size):
            yield data[:4]
            started.set()
            await asyncio.Future()

    github.replies[github.urls[-1]] = Slow()
    task = asyncio.create_task(github.start(update=True))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not (github.root / "b").exists()
    assert (await github.start()).executable == active.executable
    partial, = github.root.glob("*.part")
    assert partial.read_bytes() == data[:4]
    response = Response(data[4:])
    response.status = 206
    response.headers = {"Content-Range": f"bytes 4-{len(data) - 1}/{len(data)}"}
    github.replies[url] = response
    candidate = await github.start(update=True)
    assert github.headers[-1] == {"Range": "bytes=4-"}
    assert candidate.previous == active and not partial.exists()


async def test_signed_redirect_and_cancel_during_unpack(github, monkeypatch):
    url = github.release["assets"][0]["browser_download_url"]
    signed = "https://release-assets.githubusercontent.com/asset?sig=SECRET%2F"
    github.replies[signed] = github.replies[url]
    github.replies[url] = Response(location=signed)
    started, stopped = threading.Event(), threading.Event()

    def unpack(stop, *args):
        started.set()
        assert stop.wait(10)
        stopped.set()

    monkeypatch.setattr(llama, "_unzip", unpack)
    task = asyncio.create_task(github.start())
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set() and not (github.root / "a").exists() and "SECRET" not in str(github.progress)


async def test_refuse_to_clear_unowned_directory(github):
    slot = github.root / "a"
    slot.mkdir(parents=True)
    (slot / "mine").touch()
    with pytest.raises(InstallError):
        await github.start()
    assert (slot / "mine").exists() and not github.urls


async def test_unmarked_active_slot_can_be_replaced_but_never_deleted(github, tmp_path):
    initial = await github.start()
    initial.commit()
    initial.executable.with_name(".managed").unlink()
    assert installed_versions(tmp_path) == {}
    replacement = await github.start(auto=False)
    assert replacement.previous is None and initial.executable.exists()
    replacement.commit()
    failed = await github.start(update=True)
    assert failed.executable == replacement.executable and "Update failed" in failed.notice
    assert initial.executable.exists()


async def test_refuse_linked_slot_even_with_marker(github, tmp_path):
    result = await github.start()
    result.commit()
    slot = result.executable.parent
    parked = tmp_path / "other"
    slot.rename(parked)
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(parked), str(slot))
    else:
        slot.symlink_to(parked, target_is_directory=True)
    with pytest.raises(InstallError):
        await github.start()
    assert (parked / result.executable.name).exists()


@pytest.fixture
def packages(monkeypatch):
    host(monkeypatch, "darwin", "arm64")
    for name in ("QWEN_PROXY_KEY", "HF_TOKEN", "PYTHONPATH", "PIP_EXTRA_INDEX_URL"):
        monkeypatch.setenv(name, "SECRET")
    children = SimpleNamespace(commands=[], failure=False, stall=False, entered=threading.Event(), killed=[], exited=[])

    class Child:
        pid = 123
        returncode = None

        def __init__(self, args, *, env, cwd, stdin, stdout, stderr, start_new_session):
            assert "SECRET" not in str(env) and env["PIP_CONFIG_FILE"] == os.devnull
            assert Path(env["HOME"]).parent == cwd and start_new_session
            assert stdin == stdout == stderr == install.subprocess.DEVNULL
            assert args[1:3] == ["-I", "-m"]
            children.commands.append(args)
            if args[3] == "venv":
                assert args[0] == sys.executable and args[-2:] == ["--copies", str(cwd)]
                (cwd / "bin").mkdir()
                (cwd / "pyvenv.cfg").touch()
                (cwd / "bin/python").write_bytes(b"python")
                (cwd / "bin/python").chmod(0o700)
                self.returncode = 0
            else:
                assert args[0] == str(cwd / "bin/python") and args[3] == "pip"
                assert "--isolated" in args and "--only-binary=:all:" in args and "--require-virtualenv" in args
                if "download" in args:
                    assert args[args.index("--index-url") + 1] == "https://pypi.org/simple"
                    assert args[args.index("--dest") + 1] == str(cwd / ".wheels")
                    (cwd / ".wheels").mkdir()
                else:
                    assert "install" in args and "--no-index" in args
                    assert args[args.index("--find-links") + 1] == str(cwd / ".wheels")
                    package = "mlx_vlm-0.8.6" if args[-1].startswith("mlx-vlm") else "vllm-0.36.0"
                    site = cwd / "lib/python3.12/site-packages"
                    (site / f"{package}.dist-info").mkdir(parents=True)
                    module = site / package.split("-")[0]
                    module.mkdir()
                    (module / "__init__.py").touch()
                if children.stall:
                    (Path(env["TMPDIR"]) / "wheel.whl").write_bytes(b"wheel")
                    children.entered.set()
                else:
                    self.returncode = int(children.failure)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            children.exited.append(self.pid)

        def poll(self):
            return self.returncode

    monkeypatch.setattr(install, "subprocess", SimpleNamespace(Popen=Child, DEVNULL=-3))
    monkeypatch.setattr(install, "signal", SimpleNamespace(SIGKILL=9))
    monkeypatch.setattr(os, "killpg", lambda pid, sig: children.killed.append((pid, sig)), raising=False)
    return children


@pytest.mark.parametrize("engine,package,version", [("vllm", "vllm>=0.36.0", "0.36.0"), ("mlx", "mlx-vlm>=0.8.6", "0.8.6")])
async def test_private_python_wheels(packages, tmp_path, monkeypatch, engine, package, version):
    if engine == "vllm":
        host(monkeypatch, "linux", "x86_64")
        monkeypatch.setattr(hardware, "detect", lambda: {"recommended_accelerator": "cuda"})
    root = tmp_path / engine
    result = await provision(engine, root, update=False, auto_update=False, progress=lambda m: None,
                             config=Config(preset="qwen4-35b-a3b"))
    assert result.version == version and result.executable == root / "a/bin/python"
    assert packages.commands[-2][-1] == packages.commands[-1][-1] == package
    assert not (result.executable.parent.parent / ".wheels").exists()
    result.commit()
    assert installed_versions(tmp_path) == {engine: version}
    packages.failure = True
    failed = await provision(engine, root, update=True, auto_update=False, progress=lambda m: None)
    assert "Python 3.12" in failed.notice and failed.executable == result.executable
    assert not (root / "b").exists() and not packages.killed


async def test_python_download_timeout_is_not_install_timeout(packages, tmp_path):
    with pytest.raises(InstallError) as error:
        await provision("mlx", tmp_path, update=False, auto_update=False, progress=lambda m: None,
                        config=Config(download_timeout=0))
    assert error.value.code == "local_download" and len(packages.commands) == 1
    assert "venv" in packages.commands[0] and not (tmp_path / "a").exists()


async def test_oversized_wheels_reap_installer(packages, tmp_path, monkeypatch):
    packages.stall = True
    monkeypatch.setattr(install, "_WHEEL_LIMIT", 4)
    with pytest.raises(InstallError, match="too large"):
        await asyncio.wait_for(provision("mlx", tmp_path, update=False, auto_update=False, progress=lambda m: None), 5)
    assert packages.killed == [(123, 9)] and not (tmp_path / "a").exists()


async def test_cancel_during_pip_reaps_before_removal(packages, tmp_path):
    packages.stall = True
    task = asyncio.create_task(provision("mlx", tmp_path, update=False, auto_update=False, progress=lambda m: None))
    assert await asyncio.to_thread(packages.entered.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert packages.killed == [(123, 9)] and packages.exited == [123, 123]
    assert not (tmp_path / "a").exists()


async def test_platform_and_python_failures_are_safe(packages, tmp_path, monkeypatch):
    with pytest.raises(InstallError, match="NVIDIA"):
        await provision("vllm", tmp_path, update=False, auto_update=False, progress=lambda m: None)
    host(monkeypatch, "linux", "x86_64")
    with pytest.raises(InstallError, match="Apple Silicon"):
        await provision("mlx", tmp_path, update=False, auto_update=False, progress=lambda m: None)
    install.sys.version_info = (3, 10)
    monkeypatch.setattr(hardware, "detect", lambda: {"recommended_accelerator": "cuda"})
    with pytest.raises(InstallError, match="Python 3.11"):
        await provision("vllm", tmp_path, update=False, auto_update=False, progress=lambda m: None)
    assert not packages.commands

    def fail(*args, **kwargs):
        raise OSError("SECRET")

    install.sys.version_info = (3, 12)
    monkeypatch.setattr(install.subprocess, "Popen", fail)
    with pytest.raises(InstallError) as exc:
        await provision("vllm", tmp_path, update=False, auto_update=False, progress=lambda m: None)
    assert "SECRET" not in "".join(traceback.format_exception(exc.value))


async def test_text_accepts_stable_but_vision_cannot_reuse_or_roll_back(github, tmp_path):
    stable = github.publish("b13368", preview=True)
    github.add(llama._CPU, zipped("llama-server.exe"))
    github.replies[llama._API + "/tags/b13368"] = stable
    semver = github.publish("v1.2.0")
    semver["body"] = "**Nightly build:** [b13368](https://github.com/ggml-org/llama.cpp/releases/tag/b13368)"
    first = await github.start(config=Config(vision=False, tools=False))
    assert not first.notice and first.version == "b13368"
    assert installed_versions(tmp_path) == {}
    first.commit()
    assert installed_versions(tmp_path) == {"llama": "b13368"}
    vision = Config(vision=True, tools=False)
    with pytest.raises(InstallError) as error:
        await github.start(config=vision, auto=False)
    assert error.value.code == "local_build"
    assert installed_versions(tmp_path) == {"llama": "b13368"}
    github.publish("b13810")
    github.add(llama._CPU, zipped("llama-server.exe"))
    staged = await github.start(config=vision, auto=False)
    assert staged.version == "b13810" and not staged.previous
    assert first.executable.exists() and installed_versions(tmp_path) == {"llama": "b13368"}
    staged.commit()
    assert installed_versions(tmp_path) == {"llama": "b13810"}


@pytest.mark.parametrize("feature", ["tools", "structured"])
async def test_feature_minimum_forwarded(github, monkeypatch, feature):
    first = await github.start()
    first.commit()

    def minimum(engine, config, *, tools, structured):
        assert (tools, structured) == (feature == "tools", feature == "structured")
        return "b14000"

    monkeypatch.setattr(install.compatibility, "minimum", minimum)
    with pytest.raises(InstallError) as error:
        await github.start(config=Config(tools=feature == "tools", structured=feature == "structured"))
    assert error.value.code == "local_build"


async def test_switch_backend_and_repair_missing_dependency(github, tmp_path):
    original = await github.start(accelerator="cpu")
    original.commit()
    with pytest.raises(InstallError) as error:
        await github.start(accelerator="vulkan")
    assert error.value.code == "local_build" and original.executable.exists()
    github.add(llama._VULKAN, zipped("llama-server.exe", "ggml-vulkan.dll"))
    gpu = await github.start(accelerator="vulkan")
    assert not gpu.previous and gpu.executable != original.executable
    gpu.commit()
    gpu.executable.with_name("ggml-vulkan.dll").unlink()
    assert installed_versions(tmp_path) == {}
    repaired = await github.start(accelerator="vulkan", auto=False)
    assert not repaired.previous and repaired.executable.with_name("ggml-vulkan.dll").is_file()
    assert (github.root / "current").read_text() == gpu.executable.parent.name
    repaired.commit()
    assert installed_versions(tmp_path) == {"llama": "b13810"}


async def test_prefer_compatible_stable_and_filter_drafts_and_old_builds(github):
    preview = github.publish("b14000", preview=True)
    github.add(llama._CPU, zipped("llama-server.exe"))
    stable = github.publish("b13737")
    github.add(llama._CPU, zipped("llama-server.exe"))
    github.publish("b13368")
    recent = [dict(preview, draft=True), dict(preview, published_at=None), dict(preview, tag_name="main"),
              dict(stable, tag_name="b13736"), preview]
    github.replies[llama._API + "?per_page=5"] = recent + [stable]
    config = Config(preset="nemochonk-nano-95b", tools=False)
    result = await github.start(config=config)
    assert result.version == "b13737" and not result.notice
    github.replies[llama._API + "?per_page=5"] = recent[:-1]
    with pytest.raises(InstallError) as error:
        await github.start(config=config)
    assert error.value.code == "local_build"
    github.replies[llama._API + "?per_page=5"] = recent
    preview = await github.start(config=config)
    assert "prerelease" in preview.notice
    preview.commit()
    github.publish("b13368")
    github.add(llama._CPU, zipped("llama-server.exe"))
    github.urls.clear()
    text = await github.start(config=Config(preset="qwen4-35b-a3b"), auto=False)
    assert text == preview and not github.urls


async def test_lower_feature_floor_never_downgrades_activated_preview(github):
    build = github.publish("b14000", preview=True)
    github.add(llama._CPU, zipped("llama-server.exe"))
    github.replies[llama._API + "?per_page=5"] = [build]
    first = await github.start(config=Config(tools=True), auto=False)
    first.commit()
    github.publish("b13368")
    github.add(llama._CPU, zipped("llama-server.exe"))
    github.urls.clear()
    text = Config(tools=False)
    assert await github.start(config=text, auto=False) == first
    assert await github.start(config=text) == first
    assert not github.urls
    github.replies[llama._API + "?per_page=5"] = []
    update = await github.start(config=text, update=True)
    assert update.executable == first.executable and "Update failed" in update.notice
    github.publish("b14001")
    github.add(llama._CPU, zipped("llama-server.exe"))
    newer = await github.start(config=text, update=True)
    assert newer.version == "b14001" and not newer.notice and newer.previous == first


def archive(folder, names):
    out = io.BytesIO()
    with tarfile.open(mode="w:gz", fileobj=out) as tar:
        for name in names:
            member = tarfile.TarInfo(folder + "/" + name)
            member.size = 6
            tar.addfile(member, io.BytesIO(b"binary"))
    return out.getvalue()


async def test_linux_cuda_official_separate_runtime_archive(github, monkeypatch):
    host(monkeypatch, "linux", "x86_64")
    github.add(llama._LINUX_CUDA, archive("llama-b13810", ["llama-server", "libggml-cuda.so"]))
    libs = ["libcudart.so.12", "libcublas.so.12", "libcublasLt.so.12"]
    folder = "cudart-llama-b13810-bin-ubuntu-cuda-12.8-x64"
    github.add(llama._LINUX_CUDA, archive(folder, libs), runtime=True)
    result = await github.start(accelerator="cuda")
    assert github.urls[-1].endswith(folder + ".tar.gz")
    assert all(result.executable.with_name(name).is_file() for name in libs)


async def test_linux_amd_rocm_missing_service_must_choose_vulkan(github, monkeypatch):
    host(monkeypatch, "linux", "x86_64")
    monkeypatch.setattr(hardware, "detect", lambda: {"recommended_accelerator": "rocm"})
    github.add("ubuntu-vulkan-x64.tar.gz", archive("llama-b13810", ["llama-server", "libggml-vulkan.so"]))
    with pytest.raises(InstallError) as error:
        await github.start()
    assert error.value.code == "local_build"
    assert not any(url.endswith(".tar.gz") for url in github.urls)
    gpu = await github.start(accelerator="vulkan")
    assert gpu.executable.with_name("libggml-vulkan.so").exists()


async def test_wrong_platform_is_not_a_missing_build(github):
    with pytest.raises(InstallError) as error:
        await github.start(accelerator="rocm")
    assert error.value.code == "local_accelerator" and not github.urls


@pytest.mark.parametrize("bad_range", [False, True])
async def test_stall_retry_and_range_validation(github, bad_range):
    url = github.release["assets"][0]["browser_download_url"]
    data = github.replies[url]

    class Stalled(Response):
        async def iter_chunked(self, size):
            yield data[:16]
            # A 200 means the server ignored Range. A 206 must match the saved prefix.
            response = Response(data)
            if bad_range:
                response.status = 206
                response.headers = {"Content-Range": f"bytes 0-{len(data) - 1}/{len(data)}"}
            github.replies[url] = response
            raise asyncio.TimeoutError("SECRET")

    github.replies[url] = Stalled()
    if bad_range:
        with pytest.raises(InstallError) as error:
            await github.start()
        assert error.value.code == "local_download"
    else:
        assert (await github.start()).executable.exists()
        assert any("100%" in line for line in github.progress)
    assert github.headers[-1] == {"Range": "bytes=16-"}
    assert "Retrying" in str(github.progress) and "SECRET" not in str(github.progress)


async def test_timeouts_are_independent_and_fail_closed(github):
    with pytest.raises(InstallError) as download:
        await github.start(config=Config(download_timeout=0))
    assert download.value.code == "local_download" and not github.urls
    with pytest.raises(InstallError) as extraction:
        await github.start(config=Config(install_timeout=0))
    assert extraction.value.code == "local_install" and github.urls
    assert not (github.root / "a").exists()
