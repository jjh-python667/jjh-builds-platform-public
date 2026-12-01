from contextlib import asynccontextmanager

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from orchestrator.memory.approval_queue import MemoryStore
from orchestrator.swarm.topology import Topology

from .auth import client_hash
from .config import Settings
from .database import Database
from .routers import ledger, memory, site, status, topology, visual
from .services.monitor import Monitor


class ConfiguredCORS(CORSMiddleware):
    def __init__(self, app, state):
        super().__init__(app, allow_methods=["GET", "POST"], allow_headers=["Content-Type", "X-API-Key"])
        self.state = state

    def is_allowed_origin(self, origin: str) -> bool:
        return origin in self.state.settings.origins


def create_app(settings: Settings | None = None, *, schedule: bool = True):
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        config = settings if settings is not None else Settings()
        application.state.settings = config
        database = Database(config.data_dir / "devpulse.db")
        database.initialize()
        application.state.db = database
        application.state.memory = MemoryStore(config.memory_root or config.data_dir, database)
        application.state.topology = Topology(database)
        application.state.subscriptions = topology.Subscriptions()
        application.state.monitor = Monitor(database, config)
        (config.data_dir / "reports").mkdir(parents=True, exist_ok=True)

        scheduler = AsyncIOScheduler()
        if schedule:
            scheduler.add_job(
                application.state.monitor.check_once, "interval",
                seconds=config.monitor_interval_sec, max_instances=1, coalesce=True,
            )
            scheduler.start()
        try:
            yield
        finally:
            if scheduler.running:
                scheduler.shutdown()

    app = FastAPI(title="DevPulse", lifespan=lifespan)
    app.state.limiter = Limiter(key_func=client_hash)
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.add_middleware(
        ConfiguredCORS, state=app.state,
    )
    site.register_contact(app.router, app.state.limiter)
    for router in (site.router, status.router, ledger.router, visual.router, memory.router, topology.router):
        app.include_router(router)
    return app


app = create_app()
