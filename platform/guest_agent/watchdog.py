"""Account challenges, client maintenance, and bounded disk cleanup."""

from time import monotonic

from orchestrator.fleet.files import checked

CHALLENGES = {"2FA", "CAPTCHA", "VERIFY_ITS_YOU", "LOGIN", "BANNED", "403", "429"}


class Watchdog:
    def __init__(self, adapter, report, quarantine, *, timer=monotonic):
        self.adapter, self.report, self.quarantine, self.timer = adapter, report, quarantine, timer
        self.updating_since = None
        self.manual = False
        self.alarmed = False

    def allow(self):
        if self.alarmed or self.manual:
            return False
        state = self.adapter.client_state()
        if state in CHALLENGES:
            self.alarmed = True
            self.quarantine("AUTH_CHALLENGE")
            return False
        if self.updating_since is not None and self.timer() - self.updating_since >= 180:
            self.manual = True
            self.report("MANUAL_MODE")
            return False
        if state in {"UPDATING", "RESTARTING"}:
            if self.updating_since is None:
                self.updating_since = self.timer()
                self.report("CLIENT_UPDATE")
            return False
        if self.updating_since is not None:
            handle = self.adapter.target_window()
            if state != "READY" or not handle or not self.adapter.focus_english(handle) or not self.adapter.focused_english(handle):
                self.manual = True
                self.report("MANUAL_MODE")
                return False
            self.updating_since = None
        return state in {"READY", "CLOSED"}

    def reset(self):
        self.updating_since, self.manual, self.alarmed = None, False, False

    def disk(self, local, out, backup):
        if self.adapter.free_space(local) >= 5 * 2**30:
            return
        for directory, pattern, count in ((local / "logs", "*.log", 3),
                                          (out / "screenshots", "*.png", 5)):
            paths = []
            for path in checked(directory).glob(pattern):
                try:
                    paths.append(checked(path))
                except ValueError:
                    continue
            for path in sorted(paths, key=lambda p: p.stat().st_mtime_ns, reverse=True)[count:]:
                path.unlink()
        backup.prune()
        self.report("DISK_CLEANUP")
