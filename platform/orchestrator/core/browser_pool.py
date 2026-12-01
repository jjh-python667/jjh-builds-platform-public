"""Own one headless Chromium per process and isolate each use in a context."""

import asyncio
import atexit
import logging
from contextlib import asynccontextmanager
from threading import Lock, Thread, current_thread

logger = logging.getLogger(__name__)


class BrowserPool:
    def __init__(self, *, idle_timeout=60, max_contexts=5):
        if idle_timeout <= 0 or max_contexts < 1:
            raise ValueError("Browser timeout and context limit must be positive")
        self.idle_timeout = idle_timeout
        self.max_contexts = max_contexts
        self._guard = Lock()
        self._thread = None
        self._loop = None
        self._driver = None
        self._browser = None
        self._idle = None
        self._active = 0
        self._operations = set()
        self._closed = False

    def _serve(self):
        asyncio.set_event_loop(self._loop)
        self._browser_lock = asyncio.Lock()
        self._slots = asyncio.Semaphore(self.max_contexts)
        try:
            self._loop.run_forever()
        finally:
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            if pending:
                self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self._loop.close()

    def run(self, operation):
        """Run an async browser operation from any thread using the pool's loop."""
        with self._guard:
            if self._closed:
                raise RuntimeError("Browser pool is closed")
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                self._thread = Thread(target=self._serve, name="18767-chromium", daemon=True)
                self._thread.start()
            if current_thread() is self._thread:
                raise RuntimeError("Browser operation must be submitted from outside the pool")
            result = asyncio.run_coroutine_threadsafe(self._run(operation), self._loop)
        try:
            return result.result()
        except BaseException:
            result.cancel()
            raise

    async def _run(self, operation):
        task = asyncio.current_task()
        self._operations.add(task)
        try:
            return await operation(self._context)
        finally:
            self._operations.remove(task)

    @asynccontextmanager
    async def _context(self, **options):
        async with self._slots:
            async with self._browser_lock:
                if self._idle is not None:
                    self._idle.cancel()
                    self._idle = None
                if self._browser is None or not self._browser.is_connected():
                    await self._dispose()
                    from playwright.async_api import async_playwright

                    self._driver = await async_playwright().start()
                    try:
                        self._browser = await self._driver.chromium.launch(headless=True)
                    except BaseException:
                        await self._dispose()
                        raise
                browser = self._browser
                self._active += 1
            try:
                context = await browser.new_context(**options)
                try:
                    yield context
                finally:
                    await context.close()
            finally:
                async with self._browser_lock:
                    self._active -= 1
                    if not self._active and not self._closed:
                        self._idle = self._loop.call_later(self.idle_timeout, self._start_expiry)

    def _start_expiry(self):
        asyncio.create_task(self._expire())

    async def _expire(self):
        async with self._browser_lock:
            if not self._active:
                try:
                    await self._dispose()
                except Exception as exc:
                    logger.warning("Idle browser cleanup failed (%s)", type(exc).__name__)

    async def _dispose(self):
        browser, driver = self._browser, self._driver
        self._browser = self._driver = None
        try:
            if browser is not None and browser.is_connected():
                await browser.close()
        finally:
            if driver is not None:
                await driver.stop()

    async def _shutdown(self):
        if self._idle is not None:
            self._idle.cancel()
        operations = tuple(self._operations)
        for task in operations:
            task.cancel()
        if operations:
            await asyncio.gather(*operations, return_exceptions=True)
        async with self._browser_lock:
            await self._dispose()

    def close(self, timeout=10):
        with self._guard:
            if self._closed:
                return
            self._closed = True
            if self._loop is None:
                return
            shutdown = asyncio.run_coroutine_threadsafe(self._shutdown(), self._loop)
        try:
            shutdown.result(timeout=timeout)
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout)


_pool_lock = Lock()
_pool = None


def browser_pool(settings=None):
    global _pool
    with _pool_lock:
        if _pool is None:
            options = ({"idle_timeout": settings.browser_idle_timeout_sec,
                        "max_contexts": settings.browser_max_contexts} if settings else {})
            _pool = BrowserPool(**options)
        return _pool


def close_browser_pool(timeout=10):
    global _pool
    with _pool_lock:
        if _pool is not None:
            try:
                _pool.close(timeout)
            finally:
                _pool = None


atexit.register(close_browser_pool)
