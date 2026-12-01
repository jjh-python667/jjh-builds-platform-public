"""Connect the M6 task, audit, feedback and approval lifecycle."""

import json
import logging
import os
import sqlite3
import subprocess
from contextlib import closing
from importlib.resources import files
from pathlib import Path
from uuid import uuid4

from orchestrator.config import load_config
from orchestrator.core.event_bus import PlatformEvent, platform_bus

from .devpulse_client import atomic_write
from .mobile_fix_parser import FIELDS, append_handoff, apply_mobile_fix, visual_decision
from .shipgate_bridge import ShipGateBridge

logger = logging.getLogger(__name__)
PASSED = ("PASS", "PASS_WITH_MINORS")


def command_judge(task, screenshots, prompt):
    args = json.loads(os.environ.get("JJH_VISUAL_JUDGE_COMMAND", "null"))
    if not isinstance(args, list) or not args or any(not isinstance(arg, str) or not arg for arg in args):
        raise ValueError("JJH_VISUAL_JUDGE_COMMAND must be a JSON array of command arguments")
    if not all(Path(path).is_file() for path in screenshots.values()):
        raise ValueError("Desktop and mobile screenshot files are required")
    result = subprocess.run(
        args, input=json.dumps({"task": task, "screenshots": screenshots, "prompt": prompt}),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        encoding="utf-8", errors="replace", timeout=90,
    )
    if result.returncode:
        raise ValueError("Visual judge command failed")
    return result.stdout


class Delivery:
    def __init__(self, root, bridge, pulse, judge=command_judge, webhook_url="", governance=None):
        self.root = Path(root).resolve()
        self.bridge = bridge
        self.pulse = pulse
        self.judge = judge
        self.webhook_url = webhook_url
        self.governance = governance
        if governance is None and isinstance(bridge, ShipGateBridge):
            bridge.preserve_m6_transport()
        self.bus = platform_bus(self.root, pulse, repair=(governance or bridge).on_fix_resolved)
        self.handoff = self.root / "HANDOFF.md"
        self.state_path = self.root / "state" / "delivery.json"

    def _save(self, state, *, prior=None, lesson=None):
        atomic_write(self.state_path, json.dumps(state, ensure_ascii=False).encode("utf-8"))
        self.bus.emit(PlatformEvent(
            "delivery", state["id"], worker="delivery", action=state["verdict"].lower(),
            status=state["verdict"], payload={"task": state["task"],
                                             "previous_status": prior, "repair": lesson},
        ))
        if self.governance is not None:
            from orchestrator.swarm.topology import Run

            verdict = state["verdict"]
            run = Run(self.pulse, "页面交付", {"audit": "视觉验收"}, run_id=state["id"],
                      leaf_type="tool", retryable=False, bus=self.bus)
            status = {"RUNNING": "running", "AUDITING": "running", "PASS": "waiting",
                      "PASS_WITH_MINORS": "waiting", "DEPLOYED": "done", "FAIL": "failed"}[verdict]
            if verdict == "RUNNING" or not self.pulse.read_topology(run.id)["roots"]:
                run.start()
            run.leaf("audit", status, message=verdict)
            run.progress(int(status in {"done", "failed", "waiting"}), status)

    def _load(self):
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise ValueError("Start a delivery task first") from None
        if not isinstance(state, dict) or not isinstance(state.get("task"), str):
            raise ValueError("Invalid delivery state")
        return state

    def start(self, task):
        if not task.strip():
            raise ValueError("Task text must not be empty")
        if self.governance is None:
            self.bridge.before_task(task, self.handoff)
        else:
            # Regenerate the previous M7 context so revoked/archived facts cannot linger.
            self.governance.before_task(task, self.handoff)
        atomic_write(self.pulse.regions_path, b"[]")
        state = {"id": uuid4().hex, "task": task, "verdict": "RUNNING", "minors": [], "round": 0}
        self._save(state)
        return state

    def audit(self, preview_url, desktop, mobile, before):
        state = self._load()
        if state["verdict"] == "DEPLOYED":
            raise ValueError("Start a new task before auditing a deployed delivery")
        prior = state.get("prior_verdict", state["verdict"])
        state["round"] += 1
        state.update(verdict="AUDITING", prior_verdict=prior)
        self._save(state)
        gate = self.bridge.pre_audit(self.root, preview_url)
        report = self.pulse.visual_diff(before, desktop)
        blockers = []
        fingerprints = []
        if gate is not None:
            verdict = "FAIL"
            append_handoff(self.handoff, "ShipGate 返工", [gate.get("summary") or "ShipGate FAIL"])
        else:
            try:
                screenshots = {key: str(Path(path).resolve()) for key, path in (
                    ("desktop", desktop), ("mobile", mobile),
                )}
                prompt = files("orchestrator").joinpath("prompts", "visual_auditor.txt").read_text(
                    encoding="utf-8",
                )
                verdict, blockers, fingerprints = visual_decision(
                    self.judge(state["task"], screenshots, prompt), state["minors"],
                )
            except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
                logger.warning("Visual audit failed (%s)", type(exc).__name__)
                verdict = "FAIL"
                append_handoff(self.handoff, "视觉验收返工", ["视觉验收响应无效或不可用，请重试。"])
            if blockers:
                append_handoff(self.handoff, "视觉验收返工", [
                    "- " + " | ".join(issue[key] for key in FIELDS) for issue in blockers
                ])

        lesson = None
        if prior == "FAIL" and verdict in PASSED:
            lesson = {
                "task_id": state["id"], "task": state["task"], "round": state["round"],
                "problem": state.get("failure", "Visual acceptance failed"),
                "resolution": "Updated delivery passed verification",
                "verdict": verdict,
            }
        if verdict == "FAIL":
            state["failure"] = (gate.get("command", "ShipGate") if gate else
                                " | ".join(issue["problem"] for issue in blockers) or "Visual audit failed")
        state.pop("prior_verdict", None)
        state.update(verdict=verdict, minors=fingerprints)
        self._save(state, prior=prior, lesson=lesson)
        if verdict == "PASS_WITH_MINORS":
            self.pulse.notify_review(self.webhook_url, report)
        return state

    def mobile(self, command, dist=None):
        if self.governance is not None and command.strip().startswith("/mem-"):
            return self.governance.mobile(command.strip())
        state = self._load()
        if state["verdict"] == "DEPLOYED":
            raise ValueError("Delivery already deployed")
        command = command.strip()
        if command == "/ok":
            if state["verdict"] not in PASSED or dist is None:
                raise ValueError("Approval requires a passing audit and a dist directory")
            dist = self.root / dist
            if not dist.is_dir():
                raise ValueError("Distribution directory does not exist")
            result = self.bridge.on_approve(dist)
            if result and result["status"] == "PASS":
                state["verdict"] = "DEPLOYED"
                self._save(state)
            return result
        anchors = apply_mobile_fix(command, self.pulse.regions_path, self.handoff)
        state.update(verdict="FAIL", minors=[], failure=command)
        self._save(state)
        return {"anchors": anchors}


def execute(args):
    from orchestrator.memory.lifecycle import MemoryGateway

    root = args.repo.resolve()
    if not root.is_dir():
        raise ValueError("Delivery repository directory does not exist")
    settings = load_config(root)
    pulse = settings.pulse()
    delivery = Delivery(root, ShipGateBridge(root, settings=settings), pulse,
                        webhook_url=str(settings.visual_review_webhook or ""),
                        governance=MemoryGateway(root, pulse, settings=settings))
    delivery.state_path.parent.mkdir(exist_ok=True)
    lock_path = delivery.state_path.with_name("delivery-lock.db")
    try:
        # Serialize commands for one repo so concurrent approvals cannot deploy twice.
        with closing(sqlite3.connect(lock_path, timeout=0)) as lock:
            try:
                lock.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                    raise ValueError("Another delivery command is active for this repository") from None
                raise
            result = _dispatch(delivery, args, root)
        print(json.dumps(result, ensure_ascii=True))
        return int(result is None or result.get("verdict", result.get("status")) == "FAIL")
    finally:
        pulse.close(timeout=2)


def _dispatch(delivery, args, root):
    if args.delivery_action == "start":
        return delivery.start(args.task)
    if args.delivery_action == "audit":
        return delivery.audit(args.preview_url, root / args.desktop, root / args.mobile, root / args.before)
    return delivery.mobile(args.message, args.dist)
