"""Run the historical browser checks with an isolated quota adapter."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import http_api
from core.quota_router import QuotaRouter


class LegacySmokeServer(http_api.LocalServer):
    def __init__(self, port, platform, *args, **kwargs):
        root = platform.engine.store.root
        router = QuotaRouter(runtime_dir=root / "quota_runtime", codex_session_dirs={},
                             antigravity_home=root / "antigravity-fixture")
        super().__init__(port, platform, *args, quota_router=router, **kwargs)


if __name__ == "__main__":
    http_api.LocalServer = LegacySmokeServer
    http_api.main()
