"""Local static previews and browser checks for a race."""

import shutil
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import unquote, urlsplit

from orchestrator.core.browser_pool import browser_pool


class StaticHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        return None

    def list_directory(self, path):
        self.send_error(404)

    def send_head(self):
        root = Path(self.directory)
        path = Path(self.translate_path(self.path))
        parts = unquote(urlsplit(self.path).path).split("/")
        if path.is_dir():
            index = next((path / name for name in ("index.html", "index.htm")
                          if (path / name).is_file()), path)
        else:
            index = path
        if any(part.startswith(".") for part in parts) or not index.resolve().is_relative_to(root):
            self.send_error(404)
            return None
        return super().send_head()


@contextmanager
def preview(directory):
    handler = partial(StaticHandler, directory=str(directory))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/"
        finally:
            server.shutdown()
            thread.join()


async def _browser_check(context, url, screenshots):
    details = {}
    for name, width, height in (("desktop", 1440, 900), ("mobile", 390, 844)):
        async with context(viewport={"width": width, "height": height}, is_mobile=name == "mobile",
                           has_touch=name == "mobile", service_workers="block") as instance:
            page = await instance.new_page()
            errors, responses = [], []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("console", lambda message: errors.append(message.text)
                    if message.type == "error" else None)
            page.on("response", lambda response: responses.append(
                {"url": response.url, "status": response.status}
            ) if 400 <= response.status < 600 else None)
            # Keep candidate pages from reaching other local services or external hosts.
            await page.route("**/*", lambda route: route.continue_()
                             if route.request.url.startswith(url) else route.abort())
            await page.goto(url, wait_until="networkidle", timeout=15000)
            overflow = await page.evaluate("""() => Math.max(0,
                document.documentElement.scrollWidth -
                Math.min(document.documentElement.clientWidth, screen.width))""")
            details[name] = {"js_errors": errors, "http_errors": responses, "overflow_px": overflow}
            if screenshots is not None:
                await page.screenshot(path=screenshots[name], timeout=15000, animations="disabled")
    return details


def browser_check(url, screenshots=None):
    return browser_pool().run(lambda context: _browser_check(context, url, screenshots))


def audit(url, *, root=None, use_shipgate=True, settings=None):
    if use_shipgate:
        from orchestrator.integrations.shipgate_bridge import ShipGateBridge

        bridge = ShipGateBridge(root or Path.cwd(), settings=settings)
        if not bridge.external or bridge.executable or bridge.settings.shipgate_executable or shutil.which("shipgate"):
            report = bridge._run("audit", "--", url)
            if report is not None:
                return {"passed": report["status"] != "FAIL", "engine": "shipgate", "details": report}
    details = browser_check(url)
    return {
        "passed": not any(value for viewport in details.values() for value in viewport.values()),
        "engine": "playwright",
        "details": details,
    }


def shipgate_cli_available():
    """Preserve the original library fallback when no standalone entry point is installed."""
    return shutil.which("shipgate") is not None
