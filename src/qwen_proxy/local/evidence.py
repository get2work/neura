"""Reduce startup output to fixed categories. Never retain a server log or echo its text."""

from __future__ import annotations

import re
from typing import BinaryIO

_ERRORS = {
    "local_disk": ("no space left on device", "not enough space on the disk", "disk quota exceeded"),
    "local_memory": ("out of memory", "cannot allocate memory", "std::bad_alloc", "failed to allocate",
                     "insufficient memory", "free memory on device", "no available memory for the cache blocks"),
    "local_architecture": ("unsupported model", "unknown model architecture", "unrecognized model",
                           "architecture is not supported", "model type not supported", "is not supported by mlx"),
    "local_format": ("invalid magic", "invalid gguf", "invalid tensor", "safetensorerror", "error loading model data"),
    "local_accelerator": ("cuda driver version is insufficient", "no cuda gpus", "no cuda-capable device",
                          "failed to initialize vulkan", "failed to initialize metal", "no kernel image is available"),
    "local_build": ("modulenotfounderror:", "undefined symbol:", "cannot open shared object file", "library not loaded:"),
}
_BUFFERS = re.compile(r"load_tensors:\s+(CPU|MTL|Metal|CUDA|Vulkan|ROCm)\d*(?:_Mapped|_Private)? "
                      r"model buffer size =\s+(\d+\.\d+) MiB")
_OFFLOAD = re.compile(r"load_tensors: offloaded (\d{1,6})/(\d{1,6}) layers to GPU")
_BATCH = re.compile(r"llama_context: n_(u?batch)\s+= ([1-9]\d{0,7})")
_FLASH = re.compile(r"llama_context: flash_attn\s+= (enabled|disabled)")
_CACHE = re.compile(r"llama_kv_cache: size =\s+\d+\.\d+ MiB \(\s*\d+ cells,\s+\d+ layers,\s+\d+/\d+ seqs\), "
                    r"K \((f16|q8_0|q4_0)\):\s+(\d+\.\d+) MiB, V \((f16|q8_0|q4_0)\):\s+(\d+\.\d+) MiB")
_VLLM_MEMORY = re.compile(r"(?:\[|/)(?:gpu_)?model_runner\.py:\d+\] Model loading took (\d+(?:\.\d+)?) GiB memory")


class Evidence:
    def __init__(self, engine: str):
        self.engine = engine
        self.loading = False
        self.error = ""
        self._layers: int | None = None
        self._layers_total: int | None = None
        self._gpu = ""
        self._cpu = self._allocated = False
        self._reported: dict[str, int | str | None] = {}
        self.done = False

    @property
    def accelerator(self) -> str:
        if self.engine == "llama":
            if self._layers and self._gpu:
                return self._gpu
            if self._cpu and not self._layers and not self._gpu:
                return "cpu"
        elif self._gpu and self._allocated:
            return self._gpu
        return "unknown"

    def _report(self, key: str, value: int | str) -> None:
        # Multiple cache groups can use different dtypes. Don't report one as global.
        self._reported[key] = value if self._reported.get(key, value) == value else None

    def settings(self) -> dict:
        values = {k: v for k, v in self._reported.items() if v is not None}
        if self._layers is not None and self.accelerator != "unknown":
            values["gpu_layers"] = self._layers
            if self._layers_total is not None:
                values["gpu_layers_total"] = self._layers_total
        return values

    def _line(self, line: str) -> None:
        lower = line.lower()
        if not self.error:
            for code, terms in _ERRORS.items():
                if any(term in lower for term in terms):
                    self.error = code
                    break
        if self.engine == "llama":
            if line.startswith(("load_tensors:", "llama_model_loader:")):
                self.loading = True
            if line.startswith("load_tensors: offloaded "):
                self._layers = self._layers_total = None
                if match := _OFFLOAD.fullmatch(line):
                    layers, total = int(match[1]), int(match[2])
                    if total and layers <= total:
                        self._layers = layers
                        self._layers_total = total if layers else None
                self._reported.clear()
                self._cpu = False
                self._gpu = ""
            if (match := _BUFFERS.fullmatch(line)) and float(match[2]) > 0:
                if match[1] == "CPU":
                    self._cpu = True
                else:
                    self._gpu = "metal" if match[1] == "MTL" else match[1].lower()
            if line == "llama_context: constructing llama_context":
                self._reported.clear()
            if match := _BATCH.fullmatch(line):
                self._report(match[1], int(match[2]))
            if match := _FLASH.fullmatch(line):
                self._report("flash_attention", "on" if match[1] == "enabled" else "off")
            elif line.startswith("llama_context: flash_attn "):
                self._reported["flash_attention"] = None
            if match := _CACHE.fullmatch(line):
                # b13368 llama-memory-hybrid-idx.cpp also logs a key-only index with the requested V type.
                if float(match[2]) > 0:
                    self._report("kv_k", match[1])
                if float(match[4]) > 0:
                    self._report("kv_v", match[3])
            elif line.startswith("llama_kv_cache: size ="):
                self._reported["kv_k"] = self._reported["kv_v"] = None
        elif self.engine == "vllm":
            if "Initializing a V1 LLM engine" in line or "Loading model from scratch" in line:
                self.loading = True
            # The device in the engine config is not proof without a positive allocation by the model runner.
            if "Initializing a V1 LLM engine" in line:
                if ", device_config=cuda," in line:
                    self._gpu = "cuda"
                if match := re.search(r", enable_prefix_caching=(True|False),", line):
                    self._report("prefix_cache", "on" if match[1] == "True" else "off")
                if match := re.search(r", kv_cache_dtype=(fp8|fp8_e4m3|fp8_e5m2|float16|bfloat16),", line):
                    self._report("kv_dtype", match[1])
            if match := re.search(r"(?:\[|/)(cuda|rocm)\.py:\d+\] Using [A-Z0-9_]+ (?:attention )?backend\b", line):
                self._gpu = match[1]
            if match := _VLLM_MEMORY.search(line):
                self._allocated = float(match[1]) > 0
        elif line == "mlx: Metal operation completed on default GPU":
            self._gpu, self._allocated = "metal", True
            self.loading = True

    def drain(self, pipe: BinaryIO) -> None:
        with pipe:
            # Keep draining after the probe, but do not parse any subsequent request logs.
            long_line = False
            while not self.done and (chunk := pipe.readline(16384)):
                if self.done:
                    del chunk
                    break
                if chunk.endswith(b"\n"):
                    if not long_line:
                        self._line(chunk.decode("utf-8", "replace").strip())
                    long_line = False
                else:
                    long_line = True
                del chunk
            while pipe.read(65536):
                pass


if __name__ == "__main__":
    # MLX-VLM does not expose the selected device. Exercise it in the server process,
    # not in a separate hardware probe, then use mlx_vlm.server's own entry point.
    import sys

    import mlx.core as mx
    from mlx_vlm.server import main

    if mx.default_device().type == mx.gpu and mx.metal.is_available():
        result = mx.add(mx.array([1]), mx.array([2]), stream=mx.gpu)
        if result.item() == 3:
            print("mlx: Metal operation completed on default GPU", file=sys.stderr, flush=True)
    main()
