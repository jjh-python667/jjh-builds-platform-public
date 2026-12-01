"""Admission and eviction for Studio's E-drive Ollama models."""

from contextlib import closing
import ctypes
from hashlib import sha256
from http.client import HTTPConnection
import json
from math import isfinite, sqrt
import os
from pathlib import Path
import re
import select
import socket
from threading import Lock
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request

from .ai_ecosystem import _open_verified
from .flight_recorder import decision_span
from .egress_mesh import _TunnelResponse
from .service import APIError
from .studio_security import contains_sensitive_content
from .studio_storage import read_plain
from .vram_governor import ModelAffinityQueue, NVML, record_vram


OLLAMA_ORIGIN = "http://127.0.0.1:11434"
MODEL_ROOT = Path(r"${STUDIO_ROOT}\models\ollama")
MIB = 1024 * 1024
CHAT_CONTEXT = 8192
LOCAL_MODEL = re.compile(r"[a-z0-9][a-z0-9_.-]{0,95}(?::[a-z0-9][a-z0-9_.-]{0,63})?")


def _model_name(value):
    if not isinstance(value, str) or not LOCAL_MODEL.fullmatch(value) or value.endswith((":cloud", "-cloud")):
        raise APIError(409, "STUDIO_OLLAMA_MODEL_MISSING")
    return value if ":" in value else value + ":latest"


def _available_ram():
    if os.name == "nt":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [("size", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                (key, ctypes.c_ulonglong) for key in
                ("total_ram", "available_ram", "swap", "available_swap", "virtual", "available_virtual", "extended")
            ]

        status = MemoryStatus(size=ctypes.sizeof(MemoryStatus))
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise OSError("Cannot measure physical memory")
        return status.available_ram
    meminfo = Path("/proc/meminfo").read_text()
    return int(re.search(r"^MemAvailable:\s+(\d+)", meminfo, re.M)[1]) * 1024


def available_memory():
    """Measure available RAM and NVML memory for existing diagnostics callers."""
    probe = NVML()
    try:
        return _available_ram(), probe.snapshot().free
    finally:
        probe.close()


class _LeasedResponse:
    def __init__(self, response, release):
        self._response = response
        self._release = release
        self._lock = Lock()

    def __getattr__(self, name):
        return getattr(self._response, name)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        with self._lock:
            release, self._release = self._release, None
        if release is not None:
            try:
                self._response.close()
            finally:
                release()


class LocalModelScheduler:
    """One in-flight inference lease, with verified idle LRU eviction.

    The daemon can be shared. Resident entries first seen outside this scheduler
    count against admission and can only be evicted by their owner.
    """

    def __init__(self, models_root=MODEL_ROOT, *, origin=OLLAMA_ORIGIN, opener=_open_verified,
                 memory=None, nvml=None, pinned=(), max_resident=2):
        url = urlsplit(origin)
        if url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port or origin != f"http://127.0.0.1:{url.port}":
            raise ValueError("Studio Ollama endpoint must be a loopback origin")
        self.root = Path(models_root)
        self.origin = origin
        self._opener = opener
        self._memory = memory
        self.nvml = nvml or NVML()
        self._limit = max(1, max_resident)
        self.affinity = ModelAffinityQueue(pinned={_model_name(name) for name in pinned})
        self._used = {}
        self.evictions = 0

    @classmethod
    def configured(cls):
        pinned = os.environ.get("JJH_PHASE35_PINNED_MODELS", "qwen2.5-coder:7b")
        return cls(os.environ.get("JJH_PHASE1_MODELS_ROOT", MODEL_ROOT),
                   origin=os.environ.get("JJH_PHASE1_OLLAMA_ORIGIN", OLLAMA_ORIGIN),
                   pinned=tuple(name.strip() for name in pinned.split(",") if name.strip()))

    def resources(self):
        snapshot = self.nvml.snapshot()
        record_vram(snapshot)
        if self._memory is not None:
            return self._memory()
        free = snapshot.free if snapshot.temperature is None or snapshot.temperature < 83 else 0
        return _available_ram(), free

    def close(self):
        self.nvml.close()

    def _open_inference(self, path, data, remaining, lease, *, trace_header=None):
        if self._opener is not _open_verified or lease.priority == "interactive":
            return self._request(path, data, timeout=remaining())
        connection = HTTPConnection("127.0.0.1", urlsplit(self.origin).port, timeout=remaining())
        stream_lock = Lock()
        stream = None

        def abort():
            with stream_lock:
                sock = stream
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        lease.cancellable(abort)
        try:
            connection.connect()
            with stream_lock:
                stream = connection.sock
            if lease.stopped.is_set():
                raise APIError(429, "AI_CHANNEL_RESOURCE_BUSY")
            headers = {"Content-Type": "application/json"}
            if trace_header:
                headers["traceparent"] = trace_header
            connection.request("POST", path, body=json.dumps(data, ensure_ascii=False).encode(), headers=headers)
            while True:
                if lease.stopped.is_set():
                    raise APIError(429, "AI_CHANNEL_RESOURCE_BUSY")
                left = remaining()
                ready, _, _ = select.select([stream], [], [], min(0.005, left))
                if ready:
                    break
            if lease.stopped.is_set():
                raise APIError(429, "AI_CHANNEL_RESOURCE_BUSY")
            response = connection.getresponse()
        except BaseException:
            connection.close()
            raise
        wrapped = _TunnelResponse(response, connection)
        if response.status != 200:
            raise HTTPError(self.origin + path, response.status, response.reason, response.headers, wrapped)
        return wrapped

    def _request(self, path, data=None, *, timeout):
        return self._opener(Request(
            self.origin + path, data=None if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        ), timeout=timeout)

    def _json(self, path, data=None, *, timeout=4, limit=512 * 1024):
        with closing(self._request(path, data, timeout=timeout)) as response:
            raw = response.read(limit + 1)
        if len(raw) > limit:
            raise APIError(502, "AI_CHANNEL_BAD_RESPONSE")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise APIError(502, "AI_CHANNEL_BAD_RESPONSE")
        return result

    def _manifest_identity(self, name, timeout):
        identity, size, _ = self._model_manifest(name, timeout)
        return identity, size

    def _model_manifest(self, name, timeout):
        base, tag = name.split(":")
        entries = self._json("/api/tags", timeout=timeout).get("models")
        digests = {item.get("digest") for item in entries or () if isinstance(item, dict)
                   and item.get("name") == name and not item.get("remote_host") and not item.get("remote_model")}
        for relative in ("manifests-v2/ollama.com", "manifests/registry.ollama.ai"):
            manifest = self.root / relative / "library" / base / tag
            try:
                raw = read_plain(manifest, 64 * 1024)
                if sha256(raw).hexdigest() not in digests:
                    continue
                layers = json.loads(raw)["layers"]
                sizes = [layer["size"] for layer in layers if layer["mediaType"].startswith("application/vnd.ollama.image.")]
                if all(type(n) is int and n > 0 for n in sizes) and any(
                    layer["mediaType"] == "application/vnd.ollama.image.model" for layer in layers
                ):
                    weights = [layer.get("digest") for layer in layers
                               if layer["mediaType"] == "application/vnd.ollama.image.model"]
                    return sha256(raw).hexdigest(), sum(sizes), weights
            except (OSError, ValueError, KeyError, TypeError):
                continue
        raise APIError(409, "STUDIO_OLLAMA_MODEL_MISSING")

    def weights_digest(self, model):
        return self._manifest_identity(_model_name(model), 4)[0]

    def critic_identity(self, model):
        name = _model_name(model)
        manifest, _, weights = self._model_manifest(name, 4)
        show = self._json("/api/show", {"model": name}, timeout=4)
        info = show.get("model_info") or {}
        architecture = info.get("general.architecture")
        parameters = info.get("general.parameter_count")
        if (show.get("remote_host") or show.get("remote_model") or "cloud" in show.get("capabilities", ())
                or type(parameters) is not int or parameters < 1 or not isinstance(architecture, str)
                or len(weights) != 1 or not isinstance(weights[0], str)
                or not re.fullmatch(r"sha256:[a-f0-9]{64}", weights[0])
                or self.weights_digest(name) != manifest):
            raise APIError(409, "STUDIO_CRITIC_WEIGHTS_UNVERIFIED")
        return weights[0].removeprefix("sha256:"), architecture.casefold(), parameters

    def _estimate(self, name, context, timeout):
        _, size = self._manifest_identity(name, timeout)
        show = self._json("/api/show", {"model": name}, timeout=timeout)
        info = show.get("model_info") or {}
        arch = info.get("general.architecture")
        if not arch or show.get("remote_host") or show.get("remote_model") or "cloud" in show.get("capabilities", ()):
            raise APIError(409, "STUDIO_OLLAMA_MODEL_MISSING")
        layers = info.get(f"{arch}.block_count")
        width = info.get(f"{arch}.embedding_length")
        heads = info.get(f"{arch}.attention.head_count")
        kv_heads = info.get(f"{arch}.attention.head_count_kv", heads)
        if not all(type(n) is int and n > 0 for n in (layers, width, heads, kv_heads)):
            raise APIError(503, "AI_CHANNEL_RESOURCES_UNVERIFIED")
        key = info.get(f"{arch}.attention.key_length", width // heads)
        value = info.get(f"{arch}.attention.value_length", width // heads)
        if not all(type(n) is int and n > 0 for n in (key, value)):
            raise APIError(503, "AI_CHANNEL_RESOURCES_UNVERIFIED")
        kv_bytes = 2 * (key + value) * kv_heads * layers * context
        return size + kv_bytes + 512 * MIB

    def _resident(self, timeout):
        rows = self._json("/api/ps", timeout=timeout).get("models")
        if not isinstance(rows, list):
            raise APIError(503, "AI_CHANNEL_RESOURCES_UNVERIFIED")
        resident = {}
        for row in rows:
            name = row.get("name") if isinstance(row, dict) else None
            if not isinstance(name, str):
                raise APIError(503, "AI_CHANNEL_RESOURCES_UNVERIFIED")
            resident[name] = row
        return resident

    def pinned_vram(self):
        try:
            resident = self._resident(.25)
        except (APIError, OSError, ValueError):
            return None
        sizes = [resident[name].get("size_vram") for name in self.affinity.pinned & resident.keys()]
        return sum(sizes) if all(type(size) is int and size >= 0 for size in sizes) else None

    def resident_models(self):
        try:
            return sorted(self._resident(.35))
        except (APIError, OSError, ValueError):
            return None

    def _evict(self, name, remaining):
        self._json("/api/chat", {"model": name, "messages": [], "stream": False, "keep_alive": 0},
                   timeout=remaining())
        for _ in range(8):
            resident = self._resident(remaining())
            if name not in resident:
                self._used.pop(name, None)
                self.evictions += 1
                return resident
            sleep(0.05)
        raise APIError(503, "AI_CHANNEL_RESOURCES_UNVERIFIED")

    def _admit(self, name, data, path, remaining, lease):
        def checkpoint():
            if lease.stopped.is_set():
                raise APIError(429, "AI_CHANNEL_RESOURCE_BUSY")

        checkpoint()
        context = CHAT_CONTEXT if path in ("/api/chat", "/api/generate") else 4096
        reservation = self._estimate(name, context, remaining())
        resident = self._resident(remaining())
        self._used = dict.fromkeys(n for n in self._used if n in resident)
        already_resident = name in resident
        options = data.setdefault("options", {})
        if not isinstance(options, dict):
            raise APIError(400, "STUDIO_INVALID_REQUEST")
        if not already_resident:
            while True:
                checkpoint()
                ram, vram = self.resources()
                gpu = vram >= reservation + 256 * MIB
                host_fit = ram >= reservation + 1024 * MIB
                if host_fit and len(resident) < self._limit and (gpu or not vram or not self._used):
                    if not gpu:
                        options["num_gpu"] = 0
                    break
                oldest = next((n for n in self._used if n != name and n not in self.affinity.pinned), None)
                if oldest is None:
                    raise APIError(503, "AI_CHANNEL_RESOURCE_BUSY")
                resident = self._evict(oldest, remaining)
        else:
            # New input on a resident model can still allocate compute buffers.
            ram, _ = self.resources()
            if ram < 1024 * MIB:
                raise APIError(503, "AI_CHANNEL_RESOURCE_BUSY")
        if not already_resident or name in self._used:
            # Keep runner options stable so the daemon can reuse the same KV slot.
            options["num_ctx"] = context
            if already_resident and resident[name].get("size_vram") == 0:
                options["num_gpu"] = 0
            data["keep_alive"] = -1 if name in self.affinity.pinned else 120
        return not already_resident

    def open(self, request, *, timeout):
        url = request.full_url
        if not url.startswith(OLLAMA_ORIGIN + "/"):
            return self._opener(request, timeout=timeout)
        path = url.removeprefix(OLLAMA_ORIGIN)
        if path == "/api/tags" and request.data is None:
            return self._request(path, timeout=timeout)
        if path not in ("/api/chat", "/api/generate", "/api/embed", "/api/embeddings") or not request.data:
            raise APIError(400, "STUDIO_INVALID_REQUEST")
        data = json.loads(request.data)
        name = _model_name(data.get("model"))
        data["model"] = name
        deadline = monotonic() + timeout

        def remaining():
            left = deadline - monotonic()
            if left <= 0:
                raise TimeoutError
            return left

        lease = self.affinity.acquire(name, timeout)
        if lease is None:
            raise APIError(429, "AI_CHANNEL_RESOURCE_BUSY")
        try:
            take_ownership = self._admit(name, data, path, remaining, lease)
            if lease.stopped.is_set():
                raise APIError(429, "AI_CHANNEL_RESOURCE_BUSY")
            with decision_span("ollama.request", route="ollama") as span:
                trace_header = span.traceparent if span else request.get_header("Traceparent")
                if trace_header:
                    response = self._open_inference(path, data, remaining, lease, trace_header=trace_header)
                else:
                    response = self._open_inference(path, data, remaining, lease)
            self.affinity.loaded(lease)
            if take_ownership or name in self._used:
                self._used.pop(name, None)
                self._used[name] = None
            return _LeasedResponse(response, lambda: self.affinity.release(lease))
        except BaseException:
            self.affinity.release(lease)
            raise

    def embed(self, texts):
        """Require a real bge-m3 vector for every input, with no lexical fallback."""
        if not texts or len(texts) > 24 or any(not text.strip() or len(text) > 4000 for text in texts):
            raise APIError(400, "STUDIO_INVALID_TEXT")
        body = json.dumps({"model": "bge-m3", "input": texts, "truncate": False}, ensure_ascii=False).encode()
        try:
            with self.open(Request(OLLAMA_ORIGIN + "/api/embed", data=body), timeout=55) as response:
                data = json.loads(response.read(2 * MIB))
            vectors = data["embeddings"]
            if len(vectors) != len(texts):
                raise ValueError
            normalized = []
            for vec in vectors:
                if len(vec) != 1024 or any(type(x) not in (int, float) or not isfinite(x) for x in vec):
                    raise ValueError
                norm = sqrt(sum(x * x for x in vec))
                if not isfinite(norm) or norm == 0:
                    raise ValueError
                normalized.append([x / norm for x in vec])
            return normalized
        except (OSError, ValueError, KeyError, TypeError):
            raise APIError(503, "AI_CHANNEL_EMBEDDING_UNAVAILABLE") from None

    def chat(self, messages, model, *, forbidden, grammar=None, predict=1600):
        payload = {"model": model, "messages": messages, "stream": False,
                   "options": {"temperature": 0, "num_predict": predict}}
        if grammar is not None:
            payload["format"] = grammar.schema
        body = json.dumps(payload, ensure_ascii=False).encode()
        try:
            with self.open(Request(OLLAMA_ORIGIN + "/api/chat", data=body), timeout=120) as response:
                raw = response.read(128 * 1024 + 1)
            if len(raw) > 128 * 1024 or contains_sensitive_content(raw.decode("utf-8"), forbidden=forbidden):
                raise APIError(502, "STUDIO_SECRET_DETECTED")
            data = json.loads(raw)
            text = data["message"]["content"]
            if not isinstance(text, str) or not text.strip() or contains_sensitive_content(data, forbidden=forbidden):
                raise APIError(502, "STUDIO_SECRET_DETECTED")
            return text
        except (OSError, ValueError, KeyError, TypeError):
            raise APIError(503, "AI_CHANNEL_UNAVAILABLE") from None
