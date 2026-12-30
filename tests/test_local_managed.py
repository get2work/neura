"""Real process groups, lease and loopback; fake installer and no model weights."""

from __future__ import annotations

import asyncio
import io
import itertools
import os
import runpy
import socket
import sys
import threading
import traceback
from pathlib import Path
from types import SimpleNamespace

import pytest

from qwen_proxy.local import hardware, install, managed, planning, process
from qwen_proxy.local.config import Config
from qwen_proxy.local.install import Installed
from qwen_proxy.local.service import LocalService
from qwen_proxy.providers.errors import ProviderError

_CONFIG = Config(mode="managed", context=4096, concurrency=3, max_tokens=333, auto_update=True)
_SERVER = r'''
import json, os, subprocess, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

fail, port, model, name, *args = sys.argv[1:]
if fail == 'tree':
    subprocess.Popen([sys.executable, '-I', '-c', Path('server.py').read_text(), 'leaf', port, model, name])
    while not Path('exit').exists():
        time.sleep(.01)
    sys.exit(1)
if fail == 'crash':
    sys.exit('SECRET CHILD ERROR')
if fail == 'memory':
    sys.exit('SECRET CUDA out of memory')
if name == 'LLAMA_API_KEY':
    if fail == 'b13368':
        verbosity = args[args.index('--verbosity') + 1] if '--verbosity' in args else '3'
        if verbosity == '4':
            if '--device' not in args or args[args.index('--device') + 1] != 'none':
                sys.stderr.buffer.write(b'load_tensors: offloaded 41/42 layers to GPU\r\n'
                                        b'load_tensors:      Vulkan0 model buffer size = 20123.45 MiB\r\n')
            sys.stderr.buffer.write(b'load_tensors:   CPU_Mapped model buffer size =   123.45 MiB\r\n')
            sys.stderr.buffer.flush()
    elif fail == 'host':
        print('ggml_vulkan: Vulkan0: SECRET', file=sys.stderr)
        print('load_tensors: offloaded 41/41 layers to GPU', file=sys.stderr)
        print('load_tensors: Vulkan_Host model buffer size = 123.45 MiB', file=sys.stderr, flush=True)
    elif fail in ('cpu', 'offline'):
        print('load_tensors: CPU_Mapped model buffer size = 103.10 MiB', flush=True)
    elif fail != 'unknown':
        print('load_tensors: offloaded 23/25 layers to GPU')
        print('load_tensors:      Vulkan0 model buffer size = 7234.35 MiB')
        print('llama_context: n_batch               = 768', flush=True)
elif name == 'VLLM_API_KEY':
    print('INFO 12-21 [core.py:33] Initializing a V1 LLM engine with config: dtype=fp16, device_config=cuda, ...')
    print('INFO 12-21 [gpu/model_runner.py:2345] Model loading took 15.4 GiB memory and 1.0 seconds', flush=True)
else:
    print('mlx: Metal operation completed on default GPU', file=sys.stderr, flush=True)
key = os.environ[name]
class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['content-length'])))
        assert self.headers.get('Authorization') == 'Bearer ' + key and self.path == '/v1/chat/completions'
        assert body['model'] == model and body['max_tokens'] <= 16 and not body['stream']
        assert (fail == 'offline') == Path('../current').exists()
        Path('smoked').touch()
        if fail == 'smoke-stall':
            time.sleep(60)
        msg = dict(role='assistant', content='' if fail == 'empty' else 'OK')
        self.send_response(500 if fail == 'smoke' else 200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(dict(choices=[dict(message=msg, finish_reason='stop')])).encode())

    def do_GET(self):
        if self.path not in ('/v1/models', '/health', '/props'):
            self.send_error(404)
            return
        if not Path('loading').exists():
            Path('loading').touch()
            self.send_error(503)
            return
        if fail != 'open' and self.headers.get('Authorization') != 'Bearer ' + key:
            self.send_error(401)
            return
        Path('reached').touch()
        if fail == 'stalled':
            time.sleep(60)
        if self.path == '/health':
            value = dict(status='ok', model_ready=True, loaded_model=model, preload_failures={'text': 'SECRET'} if fail == 'load' else {},
                         configured_context_limit=128 if fail == 'context' else 4096,
                         continuous_batching_enabled=fail != 'rotate', apc_enabled=os.getenv('APC_ENABLED') == '1',
                         effective_context_limit=2048 if fail == 'capped' else 4096)
        elif self.path == '/props':
            assert name == 'LLAMA_API_KEY'
            value = dict(total_slots=1 if fail == 'slots' else 3, model_path='SECRET',
                         model_alias='SECRET' if fail == 'alias' else model,
                         default_generation_settings=dict(n_ctx=2048 if fail == 'capped' else 4096))
        else:
            entry = dict(id='SECRET' if fail == 'wrong' else model, loaded=fail != 'cached',
                         max_model_len=2048 if fail == 'capped' else 4096, meta={'n_ctx': 4096})
            if fail == 'text':
                entry['architecture'] = {'input_modalities': ['text']}
            value = dict(data=[entry])
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        if name != 'VLLM_API_KEY' or self.path != '/health':
            self.wfile.write(b'SECRET' if fail == 'invalid' else json.dumps(value).encode())

HTTPServer(('127.0.0.1', int(port)), Handler).serve_forever()
'''


def _arg(argv, name):
    return argv[argv.index(name) + 1]


@pytest.fixture
def fake(monkeypatch, tmp_path):
    for name in ("HF_TOKEN", "VLLM_API_KEY", "LLAMA_API_KEY", "QWEN_PROXY_KEY", "PYTHONPATH", "HTTPS_PROXY",
                 "MLX_TRUST_REMOTE_CODE", "HF_ENDPOINT", "LLAMA_ARG_MODEL"):
        monkeypatch.setenv(name, "SECRET")
    cache = tmp_path / "weights"
    monkeypatch.setenv("HF_HUB_CACHE", str(cache))
    monkeypatch.delenv("LLAMA_CACHE", raising=False)
    monkeypatch.setattr(managed, "_POLL", .01)
    state = SimpleNamespace(calls=[], installs=[], fail="", progress=[], cache=cache,
                            spawning=threading.Event(), release=threading.Event())
    real = process.launch

    async def provision(engine, root, *, update, auto_update, progress, config, accelerator):
        assert (root / "lock").is_file()
        state.installs.append((engine, update, auto_update, root))
        if state.fail == "install":
            raise OSError("SECRET")
        if state.fail == "provision":
            await asyncio.Event().wait()
        active = Installed(root / "a" / "fake", "b19998", notice="old") if update else None
        version = {"llama": "b19999", "vllm": "0.36.0", "mlx": "0.8.6"}[engine]
        if state.fail == "b13368":
            version = "b13368"
        if state.fail == "too-old":
            version = "0.8.5"
        return Installed(root / "b" / "fake", version, active, "candidate", root / "b")

    async def prepare(config, engine, root, *, progress, offline=False):
        state.offline = offline
        if state.fail == "weights":
            raise managed.WeightError("local_download", "Download failed.")
        return SimpleNamespace(model=cache, projector=cache / "mmproj.gguf" if config.vision else None,
                               revision="SECRET" if state.fail == "revision" else "a" * 40)

    def launch(argv, cwd, env, evidence):
        if state.fail == "spawn":
            raise OSError("SECRET")
        engine = cwd.parent.name
        slot = Path(argv[0]).parent.name
        failure = state.fail if slot == "b" else ""
        name = {"mlx": "MLX_VLM_SERVER_API_KEY", "llama": "LLAMA_API_KEY", "vllm": "VLLM_API_KEY"}[engine]
        model = _arg(argv, {"mlx": "--model", "llama": "--alias", "vllm": "--served-model-name"}[engine])
        port = _arg(argv, "--port")
        if failure == "tree":
            (cwd / "server.py").write_text(_SERVER)
        args = argv[1:] if failure == "b13368" else []
        child = real([sys.executable, "-I", "-c", _SERVER, failure, port, model, name, *args], cwd, env, evidence)
        state.calls.append(SimpleNamespace(argv=argv, cwd=cwd, env=env, port=int(port), model=model, key=env[name],
                                           child=child, slot=slot))
        if failure == "during-spawn":
            state.spawning.set()
            state.release.wait(60)
        return child

    monkeypatch.setattr(managed, "provision", provision)
    monkeypatch.setattr(managed, "prepare", prepare)
    monkeypatch.setattr(process, "launch", launch)
    yield state
    state.release.set()
    for call in state.calls:
        if call.cwd.exists():
            call.child.stop()
            pytest.fail("managed child not cleaned up")


async def _until(predicate):
    async def waiting():
        while not predicate():
            await asyncio.sleep(.01)
    await asyncio.wait_for(waiting(), 60)


def _listens(port):
    with socket.socket() as sock:
        sock.settimeout(.2)
        return sock.connect_ex(("127.0.0.1", port)) == 0


@pytest.mark.parametrize("engine", ["llama", "mlx", "vllm"])
async def test_private_launch_and_activation(fake, engine):
    worker = managed.Managed()
    try:
        device = {"mlx": "metal", "llama": "vulkan", "vllm": "cuda"}[engine]
        await worker.start(_CONFIG, engine, accelerator=device, progress=fake.progress.append)
        assert worker.verified and worker.accelerator == device
        call, = fake.calls
        argv = call.argv
        root = managed.settings.config_dir() / "local-inference" / engine
        assert fake.installs == [(engine, False, True, root)]
        assert (root / "current").read_text().strip() == "b" and worker.version and worker.notice == "candidate"
        assert worker.running and worker.url == f"http://127.0.0.1:{call.port}/v1"
        assert worker.model == call.model and worker.api_key == call.key and len(worker.api_key) > 30
        assert call.key not in str(argv) + str(fake.progress) and "SECRET" not in str(call.env)
        assert call.env["HF_HUB_OFFLINE"] == "1" and call.env["HF_HUB_DISABLE_IMPLICIT_TOKEN"] == "1"
        assert (call.cwd / "smoked").exists()
        assert worker.revision == "a" * 40 and worker.requested["context"] == worker.effective["context"] == 4096
        assert worker.effective["accelerator"] == device
        public = str((worker.requested, worker.effective, worker.revision))
        assert all(value not in public for value in (call.model, call.key, str(call.cwd), worker.url, "SECRET", "--"))
        assert _arg(argv, "--host") == "127.0.0.1" and "--trust-remote-code" not in argv
        if engine == "llama":
            assert "--no-log-prefix" in argv and "--no-log-timestamps" in argv
            assert _arg(argv, "-m") == str(fake.cache) and "--offline" in argv and "-hf" not in argv
            assert _arg(argv, "--parallel") == "3" and _arg(argv, "--ctx-size") == "12288"
            assert "--no-context-shift" in argv and "--no-kv-unified" in argv
            assert _arg(argv, "--kv-unified-per-slot") == "4096"
            assert worker.effective == dict(context=4096, concurrency=3, batch=768, gpu_layers=23,
                                            gpu_layers_total=25, accelerator="vulkan")
            assert _arg(argv, "--n-predict") == "333" and "--no-mmproj" in argv and "--n-gpu-layers" not in argv
        else:
            assert "--verbosity" not in argv
            assert argv[1] == "-I" and _arg(argv, "--model") == str(fake.cache)
            assert _arg(argv, "--max-num-seqs") == "3"
            if engine == "mlx":
                assert Path(argv[2]).samefile(managed.evidence.__file__) and worker.model == str(fake.cache)
                assert _arg(argv, "--max-kv-size") == "4096" and _arg(argv, "--max-tokens") == "333"
            else:
                assert argv[3] == "vllm.entrypoints.openai.api_server" and "--language-model-only" in argv
                assert _arg(argv, "--max-model-len") == "4096" and _arg(argv, "--load-format") == "safetensors"
                assert "--enable-auto-tool-choice" in argv and _arg(argv, "--tool-call-parser") == "muse_glimmer"
        with pytest.raises(ProviderError, match="lock"):
            await managed.Managed().start(_CONFIG, engine, progress=fake.progress.append)
        assert len(fake.installs) == 1
    finally:
        await asyncio.gather(worker.stop(), worker.stop())
    assert not worker.running and not worker.url and not worker.api_key and not worker.verified
    assert not worker.requested and not worker.effective and not worker.revision


def test_vision_selection_and_explicit_gpu_layers():
    install = Installed(Path("engine"), "0.37.0")
    weights = SimpleNamespace(model="owner/demo", projector="mmproj.gguf")
    for layers in (0, 40):
        config = _CONFIG.updated(dict(gpu_layers=layers, vision=True, model="owner/demo-GGUF", quant="Q4_K_M"))
        argv = managed._command(config, "llama", install, weights, "alias", 5000, "auto")
        assert _arg(argv, "--mmproj") == "mmproj.gguf" and "--no-mmproj" not in argv
        assert _arg(argv, "--n-gpu-layers") == str(layers) and ("--no-mmproj-offload" in argv) == (layers == 0)
    args = managed._command(_CONFIG.updated(dict(vision=True)), "vllm", install, weights, "alias", 5000, "auto")
    assert args[3:6] == ["vllm.entrypoints.cli.main", "serve", "owner/demo"] and "--language-model-only" not in args
    qwen = _CONFIG.updated({"preset": "qwen4-35b-a3b"})
    args = managed._command(qwen, "vllm", install, weights, "alias", 5000, "auto")
    assert _arg(args, "--tool-call-parser") == _arg(args, "--reasoning-parser") == "qwen4"
    args = managed._command(qwen.updated({"tools": False}), "vllm", install, weights, "alias", 5000, "auto")
    assert "--tool-call-parser" not in args


@pytest.mark.parametrize("failure", ["install", "spawn", "crash", "wrong", "invalid", "open", "text", "cached",
                                    "load", "context", "memory", "weights", "empty", "smoke", "too-old"])
async def test_sanitized_boot_failure_and_release(fake, failure):
    fake.fail = failure
    engine = "mlx" if failure in ("load", "cached", "context", "too-old") else "llama"
    worker = managed.Managed()
    with pytest.raises(ProviderError) as exc:
        settings = {"vision": True} if engine != "mlx" else {"preset": "qwen4-35b-a3b"}
        await worker.start(_CONFIG.updated(settings), engine, progress=fake.progress.append)
    trace = "".join(traceback.format_exception(exc.value))
    assert "SECRET" not in trace and str(Path.home()) not in trace and all(call.key not in trace for call in fake.calls)
    expected = {"load": "local_load", "context": "local_load", "install": "local_disk", "weights": "local_download",
                "crash": "local_build", "spawn": "local_build", "text": "local_format", "memory": "local_memory",
                "too-old": "local_build"}
    assert exc.value.code == expected.get(failure, "local_validation")
    assert not worker.verified
    assert not worker.running and not worker.url and not worker.version
    root = fake.installs[0][-1]
    assert not (root / "current").exists()
    os.close(managed._lease(root))
    await worker.stop()


@pytest.mark.parametrize("failure", ["smoke", "capped"])
async def test_failed_upgrade_uses_another_port_and_key(fake, failure):
    fake.fail = failure
    worker = managed.Managed()
    try:
        await worker.start(_CONFIG, "llama", update=True, progress=fake.progress.append)
        bad, old = fake.calls
        assert bad.slot == "b" and old.slot == "a" and bad.key != old.key and bad.port != old.port
        assert worker.api_key == old.key and worker.version == "b19998" and "previous" in worker.notice
        assert not bad.cwd.exists() and not (old.cwd.parent / "current").exists()
        assert worker.effective["context"] == 4096 and worker.revision == "a" * 40
    finally:
        await worker.stop()


@pytest.mark.parametrize("failure", ["provision", "during-spawn", "stalled", "smoke-stall"])
async def test_stop_during_start_and_repeated_cancel(fake, failure):
    fake.fail = failure
    worker = managed.Managed()
    task = asyncio.create_task(worker.start(_CONFIG, "llama", update=True, progress=fake.progress.append))
    try:
        if failure == "provision":
            await _until(lambda: fake.installs)
            await worker.stop()
        elif failure == "during-spawn":
            await _until(fake.spawning.is_set)
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
            fake.release.set()
        else:
            phase = "smoked" if failure == "smoke-stall" else "reached"
            await _until(lambda: fake.calls and (fake.calls[0].cwd / phase).exists())
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 60)
        assert not worker.running and not worker.api_key
        assert all(c.slot == "b" and not c.cwd.exists() for c in fake.calls)
        os.close(managed._lease(fake.installs[0][-1]))
    finally:
        fake.release.set()
        await worker.stop()


async def test_service_sees_exit_and_stops_orphaned_grandchild(fake, monkeypatch):
    monkeypatch.setattr(hardware, "detect", lambda: {})
    row = dict(engine="llama", accelerator="vulkan", repo=_CONFIG.resolve("llama"), eligible=True, compatible=True)
    monkeypatch.setattr(planning, "plan", lambda *args: {"candidates": [row]})
    fake.fail = "tree"
    service = LocalService()
    service.config = _CONFIG
    try:
        await service.change("start", confirm=True)
        await _until(lambda: service.state != "starting")
        assert service.state == "ready"
        call, = fake.calls
        assert await service.check() == [_CONFIG.model_id]
        (call.cwd / "exit").touch()
        await _until(lambda: service.state == "error")
        assert _listens(call.port) and not service.cards() and not service.api_key
        await service.change("stop")
        await _until(lambda: not _listens(call.port))
    finally:
        await service.close()


async def test_reject_shared_lock_and_invalid_arguments_before_provision(fake, tmp_path):
    root = managed.settings.config_dir() / "local-inference" / "llama"
    root.mkdir(parents=True)
    target = tmp_path / "shared"
    target.write_text("data")
    os.link(target, root / "lock")
    for config, engine in ((_CONFIG, "llama"), (_CONFIG, ".."), (Config(mode="managed", model="--flag"), "mlx"),
                           (Config(mode="external", model="../other"), "vllm")):
        with pytest.raises(ProviderError):
            await managed.Managed().start(config, engine, progress=fake.progress.append)
    assert not fake.installs and target.read_text() == "data"


@pytest.mark.parametrize("device", ["vulkan", "cpu"])
async def test_b13368_reports_placement_at_trace_verbosity(fake, device):
    fake.fail = "b13368"
    config = _CONFIG.updated(dict(preset="qwen4-35b-uncensored", accelerator=device))
    worker = managed.Managed()
    try:
        await worker.start(config, "llama", progress=fake.progress.append)
        call, = fake.calls
        assert worker.version == "b13368" and (call.cwd / "smoked").exists()
        assert worker.verified and worker.accelerator == worker.effective["accelerator"] == device
        if device == "vulkan":
            assert worker.effective["gpu_layers"] == 41 and worker.effective["gpu_layers_total"] == 42
        else:
            assert not {"gpu_layers", "gpu_layers_total"}.intersection(worker.effective)
        assert (call.cwd.parent / "current").read_text().strip() == "b"
    finally:
        await worker.stop()


@pytest.mark.parametrize("mode,requested,expected", [("cpu", "auto", "cpu"), ("unknown", "auto", "unknown"),
                                                     ("host", "vulkan", None),
                                                     ("unknown", "cuda", None), ("cpu", "vulkan", None)])
async def test_reports_only_observed_acceleration(fake, mode, requested, expected):
    fake.fail = mode
    worker = managed.Managed()
    try:
        launch = worker.start(_CONFIG, "llama", accelerator=requested, progress=fake.progress.append)
        if expected is None:
            with pytest.raises(ProviderError) as exc:
                await launch
            assert not worker.verified and not worker.running and not worker.effective
            if mode == "cpu":
                assert exc.value.code == "local_accelerator"
            else:
                assert exc.value.code == "local_accelerator_unverified" and exc.value.http_status == 503
                assert "prompt passed" in str(exc.value) and "hardware" in str(exc.value)
                assert "SECRET" not in str(exc.value) and fake.calls[0].key not in str(exc.value)
            assert not (fake.installs[0][-1] / "current").exists()
        else:
            await launch
            assert worker.accelerator == expected and worker.verified
            assert "Running on CPU" in worker.notice or "unconfirmed" in worker.notice
    finally:
        await worker.stop()


def test_only_positive_device_allocations_and_offload_count_prove_llama_gpu():
    prefix = b"SECRET" * 10000 + b"\nloaded Vulkan backend device 0\nload_tensors: offloaded 3/4 layers to GPU\n"
    for name, size, expected in (("CUDA_Host", 90, "unknown"), ("CUDA0", 25, "cuda"), ("MTL0_Mapped", 60, "metal"),
                                 ("Vulkan0", 0, "unknown"), ("Vulkan0", 50, "vulkan")):
        evidence = managed.evidence.Evidence("llama")
        evidence.drain(io.BytesIO(prefix + f"load_tensors:   {name} model buffer size = {size}.00 MiB\n".encode()))
        assert evidence.accelerator == expected and "SECRET" not in str(vars(evidence))
        assert evidence.settings() == ({} if expected == "unknown" else dict(gpu_layers=3, gpu_layers_total=4))


async def test_startup_deadline_stops_a_stalled_engine(fake, monkeypatch):
    fake.fail = "stalled"
    clock = itertools.count(step=10000)
    monkeypatch.setattr(managed, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=managed.time.sleep))
    worker = managed.Managed()
    with pytest.raises(ProviderError) as exc:
        await worker.start(_CONFIG, "llama", progress=fake.progress.append)
    assert exc.value.http_status == 504 and not worker.verified and not worker.running


@pytest.mark.parametrize("available", [True, False])
def test_mlx_entrypoint_reports_only_completed_default_gpu_operation(monkeypatch, capsys, available):
    calls = []

    def add(left, right, *, stream):
        assert stream == "gpu"
        calls.append("add")
        return SimpleNamespace(item=lambda: left[0] + right[0])

    mx = SimpleNamespace(default_device=lambda: SimpleNamespace(type="gpu"), gpu="gpu", array=list, add=add,
                         metal=SimpleNamespace(is_available=lambda: available))
    monkeypatch.setitem(sys.modules, "mlx", SimpleNamespace(core=mx))
    monkeypatch.setitem(sys.modules, "mlx.core", mx)
    monkeypatch.setitem(sys.modules, "mlx_vlm.server", SimpleNamespace(main=lambda: calls.append("server")))
    runpy.run_path(managed.evidence.__file__, run_name="__main__")
    proof = managed.evidence.Evidence("mlx")
    proof.drain(io.BytesIO(capsys.readouterr().err.encode()))
    assert proof.accelerator == ("metal" if available else "unknown")
    assert calls == (["add", "server"] if available else ["server"])


async def test_qwen4_mlx_needs_inference_not_just_a_compatible_engine(fake):
    worker = managed.Managed()
    config = _CONFIG.updated({"preset": "qwen4-35b-a3b", "engine": "mlx"})
    try:
        await worker.start(config, "mlx", accelerator="metal", progress=fake.progress.append)
        assert worker.verified and worker.version == "0.8.6" and (fake.calls[0].cwd / "smoked").is_file()
    finally:
        await worker.stop()


@pytest.mark.parametrize("engine,failure", [("llama", "capped"), ("llama", "slots"), ("llama", "alias"), ("mlx", "rotate"),
                                             ("mlx", "capped"), ("vllm", "capped"), ("llama", "revision")])
async def test_unverified_limits_do_not_activate(fake, engine, failure):
    fake.fail = failure
    worker = managed.Managed()
    with pytest.raises(ProviderError) as exc:
        await worker.start(_CONFIG, engine, progress=fake.progress.append)
    assert exc.value.code == ("local_format" if failure == "revision" else "local_validation")
    assert not worker.verified and not worker.effective and not worker.requested and not worker.revision
    assert not (fake.installs[0][-1] / "current").exists()
    assert all(not c.cwd.exists() for c in fake.calls)


async def test_explicit_placement_cannot_silently_launch_cpu(fake):
    for changes, accelerator in ((dict(accelerator="cuda", gpu_layers=0), "auto"),
                                 (dict(accelerator="cuda"), "cpu"), (dict(gpu_layers=4), "cpu")):
        with pytest.raises(ProviderError):
            await managed.Managed().start(_CONFIG.updated(changes), "llama", accelerator=accelerator,
                                          progress=fake.progress.append)
    assert not fake.installs
    fake.fail = "cpu"
    with pytest.raises(ProviderError) as exc:
        await managed.Managed().start(_CONFIG.updated(dict(gpu_layers=4)), "llama", progress=fake.progress.append)
    assert exc.value.code == "local_accelerator" and not (fake.installs[0][-1] / "current").exists()


async def test_tuning_is_requested_not_observed(fake):
    worker = managed.Managed()
    tuning = dict(threads=7, kv_offload="off", batch=1000, prompt_cache="on")
    config = _CONFIG.updated(dict(tuning=tuning))
    try:
        await worker.start(config, "llama", accelerator="vulkan", progress=fake.progress.append)
        argv = fake.calls[0].argv
        assert "--no-kv-offload" in argv and _arg(argv, "--threads") == "7"
        assert tuning.items() <= worker.requested.items()
        assert worker.effective["batch"] == 768 and worker.requested["batch"] == 1000
        assert not {"threads", "prompt_cache", "kv_offload", "context_shift"}.intersection(worker.effective)
    finally:
        await worker.stop()


async def test_qwen4_mlx_cannot_batch_quantized_qsa_cache(fake):
    with pytest.raises(ProviderError) as exc:
        config = _CONFIG.updated(dict(preset="qwen4-35b-a3b", tuning={"kv_bits": 4}))
        await managed.Managed().start(config, "mlx", accelerator="metal", progress=fake.progress.append)
    assert exc.value.code == "invalid_settings" and not fake.installs


async def test_mlx_prefix_cache_is_memory_only(fake):
    worker = managed.Managed()
    try:
        await worker.start(_CONFIG.updated({"tuning": {"prefix_cache": "on"}}), "mlx", accelerator="metal",
                           progress=fake.progress.append)
        assert worker.effective["prefix_cache"] == "on" and fake.calls[0].env["APC_DISK_ENABLED"] == "0"
    finally:
        await worker.stop()


async def test_offline_starts_only_active_verified_build_without_provision(fake):
    root = managed.settings.config_dir() / "local-inference" / "llama"
    slot = root / "b"
    config = _CONFIG.updated(dict(accelerator="cpu", gpu_layers=0))
    fake.fail = "offline"

    async def start(worker, **kwargs):
        await worker.start(config, "llama", progress=fake.progress.append, offline=True, **kwargs)

    with pytest.raises(ProviderError):
        await start(managed.Managed())
    slot.mkdir()
    binary = slot / ("llama-server.exe" if sys.platform == "win32" else "llama-server")
    binary.write_bytes(b"fake")
    binary.chmod(0o700)
    (slot / ".managed").write_text(install._OWNER + "llama")
    (slot / ".backend").write_text(sys.platform + (":metal" if sys.platform == "darwin" else ":vulkan"))
    (slot / ".version").write_text("b19999")
    (slot / ".files").write_text(install._inventory(slot))
    with pytest.raises(ProviderError):
        await start(managed.Managed())  # Complete, but never activated.
    (root / "current").write_text("b")
    with pytest.raises(ProviderError):
        await start(managed.Managed(), update=True)
    assert not fake.calls and not hasattr(fake, "offline")
    worker = managed.Managed()
    try:
        await start(worker)
        assert worker.verified and worker.accelerator == "cpu" and fake.offline
        assert _arg(fake.calls[0].argv, "--device") == "none"
        assert not fake.installs and (root / "current").read_text() == "b" and not (root / "checked").exists()
    finally:
        await worker.stop()
    binary.write_bytes(b"changed")
    with pytest.raises(ProviderError):
        await start(managed.Managed())
    assert not fake.installs and len(fake.calls) == 1
