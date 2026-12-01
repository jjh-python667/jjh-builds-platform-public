import asyncio
from contextlib import asynccontextmanager
from urllib.parse import urldefrag, urljoin, urlsplit

import httpx
from playwright.async_api import async_playwright

VIEWPORTS = {"desktop": (1440, 900), "mobile": (390, 844)}
DOM_CHECK = """
() => {
    const root = document.documentElement;
    const width = root.clientWidth;
    const overflow = [];
    const selector = el => {
        if (el.id) return '#' + CSS.escape(el.id);
        const part = el.localName + [...el.classList].map(c => '.' + CSS.escape(c)).join('');
        if (!el.parentElement || document.querySelectorAll(part).length === 1) return part;
        const peers = [...el.parentElement.children].filter(child => child.localName === el.localName);
        return selector(el.parentElement) + ' > ' + part +
            (peers.length > 1 ? ':nth-of-type(' + (peers.indexOf(el) + 1) + ')' : '');
    };
    if (root.scrollWidth > width) {
        for (const el of document.querySelectorAll('body, body *')) {
            const box = el.getBoundingClientRect();
            const pixels = Math.ceil(box.right - width);
            if (box.width && pixels > 0) overflow.push({selector: selector(el), pixels});
        }
        if (!overflow.length) overflow.push({selector: 'html', pixels: root.scrollWidth - width});
    }
    return {
        overflow,
        images: [...document.images].filter(img => !img.complete || !img.naturalWidth)
            .map(img => ({selector: selector(img), url: img.currentSrc || img.src})),
        links: [...document.querySelectorAll('a[href]')].map(a => a.href),
        assets: performance.getEntriesByType('resource').map(entry => ({
            url: entry.name, bytes: entry.encodedBodySize || entry.transferSize
        }))
    };
}
"""


def origin(url):
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or {"http": 80, "https": 443}.get(parts.scheme)


async def dead_links(url, links):
    addresses = sorted({urldefrag(link)[0] for link in links if origin(link) == origin(url)})
    limit = asyncio.Semaphore(8)
    async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
        async def check(address):
            async with limit:
                target = address
                try:
                    for _ in range(10):
                        async with client.stream("GET", target) as response:
                            if response.status_code >= 400:
                                return {"url": address, "status": response.status_code}
                            if not response.is_redirect or "location" not in response.headers:
                                return None
                            target = urljoin(target, response.headers["location"])
                            if origin(target) != origin(url):
                                return None
                    return {"url": address, "error": "Too many redirects"}
                except httpx.RequestError as exc:
                    return {"url": address, "error": type(exc).__name__}

        return [item for item in await asyncio.gather(*(check(address) for address in addresses)) if item]


async def audit(url, viewports, max_asset_kb, *, context=None):
    if urlsplit(url).scheme not in {"http", "https"} or not urlsplit(url).hostname:
        raise ValueError("Audit requires an HTTP(S) URL")
    if not viewports or any(name not in VIEWPORTS for name in viewports):
        raise ValueError("Use desktop and/or mobile viewports")
    if context is None:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)

            @asynccontextmanager
            async def new_context(**options):
                instance = await browser.new_context(**options)
                try:
                    yield instance
                finally:
                    await instance.close()

            try:
                return await audit(url, viewports, max_asset_kb, context=new_context)
            finally:
                await browser.close()

    details = {"viewports": {}, "dead_links": []}
    targets = {}
    for name in viewports:
        width, height = VIEWPORTS[name]
        async with context(viewport={"width": width, "height": height}) as instance:
            page = await instance.new_page()
            errors, console, responses, requests = [], [], [], []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("console", lambda message: console.append(message.text) if message.type == "error" else None)
            page.on("response", lambda response: responses.append(response))
            page.on("requestfailed", lambda request: requests.append(
                {"url": request.url, "error": request.failure}))
            try:
                await page.goto(url, wait_until="networkidle", timeout=15000)
            except Exception:
                if not any(response.status >= 400 for response in responses):
                    raise
            dom = await page.evaluate(DOM_CHECK)
            targets.setdefault(page.url, set()).update(dom.pop("links"))
            sizes = {asset["url"]: asset["bytes"] for asset in dom.pop("assets")}
            for response in responses:
                if response.request.resource_type == "document":
                    continue
                length = (await response.header_value("content-length") or "").strip()
                if length.isdecimal():
                    sizes[response.url] = max(sizes.get(response.url, 0), int(length))
                elif not sizes.get(response.url) and 200 <= response.status < 300:
                    sizes[response.url] = (await response.request.sizes())["responseBodySize"]
            details["viewports"][name] = dict(
                **dom, page_errors=errors, console_errors=console, request_failures=requests,
                network_errors=[{"url": response.url, "status": response.status}
                                for response in responses if response.status >= 400],
                large_assets=[{"url": address, "bytes": size} for address, size in sizes.items()
                              if size > max_asset_kb * 1024],
            )
    by_origin = {}
    for address, links in targets.items():
        by_origin.setdefault(origin(address), (address, set()))[1].update(links)
    for address, links in by_origin.values():
        details["dead_links"].extend(await dead_links(address, links))
    failed = details["dead_links"] or any(
        values for viewport in details["viewports"].values()
        for category, values in viewport.items() if category != "large_assets"
    )
    warned = any(viewport["large_assets"] for viewport in details["viewports"].values())
    return ("FAIL" if failed else "WARN" if warned else "PASS"), details
