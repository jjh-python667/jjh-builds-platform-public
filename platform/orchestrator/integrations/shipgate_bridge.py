"""In-process ShipGate adapter with explicit external execution support."""

import json
import logging
import subprocess
from pathlib import Path

from orchestrator.config import load_config
from orchestrator.core.browser_pool import browser_pool

from .mobile_fix_parser import append_handoff

logger = logging.getLogger(__name__)


class ShipGateBridge:
    def __init__(self, root, executable=None, *, isolated=None, settings=None):
        self.root = Path(root).resolve()
        self.settings = settings or load_config(self.root)
        self.executable = executable
        self.isolated = isolated
        self._legacy = False

    @property
    def external(self):
        return bool(self.executable or self.settings.shipgate_executable or
                    (self.isolated if self.isolated is not None else
                     self._legacy or self.settings.shipgate_isolated))

    def preserve_m6_transport(self):
        self._legacy = True

    def _path(self, value):
        return self.root / Path(value)

    def invoke(self, *args):
        """Return the same structured result emitted by ShipGate --json."""
        if not self.settings.shipgate_enabled:
            return None
        if self.external:
            return self._subprocess(*args)

        from shipgate.core import operations
        from shipgate.utils.output import operation_result

        command, *options = args
        if "--" in options:
            options.remove("--")
        db = self.settings.path("memory_db")
        if command == "scan":
            operation = lambda: operations.scan(self._path(options[0]), "--staged" in options[1:])
        elif command == "audit":
            operation = lambda: operations.audit(options[0], pool=browser_pool(self.settings),
                                                 timeout=self.settings.shipgate_timeout_sec)
        elif command == "deploy":
            operation = lambda: operations.deploy(
                self._path(options[0]), self.settings.path("shipgate_config"),
                env_dir=self.root, defaults=self.settings.shipgate_deploy,
            )
        elif command == "recall":
            operation = lambda: operations.recall(options[-1], int(options[1]) if len(options) == 3 else 3, db)
        elif command == "memory" and options[0] == "add":
            command = "memory add"
            operation = lambda: operations.add_memory(self._path(options[1]), db)
        else:
            raise ValueError("Unsupported embedded ShipGate command")
        return operation_result(command, operation)

    def _run(self, *args):
        try:
            result = self.invoke(*args)
            if result is not None and result.get("status") != "ERROR":
                return result
            if result is not None:
                logger.warning("ShipGate %s returned a tool error", args[0])
        except (ImportError, OSError, ValueError, subprocess.SubprocessError) as exc:
            logger.warning("ShipGate %s unavailable (%s)", args[0], type(exc).__name__)
        return None

    def _subprocess(self, *args):
        separator = args.index("--") if "--" in args else len(args)
        executable = (self.executable or (self.settings.path("shipgate_executable")
                                          if self.settings.shipgate_executable else "shipgate"))
        flags = []
        if args[0] == "deploy" and self.settings.shipgate_config != Path("shipgate.yaml"):
            flags.extend(("--config", str(self.settings.path("shipgate_config"))))
        if args[0] in {"memory", "recall"} and self.settings.memory_db != Path("state/memory.db"):
            flags.extend(("--db", str(self.settings.path("memory_db"))))
        argv = [str(executable), *map(str, args[:separator]), *flags, "--json", *args[separator:]]
        result = subprocess.run(
            argv, cwd=self.root, capture_output=True, encoding="utf-8", errors="replace",
            timeout=self.settings.shipgate_timeout_sec,
        )
        data = json.loads(result.stdout)
        if not isinstance(data, dict) or (result.returncode, data.get("status")) not in {
            (0, "PASS"), (0, "WARN"), (1, "FAIL"), (2, "ERROR"),
        }:
            raise ValueError("invalid ShipGate result")
        return data

    def before_task(self, task_text, handoff_path):
        result = self._run("recall", "--top-k", 3, "--", task_text)
        if result is None:
            return None
        details = result.get("details")
        hits = details.get("results", []) if isinstance(details, dict) else []
        if isinstance(hits, list):
            lines = [item["content"] for item in hits[:3]
                     if isinstance(item, dict) and isinstance(item.get("content"), str)]
            if lines:
                append_handoff(handoff_path, "历史避坑提醒", lines)
        return result

    def pre_audit(self, repo_dir, preview_url):
        for args in (("scan", Path(repo_dir).resolve()), ("audit", "--", preview_url)):
            result = self._run(*args)
            if result is not None and result["status"] == "FAIL":
                return result
        return None

    def on_approve(self, dist_dir):
        return self._run("deploy", Path(dist_dir).resolve())

    def on_fix_resolved(self, lesson_dict):
        lessons = self.root / "history" / "lessons.jsonl"
        line = json.dumps(lesson_dict, ensure_ascii=False, sort_keys=True, allow_nan=False)
        lessons.parent.mkdir(parents=True, exist_ok=True)
        # Retry indexing without duplicating the source record.
        existing = lessons.read_text(encoding="utf-8") if lessons.exists() else ""
        if line not in existing.splitlines():
            with lessons.open("a", encoding="utf-8") as output:
                output.write(("\n" if existing and not existing.endswith("\n") else "") + line + "\n")
        return self._run("memory", "add", lessons)
