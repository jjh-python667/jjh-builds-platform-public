"""Manage the local DevPulse service and orchestrator lifecycle."""

import asyncio
import logging
import signal
import socket
import sqlite3
from contextlib import closing, contextmanager
from time import monotonic
from uuid import uuid4

from orchestrator.core.browser_pool import browser_pool, close_browser_pool
from orchestrator.core.event_bus import PlatformEvent, platform_bus
from orchestrator.memory.lifecycle import MemoryGateway
from orchestrator.state.event_store import _retry_locked

logger = logging.getLogger(__name__)


def _pending(path):
    if not path.is_file():
        return 0
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.3)) as connection:
            return connection.execute("SELECT count(*) FROM memory_proposals WHERE status='pending'").fetchone()[0]
    except sqlite3.Error as exc:
        logger.warning("Could not count memory proposals (%s)", type(exc).__name__)
        return None


def checkpoint(path):
    if not path.is_file():
        return
    connection = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0.5)
    try:
        busy, _, _ = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy:
            logger.warning("SQLite checkpoint waiting on another connection (%s)", path.name)
    finally:
        _retry_locked(connection.close)


@contextmanager
def shutdown_signals(stop):
    loop = asyncio.get_running_loop()
    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGBREAK"):
        signals.append(signal.SIGBREAK)

    def request_shutdown(signum, frame):
        loop.call_soon_threadsafe(stop.set)

    handlers = {}
    try:
        for signum in signals:
            handlers[signum] = signal.signal(signum, request_shutdown)
        yield
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)


class PlatformRuntime:
    def __init__(self, settings):
        self.settings = settings
        self.server = None
        self.server_task = None
        self.listener = None
        self.pulse = None
        self.bus = None
        self.owns_devpulse = False
        self.run_id = uuid4().hex

    async def _start_devpulse(self, stop):
        config = self.settings
        try:
            from uvicorn import Config, Server
            from services.devpulse.app.main import create_app

            class ManagedServer(Server):
                @contextmanager
                def capture_signals(self):
                    yield

                def install_signal_handlers(self):
                    return None

            family = socket.AF_INET6 if ":" in config.devpulse_host else socket.AF_INET
            self.listener = socket.create_server((config.devpulse_host, config.devpulse_port), family=family)
            self.server = ManagedServer(Config(
                create_app(config.service_settings()), host=config.devpulse_host, port=config.devpulse_port,
                log_level="warning", access_log=False, proxy_headers=False, lifespan="on",
                timeout_graceful_shutdown=config.shutdown_timeout_sec,
            ))
            self.server_task = asyncio.create_task(self.server.serve(sockets=[self.listener]))
            deadline = monotonic() + config.startup_timeout_sec
            while not self.server.started and not self.server_task.done() and not stop.is_set():
                if monotonic() >= deadline:
                    raise TimeoutError("DevPulse startup")
                await asyncio.sleep(0.03)
            self.owns_devpulse = self.server.started
            if not self.owns_devpulse and not stop.is_set():
                raise RuntimeError("DevPulse did not become ready")
        except (ImportError, OSError, RuntimeError, ValueError) as exc:
            logger.warning("Local DevPulse unavailable (%s)", type(exc).__name__)
            await self._stop_devpulse()

    async def _stop_devpulse(self):
        try:
            if self.server_task is not None:
                self.server.should_exit = True
                try:
                    await asyncio.wait_for(self.server_task, self.settings.shutdown_timeout_sec + 1)
                except (TimeoutError, OSError, RuntimeError, ValueError) as exc:
                    logger.warning("Local DevPulse shutdown failed (%s)", type(exc).__name__)
        finally:
            if self.listener is not None:
                self.listener.close()
            self.server_task = self.listener = None

    def _runtime_event(self, status, action):
        self.bus.emit(PlatformEvent("runtime", self.run_id, action=action, status=status))

    async def run(self, stop):
        config = self.settings
        if config.devpulse_enabled:
            config.require_devpulse()
        browser_pool(config)
        try:
            if config.devpulse_enabled:
                await self._start_devpulse(stop)
            if stop.is_set():
                return 0
            self.pulse = config.pulse(local=self.owns_devpulse,
                                      offline=not self.owns_devpulse and not config.devpulse_url)
            self.pulse.start(local_heartbeat=True)
            gateway = MemoryGateway(config.root, self.pulse, settings=config)
            self.bus = platform_bus(config.root, self.pulse, repair=gateway.on_fix_resolved)
            self._runtime_event("RUNNING", "up")
            enabled = ["orchestrator", "event-bus", "heartbeat"]
            if self.pulse.base_url:
                enabled.append("devpulse")
            if config.shipgate_enabled:
                enabled.append("shipgate")
            memory = (config.path("devpulse_data") / "devpulse.db" if self.owns_devpulse
                      else config.path("memory_db"))
            pending = _pending(memory)
            hud = self.pulse.base_url + "/dashboard" if self.pulse.base_url else "disabled"
            print(f"HUD {hud} | Modules {', '.join(enabled)} | Pending memory {pending if pending is not None else '?'}",
                  flush=True)
            await stop.wait()
            return 0
        finally:
            await self._shutdown()

    async def _shutdown(self):
        config = self.settings
        if self.bus is not None:
            self._runtime_event("STOPPED", "down")
        if self.pulse is not None and not await asyncio.to_thread(self.pulse.close, config.shutdown_timeout_sec):
            logger.warning("DevPulse telemetry drain reached its shutdown deadline")
        try:
            await asyncio.to_thread(close_browser_pool, config.shutdown_timeout_sec)
        except Exception as exc:
            logger.warning("Browser shutdown failed (%s)", type(exc).__name__)
        await self._stop_devpulse()
        paths = [config.root / "state/events.db", config.root / "state/topology.db", config.path("memory_db")]
        if self.owns_devpulse:
            paths.append(config.path("devpulse_data") / "devpulse.db")
        for path in dict.fromkeys(paths):
            try:
                if path.resolve() == path:
                    checkpoint(path)
            except (OSError, sqlite3.Error) as exc:
                logger.warning("SQLite checkpoint failed (%s, %s)", path.name, type(exc).__name__)


def run_platform(settings):
    async def run():
        stop = asyncio.Event()
        with shutdown_signals(stop):
            return await PlatformRuntime(settings).run(stop)

    return asyncio.run(run())
