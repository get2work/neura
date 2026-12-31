"""One managed loopback server, holding its installation lease through shutdown."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

import aiohttp

from .. import settings
from ..providers.errors import ProviderError
from . import compatibility, context, evidence, install, process, runtime_options, transport
from .config import Config
from .install import Installed, InstallError, provision
from .weights import WeightError, Weights, prepare

_HOST = "127.0.0.1"
_FAILURES = {
    "local_build": "The managed runtime could not start. Check the build and its dependencies.",
    "local_accelerator": "The engine could not initialize the selected accelerator. Check drivers or choose another backend.",
    "local_architecture": "This runtime does not support the model architecture. Try an update or another engine.",
    "local_disk": "The runtime ran out of disk space.",
    "local_memory": "Not enough memory. Reduce context, parallel requests or model size.",
    "local_format": "The runtime could not read the selected weights. Check their format.",
    "local_load": "The engine could not load the selected model. Check compatibility and available memory.",
    "local_validation": "The loaded model did not pass the local inference check.",
}
_POLL = 1.0
_DIRECTORY_SECONDS = 20 if os.name == "nt" else 2
_KEYS = {"mlx": "MLX_VLM_SERVER_API_KEY", "llama": "LLAMA_API_KEY", "vllm": "VLLM_API_KEY"}


def _plain(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError


def _lease(root: Path) -> int:
    for folder in (*reversed(root.parents), root):
        _plain(folder)
    for folder in (root.parent.parent, root.parent, root):
        folder.mkdir(mode=0o700, exist_ok=True)
    path = root / "lock"
    _plain(path)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise ProviderError("local_busy", "Cannot lock the local engine. Check for another running proxy.", 503) from None
    return fd


def _port(exclude: int) -> int:
    for _ in range(8):
        with socket.socket() as sock:
            sock.bind((_HOST, 0))
            port = sock.getsockname()[1]
            if port not in (exclude, settings.get_settings().port):
                return port
    raise OSError


def _environment(engine: str, root: Path, key: str, installed: Installed) -> dict[str, str]:
    # Weights are already local. Never pass Hub tokens, .netrc, Python flags or proxy settings.
    keep = ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "CUDA_VISIBLE_DEVICES")
    env = {name: os.environ[name] for name in keep if name in os.environ}
    env.update(HOME=str(root), HF_HUB_OFFLINE="1", HF_HUB_DISABLE_IMPLICIT_TOKEN="1",
               HF_HUB_DISABLE_TELEMETRY="1", HF_HUB_DISABLE_PROGRESS_BARS="1", VLLM_NO_USAGE_STATS="1",
               TORCH_FORCE_WEIGHTS_ONLY_LOAD="1", PATH="/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin")
    if os.name == "nt":
        system = Path(env["SYSTEMROOT"])
        env.update(USERPROFILE=str(root), LOCALAPPDATA=str(root), APPDATA=str(root),
                   PATH=os.pathsep.join(map(str, (system / "System32", system))), NoDefaultCurrentDirectoryInExePath="1")
    if engine == "llama" and sys.platform == "linux":
        env["LD_LIBRARY_PATH"] = str(installed.executable.parent)
    env[_KEYS[engine]] = key
    return env


def _command(config: Config, engine: str, installed: Installed, weights: Weights, model: str,
             port: int, accelerator: str) -> list[str]:
    exe = str(installed.executable)
    bind = ["--host", _HOST, "--port", str(port)]
    flags = runtime_options.arguments(config, engine, accelerator)
    path = str(weights.model)
    if engine == "llama":
        # b13368 logs GGML model buffers and layer offload at verbosity 4, above the default of 3.
        # --ctx-size is the total shared across slots.
        args = [exe, *bind, "-m", path, "--alias", model, "--offline", "--no-webui", "--jinja",
                "--verbosity", "4", "--no-log-prefix", "--no-log-timestamps", *flags]
        cpu = accelerator == "cpu" or config.gpu_layers == 0
        if cpu:
            args.extend(["--device", "none", "--n-gpu-layers", "0"])
        elif config.gpu_layers > 0:
            args.extend(["--n-gpu-layers", str(config.gpu_layers)])
        if config.vision:
            if not weights.projector:
                raise ProviderError("local_format", "This model needs an image projector. Check the model or turn off vision.", 503)
            args.extend(["--mmproj", str(weights.projector)])
            if cpu:
                args.append("--no-mmproj-offload")
        else:
            args.append("--no-mmproj")
        return args
    if engine == "mlx":
        return [exe, "-I", str(Path(evidence.__file__).resolve()), *bind, "--model", path, *flags]
    # The OpenAI module announces its removal in vLLM 0.37.
    version = re.match(r"(\d+)\.(\d+)", installed.version)
    if version and tuple(map(int, version.groups())) >= (0, 37):
        serve = ["vllm.entrypoints.cli.main", "serve", path]
    else:
        serve = ["vllm.entrypoints.openai.api_server", "--model", path]
    args = [exe, "-I", "-m", *serve, *bind, "--served-model-name", model, "--load-format", "safetensors", *flags]
    if not config.vision:
        args.append("--language-model-only")
    # vLLM rejects automatic tool choice without a parser. Never guess one for a custom repository.
    parser = {"muse-glimmer-1.5-30b": "muse_glimmer", "qwen4-35b-a3b": "qwen4",
              "nemochonk-nano-95b": "mistral"}.get(compatibility.model_key(config))
    if parser and config.tools:
        args.extend(["--enable-auto-tool-choice", "--tool-call-parser", parser, "--reasoning-parser", parser])
    return args


async def _read(http: aiohttp.ClientSession, url: str) -> dict | None:
    async with http.get(url, allow_redirects=False) as response:
        if response.status == 503:
            return None
        if response.status != 200:
            raise ValueError
        data = bytearray()
        async for chunk in response.content.iter_chunked(16384):
            data.extend(chunk)
            if len(data) > 2 * 1024 * 1024:
                raise ValueError
        if not data and url.endswith("/health"):  # vLLM returns a bare 200.
            return {}
        if response.content_type != "application/json":
            raise ValueError
        value = json.loads(data)
        if not isinstance(value, dict) or value.get("error") is not None:
            raise ValueError
        return value


async def _ready(http: aiohttp.ClientSession, url: str, engine: str, model: str, config: Config) -> dict | None:
    health = await _read(http, url + "/health")
    if health is None:
        return None
    if engine == "llama" and health.get("status") != "ok":
        raise ValueError
    if engine == "mlx":
        # /models lists cached checkpoints too, including failed background preloads.
        if health.get("preload_in_progress"):
            return None
        if health.get("preload_failures"):
            raise ProviderError("local_load", "MLX could not load the model. Check the download and available memory.", 503)
        if (health.get("model_ready") is not True or health.get("loaded_model") != model
                or health.get("configured_context_limit") != config.context):
            raise ProviderError("local_load", "MLX did not load the selected model and context limit.", 503)
    listing = await _read(http, url + "/v1/models")
    if listing is None:
        return None
    for entry in listing["data"]:
        if entry["id"] != model:
            continue
        if engine == "mlx" and entry.get("loaded") is not True:
            continue
        if engine == "llama":
            if "meta" in entry and entry["meta"] is None:
                return None
            modalities = entry.get("architecture", {}).get("input_modalities")
            if config.vision and modalities is not None and "image" not in modalities:
                raise ProviderError("local_format", "No image projector loaded. Check the model or turn off vision.", 503)
            props = await _read(http, url + "/props")
            return runtime_options.llama_limits(config, entry, props) if props is not None else None
        if engine == "mlx":
            return runtime_options.mlx_limits(config, health)
        return runtime_options.vllm_limits(config, entry)
    raise ProviderError("local_validation", "The local engine did not serve the selected model.", 503)


async def _smoke(url: str, model: str, key: str, config: Config) -> None:
    payload = {"model": model, "messages": [{"role": "user", "content": "Reply OK."}],
               "max_tokens": min(config.max_tokens, 16), "temperature": 0}
    answered = False
    async for reply in transport.complete(url, payload, stream=False, timeout=config.timeout, api_key=key):
        if answered or reply.get("model", model) != model:
            raise ValueError
        choice = reply["choices"][0]
        message = choice["message"]
        if (choice["finish_reason"] not in ("stop", "length") or message.get("role") != "assistant"
                or not any(isinstance(message.get(k), str) and message[k].strip()
                           for k in ("content", "reasoning", "reasoning_content"))):
            raise ValueError
        answered = True
    if not answered:
        raise ValueError


async def _finish(future: asyncio.Future) -> None:
    # A second cancellation during shutdown must not abandon a spawn or release a live tree's lease.
    cancelled = False
    while not future.done():
        try:
            await asyncio.wait({future})
        except asyncio.CancelledError:
            cancelled = True
    # A second cancellation must not hide an unconfirmed exit.
    if cancelled and not isinstance(future.exception(), process.StopError):
        raise asyncio.CancelledError
    future.result()


def _check_version(config: Config, engine: str, installed: Installed) -> None:
    required = compatibility.minimum(engine, config, tools=config.tools, structured=config.structured)
    if not compatibility.meets(engine, installed.version, required):
        if config.runtime_id:
            raise ProviderError("local_build", f"Select an installed runtime at {required} or newer.", 503)
        raise ProviderError("local_build", "The installed build is too old for this model. Update the runtime.", 503)


def _check_revision(config: Config, weights: Weights) -> None:
    if (not re.fullmatch(r"[0-9a-f]{40}", weights.revision)
            or config.revision and config.revision != weights.revision):
        raise ProviderError("local_format", "Could not verify the cached model revision.", 503)


async def _check_selection(config: Config) -> None:
    from . import library

    # Re-scan structure and fingerprints without hashing multi-GB blobs a second time.
    entry = await asyncio.to_thread(library.resolve, config.weights_id)
    if not library.matches(config, entry.row):
        raise WeightError("local_format", library._STALE)


async def _resolve_runtime(config: Config, engine: str, accelerator: str) -> Installed:
    from . import runtimes

    pending = asyncio.get_running_loop().run_in_executor(None, runtimes.resolve, config.runtime_id, engine, accelerator)
    await _finish(pending)
    return pending.result()


def _remove_work(path: Path) -> None:
    # Windows can keep a grandchild's cwd locked after job accounting reaches zero.
    deadline = time.monotonic() + _DIRECTORY_SECONDS
    delay = 0.05
    while True:
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            if not path.exists():
                return
            raise
        except OSError as exc:
            left = deadline - time.monotonic()
            locked = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32, 33, 145, 303)
            if not locked or left <= 0:
                raise
            time.sleep(min(left, delay))
            delay = min(delay * 2, 1)


class Managed:
    def __init__(self) -> None:
        self.url = self.model = self.api_key = self.version = self.notice = ""
        self.requested: dict = {}
        self.effective: dict = {}
        self.revision = ""
        self._lock = asyncio.Lock()
        self._used = False
        self._starting: asyncio.Task | None = None
        self._lease: int | None = None
        self._assistant_lease: int | None = None
        self._child: process._Session | process._Job | None = None
        self._work: Path | None = None
        self._reader: threading.Thread | None = None
        self.stop_pending = False
        self.stop_message = ""
        self._port = 0
        self.accelerator = "unknown"
        self._verified = False
        self._evidence: evidence.Evidence

    @property
    def verified(self) -> bool:
        return self._verified and self.running

    @property
    def running(self) -> bool:
        return not self.stop_pending and self._child is not None and self._child.running

    def _spawn(self, argv: list[str], root: Path, env: dict[str, str]) -> None:
        # Hub loaders prefer a same-named local directory. Give them an empty cwd.
        self._work = Path(tempfile.mkdtemp(dir=root))
        try:
            self._child = process.launch(argv, self._work, env, self._evidence)
        except process.LaunchError as exc:
            self._child = exc.child
            raise

    async def _wait(self, url: str, engine: str, model: str, config: Config, key: str) -> dict:
        headers = {transport.LOCAL_HEADER: "1", "Accept-Encoding": "identity"}
        started = time.monotonic()
        loading = False
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5), headers=headers, trust_env=False,
                                         auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar()) as http:
            while self.running:
                if not loading and self._evidence.loading:
                    loading, started = True, time.monotonic()
                timeout = config.load_timeout if loading else config.startup_timeout
                if time.monotonic() - started >= timeout:
                    if loading:
                        raise ProviderError("local_load", "Model loading timed out. Increase the load timeout.", 504)
                    raise ProviderError("local_build", "Engine startup timed out. Increase the startup timeout.", 504)
                try:
                    # Fail closed if another listener took the port or the engine ignored its key.
                    if "Authorization" not in http.headers:
                        async with http.get(url + "/v1/models", allow_redirects=False) as response:
                            if not loading:
                                loading, started = True, time.monotonic()
                            if response.status == 401:
                                http.headers["Authorization"] = "Bearer " + key
                            elif response.status != 503:
                                raise ProviderError("local_validation", "Could not verify the local server's access control.", 503)
                    if "Authorization" in http.headers:
                        limits = await _ready(http, url, engine, model, config)
                        if limits is not None and self.running:
                            return limits
                except (aiohttp.ClientConnectionError, asyncio.TimeoutError):
                    pass
                await asyncio.sleep(_POLL)
        code = "local_load" if loading else "local_build"
        raise ProviderError(code, _FAILURES[code], 503)

    async def _boot(self, root: Path, config: Config, engine: str, installed: Installed, weights: Weights,
                    accelerator: str, progress: Callable[[str], None]) -> None:
        _check_version(config, engine, installed)
        self._port = _port(self._port)
        url = f"http://{_HOST}:{self._port}"
        key = secrets.token_urlsafe(32)
        model = str(weights.model) if engine == "mlx" else "local-" + secrets.token_hex(12)
        argv = _command(config, engine, installed, weights, model, self._port, accelerator)
        if config.runtime_id and engine != "llama":
            argv.insert(2, "-B")  # Don't write bytecode into someone else's environment.
        env = _environment(engine, root, key, installed)
        env.update(runtime_options.environment(config, engine))
        requested = runtime_options.requested(config, engine, accelerator)
        self._evidence = evidence.Evidence(engine)
        progress("Starting the engine and loading local weights")

        def spawn() -> None:
            if config.runtime_id:
                from . import runtimes

                runtimes.revalidate(config.runtime_id, engine, accelerator, installed)
            self._spawn(argv, root, env)

        failure = "local_build"
        try:
            await _finish(asyncio.get_running_loop().run_in_executor(None, spawn))
            failure = "local_validation"
            effective = await self._wait(url, engine, model, config, key)
            progress("Checking inference with a short local prompt")
            await _smoke(url + "/v1", model, key, config)
            if not self.running:
                raise ValueError
        except Exception as exc:
            if isinstance(exc, InstallError):
                raise
            if self._child and not isinstance(exc, process.LaunchError) and not self.running:
                await asyncio.to_thread(self._child.reader.join, 0.5)
            if not self._evidence.error and isinstance(exc, ProviderError) and exc.code in _FAILURES:
                raise
            code = self._evidence.error or failure
            raise ProviderError(code, _FAILURES[code], 503) from None
        finally:
            self._evidence.done = True
        actual = self._evidence.accelerator
        if (accelerator != "auto" and actual != accelerator
                or config.gpu_layers > 0 and actual in ("cpu", "unknown")
                or config.runtime_id and actual == "unknown"):
            if engine == "llama" and actual == "unknown":
                raise ProviderError("local_accelerator_unverified",
                                    "The local prompt passed, but llama.cpp did not report the hardware details "
                                    "needed to verify CPU or GPU use.", 503)
            raise ProviderError("local_accelerator", "Could not verify inference on the selected accelerator.", 503)
        effective.update(self._evidence.settings())
        if actual != "unknown":
            effective["accelerator"] = actual
        if not config.runtime_id:
            installed.commit()
        self.requested, self.effective, self.revision = requested, effective, weights.revision
        self.url, self.model, self.api_key = url + "/v1", model, key
        self.version, self.notice = installed.version, installed.notice
        if actual == "cpu":
            self.notice = ("Running on CPU. " + self.notice).strip()
        elif actual == "unknown":
            self.notice = ("Inference passed, but GPU acceleration is unconfirmed. " + self.notice).strip()
        self.accelerator, self._verified = actual, True

    async def _reuse(self, config: Config, engine: str, accelerator: str) -> Installed:
        from . import runtimes

        installed = await _resolve_runtime(config, engine, accelerator)
        helper = runtimes.assistant_root(installed) if engine == "mlx" else None
        if helper is not None:
            # The assistant can replace either slot between discovery and taking its lock.
            try:
                self._assistant_lease = _lease(helper)
            except ProviderError:
                raise ProviderError("local_busy", "Stop the MLX assistant before using its runtime.", 503) from None
            installed = await _resolve_runtime(config, engine, accelerator)
            if runtimes.assistant_root(installed) != helper:
                raise ProviderError("local_build", "The assistant installation changed. Detect it again.", 503)
        return installed

    async def _start(self, config: Config, engine: str, accelerator: str, update: bool, offline: bool,
                     progress: Callable[[str], None]) -> None:
        if engine not in _KEYS or config.mode != "managed":
            raise ProviderError("local_engine", "Choose a managed local engine first.", 400)
        config.resolve(engine)
        if accelerator == "auto":
            accelerator = config.accelerator
        if accelerator == "auto" and config.gpu_layers == 0:
            accelerator = "cpu"
        runtime_options.check(config, engine, accelerator)
        if config.runtime_id and update:
            raise ProviderError("invalid_settings", "Cannot update an existing runtime. Choose managed installation.", 400)
        native = context.native(config)
        if native and config.context > native:
            raise ProviderError("local_context", f"Requested context exceeds the model's native limit of {native}.", 400)
        if offline and update:
            raise ProviderError("invalid_settings", "Cannot update a runtime during an offline start.", 400)
        root = settings.config_dir().absolute() / "local-inference" / engine
        self._lease = _lease(root)
        if not config.runtime_id:
            if offline:
                installed = await asyncio.to_thread(install.offline, engine, root, accelerator)
            else:
                if config.weights_id:
                    await _check_selection(config)  # Reject stale selections before installing anything.
                installed = await provision(engine, root, config=config, accelerator=accelerator, update=update,
                                            auto_update=config.auto_update, progress=progress)
        if config.weights_id:
            from . import library

            weights = await library.prepare(config, engine, progress=progress)
            _check_revision(config, weights)
        if config.runtime_id:
            progress("Checking the selected runtime")
            installed = await self._reuse(config, engine, accelerator)
            if config.weights_id:
                await _check_selection(config)
            else:
                _check_version(config, engine, installed)  # Refuse before a possible model download.
        if not config.weights_id:
            options = {"offline": True} if offline else {}
            weights = await prepare(config, engine, root, progress=progress, **options)
            _check_revision(config, weights)
            if config.runtime_id:
                from . import runtimes

                await asyncio.to_thread(runtimes.revalidate, config.runtime_id, engine, accelerator, installed)
        boot = self._boot(root, config, engine, installed, weights, accelerator, progress)
        if config.runtime_id or not installed.previous:
            await boot
            return
        try:
            await asyncio.wait_for(boot, config.upgrade_timeout)
            return
        except Exception:
            await self._stop_child()
        progress("The updated engine failed to start. Loading the previous version")
        if config.weights_id:
            await _check_selection(config)
        await self._boot(root, config, engine, installed.previous, weights, accelerator, progress)
        self.notice = ("The update failed to start. Using the previous engine. " + self.notice).strip()

    async def start(self, config: Config, engine: str, *, update: bool = False, accelerator: str = "auto",
                    offline: bool = False, progress: Callable[[str], None]) -> None:
        async with self._lock:
            if self._used:
                raise ProviderError("local_start", "This local server has already been started or stopped.", 409)
            self._used = True
            self._starting = asyncio.create_task(self._start(config, engine, accelerator, update, offline, progress))
            try:
                await self._starting
            except (Exception, asyncio.CancelledError) as exc:
                # A failed upgrade may already have exhausted its stop deadline.
                if not self.stop_pending:
                    await self._cleanup()
                if isinstance(exc, (asyncio.CancelledError, ProviderError)):
                    raise
                if isinstance(exc, (InstallError, WeightError)):
                    raise ProviderError(exc.code, str(exc), 503) from None
                if isinstance(exc, OSError):
                    raise ProviderError("local_disk", "Check local storage permissions and available space.", 503) from None
                raise ProviderError("local_install", "Could not prepare the local engine. Check its installation and model.", 503) from None
            finally:
                self._starting = None

    def _reap(self) -> None:
        stage = "exit"
        try:
            if self._child is not None:
                self._child.stop()
                stage = "reader"
                self._reader = self._child.reader
                self._child = None
            if self._reader is not None:
                stage = "reader"
                self._reader.join(2)
                if self._reader.is_alive():
                    raise OSError
                self._reader = None
            if self._work is not None:
                stage = "directory"
                _remove_work(self._work)
                self._work = None
        except process.StopError:
            raise
        except Exception:
            raise process.StopError(stage) from None

    def _owns_resources(self) -> bool:
        return self._child is not None or self._reader is not None or self._work is not None

    async def _stop_child(self) -> None:
        self.stop_pending = self._owns_resources()
        try:
            if self.stop_pending:
                await _finish(asyncio.get_running_loop().run_in_executor(None, self._reap))
        except Exception as exc:
            error = exc if isinstance(exc, process.StopError) else process.StopError("exit")
            self.stop_message = error.message
            raise error from None
        finally:
            self.stop_pending = self._owns_resources()
            if not self.stop_pending:
                self.stop_message = ""

    async def _cleanup(self) -> None:
        self._verified, self.accelerator = False, "unknown"
        self.requested, self.effective, self.revision = {}, {}, ""
        self.url = self.model = self.api_key = self.version = self.notice = ""
        try:
            await self._stop_child()
        finally:
            if not self.stop_pending:
                try:
                    if self._assistant_lease is not None:
                        os.close(self._assistant_lease)
                        self._assistant_lease = None
                    if self._lease is not None:
                        os.close(self._lease)
                        self._lease = None
                except OSError:
                    error = process.StopError("lease")
                    self.stop_pending, self.stop_message = True, error.message
                    raise error from None

    async def stop(self) -> None:
        self._used = True
        starting = self._starting
        if starting is not None:
            starting.cancel()
        async with self._lock:
            if starting is not None and self.stop_pending:
                raise ProviderError("local_stop", self.stop_message, 503)
            await self._cleanup()
