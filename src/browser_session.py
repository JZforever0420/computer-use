"""Per-MCP-session visible browser for public reference work on Windows.

Only rendered page content from a dedicated non-persistent context is exposed.
No attachment to existing profiles, arbitrary JavaScript, or form submission.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit


def public_url(url: str):
    p = urlsplit(url)
    if (
        p.scheme != "https"
        or not p.hostname
        or p.username
        or p.password
        or p.port not in (443, None)
        or "\\" in url
        or any(ord(c) < 32 for c in url)
    ):
        raise ValueError("Use a public HTTPS URL without credentials")
    if p.hostname.rstrip(".").lower() in {"localhost", "localhost.localdomain"}:
        raise ValueError("Local addresses are not web sources")
    return p.hostname


async def resolve_public(url: str) -> None:
    host = public_url(url)
    infos = await asyncio.to_thread(socket.getaddrinfo, host, 443, type=socket.SOCK_STREAM)
    if not infos or any(not ipaddress.ip_address(item[4][0]).is_global for item in infos):
        raise ValueError("The source must resolve to a public address")


def extract(lines: list[str], query: str, start: int, limit: int):
    """OR across exact fragments. Preserve page order, case, punctuation and row boundaries."""
    needles = [term.strip().casefold() for term in query.split("|") if term.strip()]
    if not (1 <= limit <= 60 and start >= 0):
        raise ValueError("start must be nonnegative and limit must be 1..60")
    hits = []
    for line in lines:
        line = " ".join(line.split())
        if line and (not needles or any(term in line.casefold() for term in needles)):
            hits.append(line)
    output = []
    chars = 0
    for line in hits[start : start + limit]:
        value = line[:420] + ("…" if len(line) > 420 else "")
        if chars + len(value) > 5400:
            break
        output.append(value)
        chars += len(value)
    return output, len(hits)


class BrowserSession:
    def __init__(self):
        self.engine = None
        self.browser = None
        self.page = None
        self.channel = ""
        self._hosts = set()
        self.visits = []
        self._offline = False
        self._local_page = None

    async def _route(self, route):
        request = route.request
        if request.resource_type in {"image", "media", "font"} or request.method not in {
            "GET",
            "HEAD",
        }:
            return await route.abort()
        try:
            host = public_url(request.url)
            if request.is_navigation_request() or host not in self._hosts:
                await resolve_public(request.url)
                self._hosts.add(host)
        except (ValueError, OSError):
            return await route.abort()
        return await route.continue_()

    async def _open(self, *, blank=False, responsive=False):
        from playwright.async_api import Error, async_playwright

        self._hosts.clear()
        self._offline = blank
        self.engine = await async_playwright().start()
        for channel in ["msedge", "chrome"]:
            try:
                self.browser = await self.engine.chromium.launch(
                    headless=False,
                    channel=channel,
                    args=["--no-first-run", "--no-default-browser-check"],
                    timeout=18000,
                )
                self.channel = channel
                break
            except Error:
                if channel == "chrome":
                    await self.close()
                    raise RuntimeError("Unable to start installed Edge or Chrome") from None
        context = await self.browser.new_context(
            accept_downloads=False,
            service_workers="block",
            viewport=None if responsive else {"width": 1280, "height": 850},
            no_viewport=responsive,
            offline=blank,
            java_script_enabled=not blank,
        )
        if not blank:
            await context.route("**/*", self._route)
        self.page = await context.new_page()
        self.page.set_default_timeout(6000)

    async def close(self):
        try:
            if self.browser and self.browser.is_connected():
                await self.browser.close()
        finally:
            if self.engine:
                await self.engine.stop()
            self.browser = self.page = self.engine = self._local_page = None
            self._offline = False

    async def local_document(self, path):
        """Open one static local HTML document in an isolated offline context."""
        from .file_window import _local_file

        file = _local_file(path)
        if file.suffix.casefold() not in {".htm", ".html"} or file.stat().st_size > 2_000_000:
            raise ValueError("Choose a local HTML file of at most 2 MB")
        html = file.read_text(encoding="utf-8-sig")
        if self.page is not None and not self.page.is_closed():
            raise ValueError("Close the dedicated browser before reopening")
        await self.close()
        await self._open(blank=True, responsive=True)
        try:
            # Isolated document, never give it a file: origin, network or script access.
            async def reject(route):
                await route.abort()

            await self.page.context.route("**/*", reject)
            policy = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; form-action 'none'; base-uri 'none'"
            await self.page.set_content(
                f'<meta http-equiv="Content-Security-Policy" content="{policy}">' + html,
                wait_until="domcontentloaded",
            )
            await self.page.bring_to_front()
            self._local_page = self.page
            return (
                f"Offline HTML opened: {await self.page.title() or file.name}. "
                "Network, form submission and scripts disabled. "
                "Omit path and URL to read rendered text or rows."
            )
        except Exception:
            await self.close()
            raise

    async def read(self, url, query, mode, start, limit):
        if mode == "blank":
            if url and url != "about:blank":
                raise ValueError("A blank offline window takes no URL")
            if self.page is not None and not self.page.is_closed():
                raise ValueError("Close the dedicated browser before opening an offline window")
            await self.close()
            await self._open(blank=True)
            await self.page.bring_to_front()
            return f"Offline {self.channel} about:blank window opened. Use windows to identify it. No web access."
        offline = self._offline and self.page is not None and not self.page.is_closed()
        if offline:
            if url:
                raise ValueError("Close the offline window before visiting a public URL.")
            if self.page is not self._local_page or self.page.url != "about:blank":
                raise ValueError("No local document to read. Inspect the visible window instead.")
        elif url:
            await resolve_public(url)
        if self.page is None or self.page.is_closed():
            if not url:
                raise ValueError("Supply the first page URL")
            await self.close()
            await self._open()
        page = self.page
        if url:
            response = await page.goto(url, wait_until="domcontentloaded", timeout=25000)
            if response and not response.ok:
                raise ValueError(f"Page responded HTTP {response.status}. Do not use as evidence.")
        if not offline:
            await page.bring_to_front()
            await resolve_public(page.url)
        source = "Offline HTML" if offline else page.url
        await page.locator("body").wait_for(state="visible")
        if mode == "view":
            if offline:
                await page.bring_to_front()
            else:
                self.visits.append(page.url)
            return f"Visible {self.channel} window | {await page.title()} | {source}. Use vision for image inspection."
        root = page.locator("main:visible, [role=main]:visible, article:visible").first
        root = root if await root.count() else page.locator("body")
        # Keep related cells on one line, including in text mode. Exclude
        # navigation links from table output when real rows are available.
        rows = root.locator("tr:visible, [role=row]:visible")
        if mode == "auto":
            mode = "table" if await rows.count() else "text"
        if mode == "links":
            lines = await page.locator("a[href]:visible").evaluate_all(
                "nodes=>nodes.filter(n=>n.innerText.trim() && n.protocol==='https:').map(n=>n.innerText+' | '+n.href)"
            )
        elif mode == "table":
            if not await rows.count():
                rows = root.locator("li:visible")
            lines = await rows.evaluate_all(
                r"""nodes=>nodes.filter(n=>!n.querySelector('li,tr,[role=row]')).map(n=>
                    n.innerText.replaceAll(/\s*\n\s*|\t+/g,' | '))"""
            )
        elif offline:
            # innerText follows rendered disclosure, tab and validation state.
            # Never return source HTML, field values, hidden controls or scripts.
            lines = (await root.inner_text()).splitlines()
        else:
            lines = await root.evaluate(r"""root=>{
                const parts=[...root.querySelectorAll("h1,h2,h3,h4,p,tr,li,pre,[role=row]")];
                const blocks=parts.filter(el=>el.getClientRects().length && !el.closest("nav,footer,aside")
                  && !el.parentElement.closest("tr,li,pre,[role=row]") && !el.querySelector("tr,li,[role=row]"));
                if(!blocks.length) return root.innerText.split("\n");
                return blocks.flatMap(el=>el.matches("tr,li,[role=row]") ?
                  [el.innerText.replaceAll(/\s*\n\s*|\t+/g," | ")] : el.innerText.split("\n"))
            }""")
        shown, total = extract(lines, query, start, limit)
        title = (await page.title())[:160]
        if not offline:
            self.visits.append(page.url)
        description = (
            f"{self.channel} | {title}\n{source}\n{mode} {len(shown)}/{total} start={start}"
        )
        if offline and not lines and mode == "table":
            return (
                description
                + "\nNo visible rows. Check the current view for collapsed sections or filters."
            )
        if not shown:
            return (
                description + "\nNo matches. Try text mode, another fragment or a different page."
            )
        return description + "\n" + "\n".join(shown)
