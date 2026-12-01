"""Readiness-gated acceptance and workspace input controls."""


class VerifyFailed(ValueError):
    """A check failed before account acceptance."""


def focus(adapter):
    handle = adapter.target_window()
    if not handle or not adapter.focus_english(handle) or not adapter.focused_english(handle):
        raise VerifyFailed("Client input and focus could not be confirmed")
    return handle


class Verifier:
    def __init__(self, adapter, backup, watchdog):
        self.adapter, self.backup, self.watchdog = adapter, backup, watchdog

    def verify(self, config, *, ready):
        if not ready:
            raise VerifyFailed("Guest is fenced")
        probe = self.adapter.probe(config)
        if not probe or not probe["node_matches"] or not probe["timezone_matches"]:
            raise VerifyFailed("Node or timezone verification failed")
        self.adapter.launch_client()
        if not self.watchdog.allow():
            raise VerifyFailed("Client is suspended")
        handle = focus(self.adapter)
        if not self.adapter.logged_in(handle):
            raise VerifyFailed("Login verification failed")
        if not self.adapter.acceptance_ping(handle) or not self.watchdog.allow():
            raise VerifyFailed("Acceptance ping failed")
        self.adapter.close_clients()
        return self.backup.save()

    def restore(self, archive, config, *, ready):
        self.adapter.close_clients()
        self.backup.restore(archive)
        return self.verify(config, ready=ready)
