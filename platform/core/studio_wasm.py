"""Digest-pinned Wasmtime WASI preview1 extensions with explicit capabilities."""

from hashlib import sha256
import json
from pathlib import Path
import re
from threading import Timer

from .quota_router import checked_quota_path
from .service import APIError
from .studio_storage import read_plain


WASM_ROOT = Path(r"${STUDIO_ROOT}\tools\studio-extensions")
IMPORTS = {"pure": frozenset(), "args": frozenset({("wasi_snapshot_preview1", "args_sizes_get")})}


def provisioned_module(root, project, name):
    try:
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", name):
            raise ValueError
        base = checked_quota_path(root)
        spec = json.loads(read_plain(base / "manifest.json", 32 * 1024))[name]
        if spec["project"] != project or spec["capability"] not in IMPORTS:
            raise ValueError
        raw = read_plain(base / (name + ".wasm"), 64 * 1024)
        if sha256(raw).hexdigest() != spec["sha256"]:
            raise ValueError
        return raw, spec["capability"], spec["sha256"]
    except (OSError, TypeError, KeyError, ValueError):
        raise APIError(403, "STUDIO_WASM_NOT_AUTHORIZED") from None


def execute(raw, value, capability):
    try:
        import wasmtime as w
    except ImportError:
        raise APIError(503, "STUDIO_PHASE2_DEPENDENCY") from None
    if (type(value) is not int or not -(2 ** 31) <= value < 2 ** 31
            or capability not in IMPORTS or len(raw) > 64 * 1024 or raw[:4] != b"\0asm"):
        raise APIError(403, "STUDIO_WASM_NOT_AUTHORIZED")
    try:
        with w.Config() as config:
            config.consume_fuel = True
            config.epoch_interruption = True
            config.wasm_threads = False
            config.wasm_memory64 = False
            engine = w.Engine(config)
        with engine, w.Module(engine, raw) as module:
            imported = {(imp.module, imp.name) for imp in module.imports}
            if not imported <= IMPORTS[capability]:
                raise APIError(403, "STUDIO_WASM_CAPABILITY")
            with w.Store(engine) as store, w.Linker(engine) as linker:
                store.set_limits(memory_size=2 * 1024 * 1024, table_elements=64, instances=1, tables=1, memories=1)
                store.set_fuel(250_000)
                store.set_epoch_deadline(1)
                wasi = w.WasiConfig()
                wasi.argv = []
                wasi.env = []
                store.set_wasi(wasi)
                linker.define_wasi()
                deadline = Timer(.25, engine.increment_epoch)
                deadline.start()
                try:
                    instance = linker.instantiate(store, module)
                    func = instance.exports(store).get("run")
                    if not isinstance(func, w.Func):
                        raise APIError(403, "STUDIO_WASM_ABI")
                    signature = func.type(store)
                    if signature.params != [w.ValType.i32()] or signature.results != [w.ValType.i32()]:
                        raise APIError(403, "STUDIO_WASM_ABI")
                    return func(store, value)
                finally:
                    deadline.cancel()
                    deadline.join()
    except (w.Trap, w.WasmtimeError):
        raise APIError(409, "STUDIO_WASM_TRAPPED") from None
