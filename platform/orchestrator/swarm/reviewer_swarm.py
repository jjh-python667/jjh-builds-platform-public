"""Run five bounded, defensive review roles and resume explicitly woken lanes."""

import ast
import json
import os
import re
import subprocess
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from pathlib import Path

from orchestrator.core.event_bus import PlatformEvent, platform_bus
from orchestrator.integrations.devpulse_client import atomic_write
from orchestrator.integrations.shipgate_bridge import ShipGateBridge
from orchestrator.memory.hierarchical_store import parse_memory_text, read_memory
from orchestrator.racing.preview import preview
from .topology import IDENTIFIER, STATUSES, WAKEABLE, Run

ROLES = {
    "child_1": "安全与密钥审计",
    "child_2": "契约与规范一致性",
    "child_3": "前端与移动端边界",
    "child_4": "异常兜底与跨平台",
    "child_5": "测试与回归覆盖",
}
SKIP = {".git", ".venv", ".worktrees", "__pycache__", "node_modules", "state", "history",
        "secrets", "credentials", "memories", "sandbox", "vendor"}
DRIVE = re.compile(r"^[A-Za-z]:[\\/]")


def python_sources(root):
    for directory, folders, filenames in os.walk(root):
        folders[:] = sorted(folder for folder in folders if folder not in SKIP and not folder.startswith("."))
        for name in sorted(filenames):
            path = Path(directory) / name
            if path.suffix == ".py" and not path.is_symlink() and path.stat().st_size <= 512_000:
                yield path


def check_python(root):
    findings = []
    for path in python_sources(root):
        try:
            code = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeError) as exc:
            findings.append({"path": path.relative_to(root).as_posix(), "line": getattr(exc, "lineno", 1),
                             "rule": "invalid Python source"})
            continue
        for node in ast.walk(code):
            rule = None
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                rule = "bare except"
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and DRIVE.match(node.value):
                rule = "hard-coded drive path"
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in {"read_text", "write_text"} and not any(
                    arg.arg == "encoding" and isinstance(arg.value, ast.Constant)
                    and arg.value.value.lower().replace("_", "-") == "utf-8"
                    for arg in node.keywords if isinstance(getattr(arg.value, "value", None), str)
                ) and not (node.args and node.func.attr == "read_text"):
                    rule = "missing explicit UTF-8"
            if rule:
                findings.append({"path": path.relative_to(root).as_posix(), "line": node.lineno, "rule": rule})
        if len(findings) >= 100:
            break
    return findings[:100]


def public_rules(root):
    rules = []
    for name in ("KEY.md", "AGENTS.md"):
        path = root / "memories" / name
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError("Memory files cannot be symbolic links")
        rules.extend(entry["content"] for entry in parse_memory_text(read_memory(path))
                     if entry["scope"] == "global")
    return rules


def static_review(role, root, preview_url=None):
    bridge = ShipGateBridge(root)
    if role == "child_1":
        result = bridge._run("scan", root)
        try:
            tracked = subprocess.run(
                ["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True,
                encoding="utf-8", errors="replace", timeout=10,
            ).stdout.split("\0")
        except (OSError, subprocess.SubprocessError):
            tracked = []
        sensitive_files = sum(
            Path(name).name in {".env", "auth.json"}
            or Path(name).suffix.lower() in {".pem", ".key", ".pfx", ".p12"}
            for name in tracked if name
        )
        failed = sensitive_files or (result and result["status"] == "FAIL")
        return {"status": "failed" if failed else ("done" if result else "waiting"),
                "message": "敏感配置或扫描告警" if failed else ("扫描完成" if result else "ShipGate 不可用"),
                "detail": {"sensitive_config_files": sensitive_files, "scan": result}}
    if role == "child_2":
        rules = public_rules(root)
        # Match declarative path restrictions without interpreting arbitrary prose as code.
        missing = [rule.removeprefix("require-path:").strip() for rule in rules
                   if rule.startswith("require-path:") and not (root / rule.split(":", 1)[1].strip()).exists()]
        return {"status": "failed" if missing else "done", "message": "已校验可自动核验的仓库契约",
                "detail": {"public_rules": len(rules), "missing_required_paths": missing}}
    if role == "child_3":
        if preview_url:
            result = bridge._run("audit", "--", preview_url)
        else:
            dist = root / "dist"
            if not (dist / "index.html").is_file() or dist.resolve() != dist:
                return {"status": "waiting", "message": "等待配置预览 URL 或构建 dist/index.html"}
            with preview(dist) as address:
                result = bridge._run("audit", "--", address)
        details = (result or {}).get("details", {})
        # Public topology carries issue counts without page URLs or console text.
        summary = {
            "dead_links": len(details.get("dead_links", [])),
            "viewports": {name: {category: len(items) for category, items in checks.items()}
                          for name, checks in details.get("viewports", {}).items()},
        }
        return {"status": "waiting" if result is None else ("failed" if result["status"] == "FAIL" else "done"),
                "message": "ShipGate 页面审计" if result else "ShipGate 不可用", "detail": summary}
    if role == "child_4":
        findings = check_python(root)
        return {"status": "failed" if findings else "done", "message": "跨平台及异常处理检查完成",
                "detail": {"findings": findings}}
    tests = sorted(path.relative_to(root).as_posix() for path in python_sources(root)
                   if path.name.startswith("test_"))
    results_path = root / "state" / "swarm-test-results.json"
    results = None
    if results_path.is_file() and not results_path.is_symlink():
        value = json.loads(results_path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or any(type(value.get(key)) is not int or value[key] < 0
                                              for key in ("passed", "failed", "skipped")):
            raise ValueError("Invalid local test results")
        results = {key: value[key] for key in ("passed", "failed", "skipped")}
    status = "failed" if not tests or (results and results["failed"]) else ("done" if results else "waiting")
    return {"status": status, "message": "测试清单与本地运行结果" if results else "等待本地测试运行结果",
            "detail": {"test_files": tests[:100], "test_file_count": len(tests), "results": results}}


def command_review(role, root, preview_url):
    command = json.loads(os.environ["JJH_SWARM_REVIEW_COMMAND"])
    if not isinstance(command, list) or not command or any(not isinstance(arg, str) or not arg for arg in command):
        raise ValueError("JJH_SWARM_REVIEW_COMMAND must be an argv JSON array")
    payload = {"role": role, "task": ROLES[role], "target": str(root),
               "preview_url": preview_url if role == "child_3" else None,
               "rules": public_rules(root) if role == "child_2" else []}
    reply = subprocess.run(command, input=json.dumps(payload), capture_output=True, check=True,
                           encoding="utf-8", errors="replace", timeout=90)
    return json.loads(reply.stdout)


def _execute_role(role, target, preview, executor):
    try:
        result = executor(role, target, preview)
        if (not isinstance(result, dict) or result.get("status") not in STATUSES - {"pending", "running"}
                or not isinstance(result.get("detail", {}), dict)):
            raise ValueError("Invalid review result")
        detail = result.get("detail", {})
        json.dumps(detail, allow_nan=False)
        return {"status": result["status"], "message": str(result.get("message", ""))[:4000],
                "model_name": str(result.get("model_name", ""))[:200], "detail": detail}
    except Exception as exc:
        return {"status": "failed", "message": f"审阅器异常 ({type(exc).__name__})",
                "model_name": "", "detail": {}}


def reviewer_swarm(target_dir, pulse, *, concurrency=5, executor=None, preview_url=None,
                   run_id=None, wake_window=0):
    target = Path(target_dir).resolve()
    if not target.is_dir() or not 1 <= concurrency <= 5 or not 0 <= wake_window <= 300:
        raise ValueError("Expected a target directory, concurrency 1–5 and wake window 0–300")
    executor = executor or (command_review if os.getenv("JJH_SWARM_REVIEW_COMMAND") else static_review)
    if run_id is not None and not IDENTIFIER.fullmatch(run_id):
        raise ValueError("Invalid swarm ID")
    bus = platform_bus(target, pulse)
    run = Run(pulse, "五角色审阅", ROLES, run_id=run_id, bus=bus)
    archive = target / "history" / "swarm" / run.id / "review_report.json"
    if archive.resolve() != archive:
        raise ValueError("Swarm archival path cannot use symbolic links")
    if run_id is None:
        return _review(target, pulse, run, archive, False, concurrency, executor, preview_url, wake_window)
    if not archive.is_file():
        raise LookupError("Swarm run not found")
    lock_path = archive.with_suffix(".lock.db")
    if lock_path.is_symlink():
        raise ValueError("Swarm lock cannot be a symbolic link")
    with closing(sqlite3.connect(lock_path, timeout=0)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                raise ValueError("This swarm is already resuming") from None
            raise
        return _review(target, pulse, run, archive, True, concurrency, executor, preview_url, wake_window)


def _review(target, pulse, run, archive, resume, concurrency, executor, preview_url, wake_window):
    if not resume:
        report = {"run_id": run.id, "roles": {}, "status": "running"}
        active = list(ROLES)
        run.start()
        atomic_write(archive, json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"))
    else:
        report = json.loads(archive.read_text(encoding="utf-8"))
        active = [key for key in ROLES if key not in report["roles"]]

    def publish():
        states = [result["status"] for result in report["roles"].values()]
        completed = sum(state in {"done", "failed"} for state in states)
        status = "running"
        if len(states) == len(ROLES):
            status = "waiting" if any(state in {"waiting", "paused"} for state in states) else (
                "failed" if "failed" in states else "done")
        report["status"] = status
        run.progress(completed, status)
        atomic_write(archive, json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"))

    def execute(keys):
        if not keys:
            return
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            jobs = {}
            for key in keys:
                run.leaf(key, "running")
                jobs[pool.submit(_execute_role, key, target, preview_url, executor)] = key
            for future in as_completed(jobs):
                key = jobs[future]
                result = future.result()
                report["roles"][key] = result
                run.leaf(key, **result)
                publish()

    execute(active)
    deadline = time.monotonic() + wake_window
    while True:
        pulse.flush(timeout=min(1, pulse.http_timeout))
        selected = set(pulse.poll_wake_signals(run.id))
        keys = [key for key, result in report["roles"].items()
                if run.node_id(key) in selected and result["status"] in WAKEABLE]
        execute(keys)
        if report["status"] == "done" or time.monotonic() >= deadline:
            break
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    run.bus.emit(PlatformEvent("swarm_review", run.id, action="swarm-review", status=report["status"]))
    pulse.flush(timeout=min(2, pulse.http_timeout))
    return report
