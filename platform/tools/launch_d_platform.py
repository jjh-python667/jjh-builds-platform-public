"""Unified D-drive launcher, pre-flight path auditor, and local loopback server runner.

Examples:
  Audit D-drive containment paths & child environment:
    py -3 -X utf8 -B tools/launch_d_platform.py --check-paths

  Run any command with enforced D-drive TEMP/TMP/cache/browser paths:
    py -3 -X utf8 -B tools/launch_d_platform.py --exec py -3 -X utf8 -B -m unittest discover -s tests -p "test_*.py"

  Start Control Center on 127.0.0.1:18767 backed by D-drive state & logs:
    py -3 -X utf8 -B tools/launch_d_platform.py --serve --port 18767
"""

import argparse
import errno
from contextlib import ExitStack
from hashlib import sha256
import sqlite3
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread

ROOT = Path(__file__).resolve().parent.parent
RETIRED_DEMO_ROLE_DIGESTS = {
    "grokbot": "cae473e28d1d62b61d90f63f189b0cdd3890a6dac701baa98ffb0fc67d2bd500",
    "codex": "3918ae27ee8dc34a9446393624e1d86ecaf923ed1cfa3b3835fb0d9f0f682f90",
    "deepseek": "20ab889f5dae75edcd5d0ecf6397e64b4de10a36d8049802e2762f67432e649a",
    "claude-cage": "9766c6cb2ad9801c464a2b04e97759f06c7b1c5a1c60196f77ce6bf019de0cbf",
    "mock-agent": "ae8f6cd41e54f116c4cb3fe67f572cb520404c2b27c140a7b31d73bf1815cdd9",
    "chatgpt-review": "40f21e7a077f083e20ce9383f5b61cd73a626aaf5f49953e3d6e8b363f7e55e5",
}
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.d_runtime import (
    DEFAULT_D_RUNTIME_ROOT,
    DRuntimePathError,
    audit_d_runtime_paths,
    build_child_env,
    ensure_d_runtime_layout,
    summarize_env_paths,
)


def cmd_check_paths(runtime_root: Path) -> int:
    try:
        layout = ensure_d_runtime_layout(runtime_root)
        audit = audit_d_runtime_paths(layout)
        child_env = build_child_env(layout)
        env_check = summarize_env_paths(child_env, layout.root)
    except DRuntimePathError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error_code": exc.code,
                    "offending_path": exc.path,
                    "detail": exc.detail,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2
    print(
        json.dumps(
            {
                "ok": bool(audit["ok"] and env_check["ok"]),
                "layout": layout.as_dict(),
                "path_audit": audit,
                "child_env_check": env_check,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if (audit["ok"] and env_check["ok"]) else 2


def cmd_exec(runtime_root: Path, argv_cmd) -> int:
    if not argv_cmd:
        print("ERROR: --exec requires a command after it", file=sys.stderr)
        return 2
    try:
        layout = ensure_d_runtime_layout(runtime_root)
        child_env = build_child_env(layout)
    except DRuntimePathError as exc:
        print(
            json.dumps(
                {"ok": False, "error_code": exc.code, "offending_path": exc.path, "detail": exc.detail},
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2
    # Resolve command relative paths against REPO_ROOT cleanly; keep cwd inside repo or D:
    proc = subprocess.run(argv_cmd, cwd=str(ROOT), env=child_env)
    return int(proc.returncode)


def protect_operator_value(value: str, *, decrypt: bool = False) -> str:
    # Windows DPAPI scopes the saved setting to this Windows account.
    operation = (
        "[Console]::Write([Text.Encoding]::ASCII.GetString("
        "[Security.Cryptography.ProtectedData]::Unprotect([Convert]::FromBase64String($v), $null, $scope)))"
        if decrypt else
        "[Console]::Write([Convert]::ToBase64String("
        "[Security.Cryptography.ProtectedData]::Protect([Text.Encoding]::ASCII.GetBytes($v), $null, $scope)))"
    )
    command = (
        "[void][Reflection.Assembly]::LoadWithPartialName('System.Security'); "
        "$scope = [Security.Cryptography.DataProtectionScope]::CurrentUser; "
        "$v = [Console]::In.ReadToEnd(); " + operation
    )
    system_root = Path(os.environ.get("SystemRoot", r"${WINDIR}"))
    powershell = system_root / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference = 'Stop'; " + command],
        input=value, capture_output=True, text=True, timeout=15,
    )
    if result.returncode or not result.stdout:
        raise ValueError("Windows could not protect or read the operator passphrase.")
    return result.stdout


def save_operator_passphrase(runtime_root: Path, value: str) -> None:
    layout = ensure_d_runtime_layout(runtime_root)
    protected = protect_operator_value(value)
    secrets_dir = layout.root / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    target = secrets_dir / "operator-passphrase.dpapi"
    import tempfile
    with tempfile.NamedTemporaryFile(
        dir=secrets_dir, mode="w", encoding="ascii", delete=False
    ) as pending:
        pending.write(protected)
    try:
        os.replace(pending.name, target)
    finally:
        Path(pending.name).unlink(missing_ok=True)


def _set_operator_passphrase_cli(runtime_root: Path) -> int:
    import getpass

    from core.v24_platform import OPERATOR_PASSPHRASE

    print(
        "当前 Python 环境未包含可用的 tkinter，已切换为终端无回显口令设置"
        "（仅允许英文字母、数字、连字符或下划线）。",
        flush=True,
    )
    is_tty = bool(sys.stdin is not None and hasattr(sys.stdin, "isatty") and sys.stdin.isatty())
    max_attempts = 3 if is_tty else 1
    for _ in range(max_attempts):
        value = ""
        confirmation = ""
        try:
            try:
                value = getpass.getpass("新口令: ")
                confirmation = getpass.getpass("确认口令: ")
            except (EOFError, KeyboardInterrupt):
                print("\n已取消口令设置。", file=sys.stderr, flush=True)
                return 1
            if not OPERATOR_PASSPHRASE.fullmatch(value):
                print("格式无效：请使用英文字母、数字、连字符或下划线。", file=sys.stderr, flush=True)
                continue
            if value != confirmation:
                print("口令不一致：两次输入的口令不相同，请重新确认。", file=sys.stderr, flush=True)
                continue
            try:
                save_operator_passphrase(runtime_root, value)
            except (DRuntimePathError, ValueError, OSError, subprocess.SubprocessError):
                print("保存失败：无法加密或保存口令，请检查本机运行目录权限。", file=sys.stderr, flush=True)
                return 2
            print("已保存：重启 JJH Builds 平台服务后生效。", flush=True)
            return 0
        finally:
            value = ""
            confirmation = ""
    return 2


def cmd_set_operator_passphrase(runtime_root: Path) -> int:
    try:
        import tkinter as tk
        from tkinter import messagebox, ttk
    except ImportError:
        return _set_operator_passphrase_cli(runtime_root)

    from core.v24_platform import OPERATOR_PASSPHRASE

    try:
        window = tk.Tk()
    except tk.TclError:
        return _set_operator_passphrase_cli(runtime_root)
    window.title("设置 JJH Builds 管理员口令")
    window.resizable(False, False)
    form = ttk.Frame(window, padding=18)
    form.grid(sticky="nsew")
    ttk.Label(form, text="英文字母、数字、连字符或下划线").grid(
        row=0, columnspan=2, sticky="w", pady=(0, 12)
    )
    entries = []
    for row, label in enumerate(("新口令", "确认口令"), start=1):
        ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10))
        entry = ttk.Entry(form, width=35, show="●")
        entry.grid(row=row, column=1, sticky="ew", pady=4)
        entries.append(entry)

    visible = tk.BooleanVar(master=window, value=False)

    def toggle_visibility():
        for entry in entries:
            entry.configure(show="" if visible.get() else "●")

    ttk.Checkbutton(form, text="显示口令", variable=visible, command=toggle_visibility).grid(
        row=3, column=1, sticky="w", pady=4
    )

    def save(event=None):
        value, confirmation = (entry.get() for entry in entries)
        if not OPERATOR_PASSPHRASE.fullmatch(value):
            messagebox.showerror("格式无效", "请使用英文字母、数字、连字符或下划线。", parent=window)
            return
        if value != confirmation:
            messagebox.showerror("口令不一致", "请重新确认口令。", parent=window)
            return
        try:
            save_operator_passphrase(runtime_root, value)
        except (DRuntimePathError, ValueError, OSError, subprocess.SubprocessError):
            messagebox.showerror("保存失败", "无法加密或保存口令，请检查本机运行目录权限。", parent=window)
            return
        for entry in entries:
            entry.delete(0, "end")
        messagebox.showinfo("已保存", "重启 JJH Builds 平台服务后生效。", parent=window)
        window.destroy()

    ttk.Button(form, text="保存", command=save).grid(row=4, column=1, sticky="e", pady=(10, 0))
    window.bind("<Return>", save)
    window.bind("<Escape>", lambda event: window.destroy())
    entries[0].focus_set()
    window.mainloop()
    return 0


def serve_with_supervisor(server, runtime):
    if os.environ.get("JJH_18767_SUPERVISED") != "1" or server.server_port != 18767:
        server.serve_forever()
        return False
    from threading import Event

    request = runtime / "logs" / "18767.restart"
    server.operator_shutdown_enabled = True
    stop, restart = Event(), Event()

    def listen():
        while not stop.wait(0.2):
            try:
                request.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                continue
            if not server.begin_operator_shutdown():
                return
            restart.set()
            server.shutdown()
            return

    worker = Thread(target=listen, name="18767-restart", daemon=True)
    worker.start()
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        stop.set()
    return restart.is_set()


def configure_aggregation(server, evolution, studio, stack, runtime, safety):
    workflow_dependencies = runtime / "build" / "workflow-deps-3.2.2"
    if workflow_dependencies.is_dir() and str(workflow_dependencies) not in sys.path:
        sys.path.insert(0, str(workflow_dependencies))

    from time import time
    from core.aggregation import Aggregation
    from core.aggregation_probes import ProbeAdapters, setting
    from core.evolution_reviewer import enroll_local_reviewer
    from core.goals import Goals
    from core.openai_v1_proxy import LocalCompletions
    from core.operations_settings import OperationsSettings
    from core.platform_connectivity import Connectivity
    from core.platform_credentials import PlatformCredentials
    from core.platform_v2_http import MEMORY
    from core.warmup import Warmup
    from core.vm_entitlements import VMEntitlements
    from core.command_dispatcher import CommandDispatcher
    from core.evolution import _atomic_text
    from core.intelligence.autonomous_evolver import AutonomousEvolver

    origin = f"http://127.0.0.1:{server.server_port}"
    credentials = PlatformCredentials(runtime, setting)
    connectivity = Connectivity()
    adapters = ProbeAdapters(runtime, origin, safety, credentials=credentials, connectivity=connectivity)
    aggregation = Aggregation(adapters, disabled=("grok_api",), connectivity=connectivity)
    aggregation.platform_credentials = credentials
    with evolution.gw.transaction() as db:
        aggregation.disabled.update(evolution._state(db, "aggregation_disabled") or [])
    heartbeat_path = runtime / "logs" / "18767.heartbeat.json"

    def heartbeat():
        try:
            sample = json.loads(heartbeat_path.read_text(encoding="utf-8"))
            return (sample["healthy"] is True and sample["child_pid"] == os.getpid()
                    and sample["supervisor_pid"] == os.getppid() and 0 <= time() - sample["unix_ms"] / 1000 <= 12)
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def release_ready():
        try:
            current = studio.releases._current()["release"]
            return bool(current and studio.releases.verify(current, require_compatible=True))
        except (OSError, ValueError, RuntimeError, APIError):
            return False

    from core.service import APIError
    server.platform_v2 = LocalCompletions(evolution, aggregation, credentials, connectivity, setting, MEMORY)
    stack.callback(server.platform_v2.close)
    server.operations_settings = evolution.operations_settings = OperationsSettings(evolution.gw, runtime)
    enroll_local_reviewer(evolution.gw, runtime, disallowed_digests=RETIRED_DEMO_ROLE_DIGESTS.values())
    server.goals = evolution.goals = Goals(evolution)
    server.entitlements = VMEntitlements(evolution, safety, connectivity, runtime)
    server.entitlements.recover_interrupted_warmups()
    server.entitlements.sync()
    server.warmup = evolution.warmup = Warmup(evolution, safety, connectivity, runtime,
                                               entitlements=server.entitlements)
    server.commands = CommandDispatcher(server.platform_v2, server.warmup, server.entitlements, ROOT, runtime)
    server.warmup.dispatch_receipt = aggregation.record_dispatch
    memory_path = evolution.host.path_guard(evolution.host.root / "PROJECT_MEMORY_V2.md")
    if not memory_path.exists():
        memory_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_text(memory_path, MEMORY)
    server.aggregation_probes = adapters
    server.aggregation = aggregation
    server.supervisor_ready = heartbeat
    server.autonomous = AutonomousEvolver(evolution, aggregation, safety, heartbeat, release_ready)
    evolution.autonomous = server.autonomous
    server.intelligence.aggregation = aggregation
    studio.models.aggregation = aggregation
    studio.models.router.aggregation = aggregation
    stack.callback(adapters.close)
    stack.callback(server.autonomous.close)
    stack.callback(aggregation.close)
    stack.callback(server.commands.close)
    stack.callback(server.warmup.close)
    aggregation.start()


def cmd_serve(
    runtime_root: Path,
    port: int,
    seed_demo: bool,
    fleet_config: Path | None = None,
    quota_runtime_dir: Path | None = None,
    studio_root: Path | None = None,
    vm_manager: Path | None = None,
    vm_chrome_probe: Path | None = None,
    aesthetic_audit: bool = False,
) -> int:
    try:
        layout = ensure_d_runtime_layout(runtime_root)
        child_env = build_child_env(layout)
    except DRuntimePathError as exc:
        print(
            json.dumps(
                {"ok": False, "error_code": exc.code, "offending_path": exc.path, "detail": exc.detail},
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2

    # Apply D-drive child paths to current server process WITHOUT modifying global OS env
    os.environ.update(child_env)
    os.environ["JJH_ANTIGRAVITY_VM_ONLY"] = "1"
    if port == 18767 and not seed_demo:
        os.environ["GROK_ENABLED"] = "false"
        os.environ["JJH_PLATFORM_V2"] = "1"
    from core.dispatch_phase2 import Dispatch
    from core.evolution import Evolution
    from core.evolution_host import EvolutionHost
    from core.evolution_push import EvolutionPush
    from core.d_runtime import validate_d_managed_path
    from core.http_api import LocalServer
    from core.intelligence.safety_conformal import SafetyGuard
    from core.local_browser_console import LocalBrowserConsole
    from core.local_vm import LocalVMs
    from core.service import Platform
    from core.studio_http import Studio
    from core.studio_storage import STUDIO_ROOT, STUDIO_SECRET_DIR
    from core.v24_platform import OPERATOR_PASSPHRASE, PlatformV24
    from secrets import token_urlsafe

    read_only_fleet = fleet_config is not None and os.environ.get("JJH_FLEET_READ_ONLY") == "1"
    selected_studio_root = studio_root
    if selected_studio_root is None and os.name == "nt" and port == 18767 and not seed_demo:
        if (STUDIO_ROOT / "current.json").is_file():
            selected_studio_root = STUDIO_ROOT
    studio = None
    if selected_studio_root is not None:
        try:
            # Explicit development roots get a vault in their isolated launcher runtime.
            vault = (STUDIO_SECRET_DIR if port == 18767 and not seed_demo
                     else layout.root / "studio-vault")
            studio = Studio(selected_studio_root, vault)
        except (OSError, ValueError):
            print("Invalid Studio storage or vault location.", file=sys.stderr)
            return 2

    if seed_demo:
        from tools.run_m1_m2_m3_demo import DEMO_TOKENS, seed_and_verify

        ctx = seed_and_verify(layout.state, run_browser_smoke=False)
        platform, gw = ctx["platform"], ctx["gw"]
    else:
        platform = Platform(layout.state)
        passphrase_path = layout.root / "secrets" / "operator-passphrase.dpapi"
        try:
            custom = None
            if passphrase_path.exists():
                custom = protect_operator_value(
                    passphrase_path.read_text(encoding="ascii"), decrypt=True
                )
                if not OPERATOR_PASSPHRASE.fullmatch(custom):
                    raise ValueError("Invalid stored operator passphrase.")
                if sha256(custom.encode("ascii")).hexdigest() in RETIRED_DEMO_ROLE_DIGESTS.values():
                    raise ValueError("Operator passphrase conflicts with another role.")
            if custom is None:
                raise ValueError(
                    "Non-demo launch requires a private DPAPI operator passphrase "
                    "(run --set-operator-passphrase first)."
                )
            gw = PlatformV24(platform, tokens={"operator": custom}, timeout=30, lock_ttl=120, enable_v40=True)
            digest = sha256(custom.encode("ascii")).hexdigest()
            with gw.transaction() as conn:
                conn.execute(
                    "UPDATE v24_subjects SET token_sha256=?, updated_at=? "
                    "WHERE subject_id='operator' AND token_sha256<>?",
                    (digest, gw.clock(), digest),
                )
                conn.executemany("""UPDATE v24_subjects SET status='disabled',updated_at=?
                    WHERE subject_id=? AND token_sha256=? AND status='active'""",
                    [(gw.clock(), subject, old) for subject, old in RETIRED_DEMO_ROLE_DIGESTS.items()])
        except (OSError, ValueError, sqlite3.IntegrityError, subprocess.SubprocessError):
            platform.close()
            if studio is not None:
                studio.prewarmer.close()
                studio.memory.close()
            print("Could not load operator credentials. Reset the passphrase locally.", file=sys.stderr)
            return 2

    op_key, rev_key = token_urlsafe(32), token_urlsafe(32)
    secrets_dir = layout.root / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    grokbot_cfg = secrets_dir / "grokbot-client.json"
    browser_console = LocalBrowserConsole(layout.root)
    srv = None
    try:
        with ExitStack() as stack, LocalServer(port, platform, op_key, rev_key, platform_v24=gw, studio=studio) as srv:
            if fleet_config is not None:
                from orchestrator.fleet.host import FleetRuntime

                srv.fleet = stack.enter_context(FleetRuntime(fleet_config, read_only=read_only_fleet))
            srv.local_browser_console = browser_console
            safety = SafetyGuard()
            srv.local_vms = LocalVMs(layout.state, vm_manager=vm_manager, safety=safety)
            def evolution_path(path):
                return validate_d_managed_path(path, layout.root)

            evo_host = EvolutionHost(gw, ROOT, evolution_path(layout.root / "evolution"),
                                     srv.server_address[0], evolution_path, vm_manager=vm_manager,
                                     archive_root=layout.root / "archives")
            grokbot_inbox = Path(os.environ.get("JJH_GROKBOT_INBOX")
                                 or Path.home() / ".grokbot" / "codex-grok-bridge")
            push = EvolutionPush(grokbot_inbox) if port == 18767 and not seed_demo else None
            gw.evolution = Evolution(gw, ROOT, evo_host, push=push)
            gw.evolution.safety = safety
            gw.evolution.freeze_archive = read_only_fleet and port == 18767
            if studio is not None:
                from core.intelligence.workbench import IntelligenceWorkbench

                srv.intelligence = IntelligenceWorkbench(gw.evolution, studio, audit_enabled=aesthetic_audit)
                gw.evolution.intelligence = srv.intelligence
                gw.provider_registry = srv.intelligence.registry
                stack.enter_context(srv.intelligence.running(f"http://127.0.0.1:{srv.server_port}"))
            stack.enter_context(gw.evolution.running())
            if vm_chrome_probe is not None:
                from core.vm_chrome_probe import ChromeProbe

                bridge = ChromeProbe(vm_chrome_probe, layout.state, srv.local_vms.vmware)
                try:
                    srv.vm_chrome_probe = stack.enter_context(bridge)
                    srv.vm_chrome_probe_error = None
                except OSError as exc:
                    if not read_only_fleet or (exc.errno != errno.EADDRNOTAVAIL
                                               and getattr(exc, "winerror", None) != 10049):
                        raise
                    srv.vm_chrome_probe = None
                    srv.vm_chrome_probe_error = "EADDRNOTAVAIL"
                    print("VM Chrome probe unavailable: its listen address is not assigned.",
                          file=sys.stderr, flush=True)
            from core.quota_router import DEFAULT_QUOTA_RUNTIME_DIR, QuotaRouter

            resolved_quota_dir = (
                quota_runtime_dir
                or (Path(os.environ["JJH_QUOTA_RUNTIME_DIR"]) if os.environ.get("JJH_QUOTA_RUNTIME_DIR") else None)
                or (layout.root if Path(os.path.abspath(str(runtime_root))) != Path(os.path.abspath(str(DEFAULT_D_RUNTIME_ROOT))) else DEFAULT_QUOTA_RUNTIME_DIR)
            )
            srv.quota_router = QuotaRouter(
                runtime_dir=resolved_quota_dir,
                fleet_getter=lambda: getattr(srv, "fleet", None),
            )
            if studio is not None and port == 18767 and not seed_demo:
                configure_aggregation(srv, gw.evolution, studio, stack, layout.root, safety)
            srv.phase2_dispatch = Dispatch(layout.root, quota_router=srv.quota_router)
            if not read_only_fleet:
                # A reopened database does not repopulate the in-memory bootstrap credentials.
                grokbot_token = gw.credentials.get("grokbot")
                import tempfile

                token_path = secrets_dir / "grokbot-token.dpapi"
                if os.name == "nt" and not token_path.exists():
                    if grokbot_token is None and grokbot_cfg.is_file():
                        previous_config = json.loads(grokbot_cfg.read_text(encoding="utf-8-sig"))
                        grokbot_token = previous_config.get("grokbot_token")
                    if grokbot_token and sha256(grokbot_token.encode("ascii")).hexdigest() not in RETIRED_DEMO_ROLE_DIGESTS.values():
                        from core.ai_ecosystem import _dpapi
                        sealed = _dpapi(grokbot_token.encode("ascii"), encrypt=True)
                        with tempfile.NamedTemporaryFile(dir=secrets_dir, suffix=".tmp", delete=False) as token_file:
                            token_file.write(sealed)
                            token_file.flush()
                            os.fsync(token_file.fileno())
                        try:
                            os.replace(token_file.name, token_path)
                        finally:
                            Path(token_file.name).unlink(missing_ok=True)
                grokbot_payload = json.dumps(
                    {
                        "base_url": f"http://127.0.0.1:{srv.server_port}",
                        "project_id": "demo",
                        "quota_snapshot_path": r"${WORK_CACHE_ROOT}\GrokBotOps\quota-snapshot.json",
                        "capture_quota_script": r"${WORK_CACHE_ROOT}\GrokBotOps\capture-quota.ps1",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                with tempfile.NamedTemporaryFile(
                    dir=secrets_dir, suffix=".tmp", mode="w", encoding="utf-8", delete=False
                ) as pending_cfg:
                    pending_cfg.write(grokbot_payload)
                    pending_cfg.flush()
                    os.fsync(pending_cfg.fileno())
                try:
                    os.replace(pending_cfg.name, grokbot_cfg)
                finally:
                    Path(pending_cfg.name).unlink(missing_ok=True)
            print(f"JJH Builds Control Center: http://127.0.0.1:{srv.server_port}/", flush=True)
            print(f"  Runtime Root : {layout.root}", flush=True)
            print(f"  State DB Dir : {layout.state}", flush=True)
            print(f"  Browser Dir  : {layout.browser_userdata}", flush=True)
            print(f"  Logs / Shots : {layout.logs} | {layout.screenshots}", flush=True)
            print(f"  GrokBot Cfg  : {grokbot_cfg}", flush=True)
            print("  Operator Tok : hidden", flush=True)
            print("  Reviewer Tok : hidden", flush=True)
            print(f"  GrokBot Cli  : configured in grokbot-client.json (token redacted here)", flush=True)
            try:
                if studio is not None:
                    codex = getattr(getattr(studio, "models", None), "codex", None)
                    if codex is not None and not read_only_fleet:
                        c_info = codex.probe(force=True)
                        c_label = (
                            f"{c_info.get('status_label')} ({c_info.get('version') or 'codex'}, {c_info.get('auth_mode') or 'local'})"
                            if c_info.get("available")
                            else f"{c_info.get('status_label') or '未就绪'}（待配置真实执行器）"
                        )
                        print(f"  Codex CLI    : {c_label}", flush=True)
                    from core.autonomy_http import get_autonomy

                    get_autonomy(srv).start_background(interval_s=20.0, server=srv)
                if serve_with_supervisor(srv, layout.root):
                    return 75
            except KeyboardInterrupt:
                pass
    finally:
        try:
            if studio is not None and getattr(srv, "autonomy", None) is not None:
                srv.autonomy.close()
            if studio is not None:
                codex = getattr(getattr(studio, "models", None), "codex", None)
                if codex is not None:
                    codex.close()
                studio.prewarmer.close()
                studio.memory.close()
            browser_console.close()
        finally:
            platform.close()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--runtime-root",
        type=Path,
        default=Path(os.environ.get("JJH_RUNTIME_ROOT") or DEFAULT_D_RUNTIME_ROOT),
        help="Managed D-drive runtime root (rejects C-drive or junctions escaping root).",
    )
    parser.add_argument("--check-paths", action="store_true", help="Pre-flight check all D-drive runtime & env paths.")
    parser.add_argument("--serve", action="store_true", help="Start 127.0.0.1 loopback server using managed D-drive state.")
    parser.add_argument("--aesthetic-audit", action="store_true", help="Measure the active Studio release with an isolated headless browser.")
    parser.add_argument("--port", type=int, default=18767, help="Loopback TCP port (default: 18767).")
    parser.add_argument("--seed-demo", action="store_true", help="Seed demo data when starting with --serve.")
    parser.add_argument("--vm-manager", type=Path, help="Use the local VMware PowerShell manager.")
    parser.add_argument("--vm-chrome-probe", type=Path, help="Enable the private VM-vm-alpha Chrome probe relay.")
    parser.add_argument("--fleet-config", type=Path, help="Enable M9 using a private host configuration.")
    parser.add_argument("--studio-root", type=Path, help="Enable Studio with an explicitly selected data root.")
    parser.add_argument(
        "--quota-runtime-dir",
        type=Path,
        default=None,
        help="Runtime directory for quota_state.json (defaults to ${RUNTIME_ROOT}).",
    )
    parser.add_argument("--exec", nargs=argparse.REMAINDER, dest="exec_cmd", help="Run subprocess under D-drive containment.")
    parser.add_argument("--set-operator-passphrase", action="store_true",
                        help="Set the local operator passphrase without echoing it.")
    args = parser.parse_args(argv)
    if args.serve and args.port == 18765:
        parser.error("18765 is retired. Use the 18767 mainline.")
    if args.aesthetic_audit and (not args.serve or args.seed_demo):
        parser.error("--aesthetic-audit requires --serve without demo data")
    if args.fleet_config is not None and (not args.serve or args.seed_demo or args.exec_cmd
                                          or args.set_operator_passphrase or args.check_paths):
        parser.error("--fleet-config requires --serve with a private operator passphrase")

    if args.vm_chrome_probe is not None and (not args.serve or args.vm_manager is None or args.seed_demo):
        parser.error("--vm-chrome-probe requires --serve and --vm-manager without demo data")

    if args.set_operator_passphrase:
        if args.serve or args.seed_demo or args.exec_cmd or args.check_paths:
            parser.error("--set-operator-passphrase must be run on its own")
        return cmd_set_operator_passphrase(args.runtime_root)

    if args.exec_cmd:
        return cmd_exec(args.runtime_root, args.exec_cmd)
    if args.serve:
        serve_kwargs = {}
        if args.aesthetic_audit:
            serve_kwargs["aesthetic_audit"] = True
        if args.vm_manager:
            serve_kwargs["vm_manager"] = args.vm_manager
        if args.vm_chrome_probe:
            serve_kwargs["vm_chrome_probe"] = args.vm_chrome_probe
        if args.fleet_config:
            serve_kwargs["fleet_config"] = args.fleet_config
        if args.quota_runtime_dir:
            serve_kwargs["quota_runtime_dir"] = args.quota_runtime_dir
        if args.studio_root:
            serve_kwargs["studio_root"] = args.studio_root
        if os.name == "nt" and args.port == 18767:
            from tools.start_console import startup_lock, probe
            with startup_lock(r"Local\ExamplePlatform-18767-service", timeout_ms=0):
                if probe(args.port) != "free":
                    print("18767 已被占用，请从桌面打开现有总控台。", file=sys.stderr)
                    return 2
                return cmd_serve(args.runtime_root, args.port, args.seed_demo, **serve_kwargs)
        return cmd_serve(args.runtime_root, args.port, args.seed_demo, **serve_kwargs)
    return cmd_check_paths(args.runtime_root)


if __name__ == "__main__":
    raise SystemExit(main())
