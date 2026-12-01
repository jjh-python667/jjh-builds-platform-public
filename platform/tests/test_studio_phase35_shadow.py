"""Native NTFS, Job Object and real HTTP delivery acceptance on a private project."""

import ctypes
from ctypes import wintypes
from difflib import unified_diff
import json
import os
from pathlib import Path
import sys
from threading import Event, Thread
from time import monotonic, perf_counter, sleep
from uuid import uuid4

import pytest

from core.relay_decision_deck import MODES, MultiRequest
from core.service import APIError
from core.shadow_worktree import Graveyard
from core.studio_shadow import _git
from core.win32_shadow import run_contained
from test_studio_phase3 import isolated, make_task, selection


pytestmark = pytest.mark.skipif(os.name != "nt", reason="requires native Windows Job Objects and NTFS")
FILES = {
    "calc.py": "def subtotal(units, price):\n    return units + price\n",
    "balance.py": "def balance(total, paid):\n    return total + paid\n",
}
ORACLE = """import os
from pathlib import Path
import pytest
from calc import subtotal
from balance import balance

@pytest.mark.parametrize('units, price, paid, expected', [(3, 5, 6, 9), (0, 10, 1, -1), (2, 4, 8, 0)])
def test_payment(units, price, paid, expected):
    assert balance(subtotal(units, price), paid) == expected

def test_readonly_inputs(tmp_path):
    with pytest.raises(PermissionError):
        with open('calc.py', 'ab'):
            pass
    assert Path(os.environ['TMPDIR']) in tmp_path.parents
    assert Path(os.environ['PYTEST_CACHE_DIR']).parent == Path(os.environ['TMPDIR'])
    assert Path(os.environ['PYTHONPYCACHEPREFIX']).parent == Path(os.environ['TMPDIR'])
"""


def _record(section, data):
    target = os.environ.get("STUDIO_PHASE35_SHADOW_METRICS")
    if target:
        path = Path(target)
        output = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        output[section] = data
        path.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def payment_proposal():
    changes = {"calc.py": ("units + price", "units * price"), "balance.py": ("total + paid", "total - paid")}
    edits = [{"path": path, "old": old, "new": new} for path, (old, new) in changes.items()]
    diffs = []
    for path, text in FILES.items():
        old, new = changes[path]
        diffs.extend(unified_diff(text.splitlines(keepends=True), text.replace(old, new).splitlines(keepends=True),
                                  fromfile="a/" + path, tofile="b/" + path))
    return {"files": list(FILES), "checks": [{"kind": "pytest", "paths": ["test_payments.py"]}],
            "proposals": {MODES[0]: {"edits": edits}, MODES[1]: {"patch": "".join(diffs)}}}


def _plan(client, task, url):
    start = client.call("POST", url, {**payment_proposal(), "revision": task["revision"]}, want=202)
    result_url = url + "/" + start["id"]
    deadline = monotonic() + 120
    while monotonic() < deadline:
        deck = client.call("GET", result_url)
        if deck["state"] != "preparing":
            assert deck["state"] == "ready", deck
            assert all("error" not in option for option in deck["options"]), deck["options"]
            return result_url + "/select", deck
        sleep(.08)
    pytest.fail("Three-branch decision timed out")


def test_multifile_real_v2_delivery_and_stale_fence(tmp_path):
    with isolated(tmp_path) as (client, source, gw, tokens, app, models):
        for path, text in {**FILES, "test_payments.py": ORACLE}.items():
            (source / path).write_bytes(text.encode())
        _git(source, "add", "-A")
        _git(source, "commit", "-m", "Payment fixture and protected pytest oracle")
        baseline = _git(source, "rev-parse", "HEAD")
        task, url = make_task(gw, tokens, description="Correct subtotal and outstanding balance.")
        started = perf_counter()
        sign, deck = _plan(client, task, url)
        first_deck_ms = (perf_counter() - started) * 1000
        original_test = (source / "test_payments.py").read_bytes()
        (source / "test_payments.py").write_bytes(original_test + b"# concurrent drift\n")
        stale = client.call("POST", sign, selection(deck), want=409)
        assert stale["error"] == "STUDIO_DECISION_STALE"
        assert not list(gw.v40.sandbox_base.rglob("phase3-*"))
        (source / "test_payments.py").write_bytes(original_test)
        sign, replay = _plan(client, task, url)
        signed = selection(replay, MODES[1])
        delivery = client.call("POST", sign, signed)
        assert delivery["receipt"]["verifier_status"] == "SUCCESS"
        assert client.call("POST", sign, signed) == delivery
        bundle, = gw.v40.sandbox_base.rglob("phase3-*")
        assert (bundle / "calc.py").read_text().endswith("return units * price\n")
        assert (bundle / "balance.py").read_text().endswith("return total - paid\n")
        assert (bundle / "decision.json").is_file() and (bundle / "relay.bundle").is_file()
        _git(source, "bundle", "verify", str(bundle / "relay.bundle"))
        assert _git(source, "rev-parse", "HEAD") == baseline and _git(source, "status", "--porcelain") == ""
        shadow = app.decision_deck
        assert shadow.graveyard.drain()
        assert not list(shadow.shadow_root.glob(".branch-*")) and not list(shadow.graveyard.grave.iterdir())
        assert not models.calls
        first = deck["options"]
        assert [opt["kind"] for opt in first] == list(MODES)
        assert [opt["exit_code"] for opt in first] == [0, 0, 1]
        assert [opt["baseline_passed"] for opt in first] == [1, 1, 1]
        assert [opt["tests"]["passed"] for opt in first] == [4, 4, 1]
        assert all(opt["tests"]["job_object_used"] for opt in first)
        assert all(opt["creation_ms"] < 120 for opt in first)
        _record("three_branches", {"port": client.port, "protocol": "/v2", "first_deck_ms": round(first_deck_ms, 3),
                "branches": [{key: opt[key] for key in ("kind", "creation_ms", "cleanup_ms", "baseline_passed",
                                                         "exit_code", "tests", "commit", "files")} for opt in first],
                "stale_http_status": 409, "published": delivery["receipt"]["verifier_status"],
                "delivery_artifacts": len(delivery["receipt"]["artifacts"]), "delivered_source_files": 2,
                "main_workspace_changes": 0, "branch_residue": 0, "graveyard_residue": 0, "model_calls": len(models.calls)})


def test_ntfs_directory_lock_and_job_tree(tmp_path):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    yard = Graveyard(tmp_path)
    area = tmp_path / (".branch-" + uuid4().hex)
    area.mkdir()
    lock = kernel.CreateFileW(str(area), 0x80000000, 3, None, 3, 0x02000000, None)
    assert lock != ctypes.c_void_p(-1).value
    cancel, status = Event(), {}
    marker = area / "child.json"
    child = "import os,pathlib,time; f=open('held.txt','w'); pathlib.Path('child.json').write_text(str(os.getpid())); time.sleep(30)"
    parent = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-I','-c',sys.argv[1]]); time.sleep(30)"
    interpreter = getattr(sys, "_base_executable", sys.executable)
    def launch():
        status.update(run_contained([interpreter, "-I", "-c", parent, child], area, os.environ.copy(),
                                    None, area / "job.log", max_processes=3, cancel=cancel, timeout=15))
    thread = Thread(target=launch)
    thread.start()
    try:
        deadline = monotonic() + 8
        while not marker.is_file() and monotonic() < deadline:
            sleep(.01)
        assert marker.is_file()
        child_pid = int(marker.read_text())
        child_handle = kernel.OpenProcess(0x00100000, False, child_pid)
        assert child_handle
        try:
            cancel.set()
            thread.join(8)
            assert status.get("cancelled") and status.get("job_tree_terminated")
            assert kernel.WaitForSingleObject(child_handle, 0) == 0
        finally:
            kernel.CloseHandle(child_handle)
        started = perf_counter()
        yard.retire(area)
        retire_ms = (perf_counter() - started) * 1000
        deadline = monotonic() + 3
        while not yard.retries and monotonic() < deadline:
            sleep(.01)
        assert yard.retries and area.exists()
    finally:
        kernel.CloseHandle(lock)
        cancel.set()
        thread.join(8)
    assert yard.drain() and not area.exists() and not list(yard.grave.iterdir())
    yard.close()
    _record("ntfs_and_job", {"parent_pid": status["pid"], "child_pid": child_pid,
            "cancelled": status["cancelled"], "job_drained": status["job_tree_terminated"],
            "child_handle_signalled": True, "native_directory_lock": True, "retire_ms": round(retire_ms, 3),
            "background_retries": yard.retries, "main_thread_permission_errors": 0, "graveyard_residue": 0})


def test_refuses_edit_to_registered_oracle():
    with pytest.raises(APIError) as denied:
        MultiRequest.parse({"files": ["test_accounting.py"], "checks": [{"kind": "pytest", "paths": ["test_accounting.py"]}],
                            "revision": 1})
    assert denied.value.status == 403

