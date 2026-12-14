"""Bounded streaming downloads with atomic writes and explicit redirect handling."""

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .paths import normalize_url, resource_path
from .media import GENERIC_TYPES, is_media_candidate, media_content_type, sniff_media_type
from .store import Store

log = logging.getLogger("calier")


class DownloadError(Exception):
    pass


class Downloader:
    def __init__(self, store: Store, max_bytes: int, concurrency: int = 4,
                 transport: httpx.AsyncBaseTransport | None = None, blocked_origin: str = ""):
        self.store = store
        self.max_bytes = max_bytes
        self.concurrency = concurrency
        self.transport = transport
        self.blocked_origin = blocked_origin
        self.tasks: list[asyncio.Task] = []
        self.wakeup = asyncio.Event()

    async def start(self):
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(30, connect=10), follow_redirects=False,
            transport=self.transport, trust_env=False,
            limits=httpx.Limits(max_connections=self.concurrency, max_keepalive_connections=self.concurrency),
            headers={"User-Agent": "Calier/1.3 (local media collector)", "Accept": "image/*, video/*, */*;q=0.1"},
        )
        self.tasks = [asyncio.create_task(self.worker()) for _ in range(self.concurrency)]

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.client.aclose()

    def notify(self):
        self.wakeup.set()

    def check_target(self, url: str):
        parsed = urlsplit(url)
        # Never send a download request to the Calier API itself.
        if self.blocked_origin:
            own = urlsplit(self.blocked_origin)
            if parsed.hostname in {"localhost", "127.0.0.1", "::1"} and parsed.port == own.port:
                raise DownloadError("The Calier API cannot be archived as a resource.")

    @asynccontextmanager
    async def response(self, url: str, referer: str):
        for _ in range(11):
            self.check_target(url)
            headers = {}
            if referer:
                page, target = httpx.URL(referer), httpx.URL(url)
                # Follow the browser's usual strict-origin-when-cross-origin policy.
                if not (page.scheme == "https" and target.scheme == "http"):
                    same_origin = (page.scheme, page.host, page.port) == (target.scheme, target.host, target.port)
                    headers["Referer"] = str(page) if same_origin else f"{page.scheme}://{page.netloc.decode('ascii')}/"
            # Cookies set by one download must never leak into unrelated jobs.
            request = self.client.build_request("GET", url, headers=headers)
            request.headers.pop("cookie", None)
            response = await self.client.send(request, stream=True)
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                await response.aclose()
                if not location:
                    raise DownloadError("Redirect did not include a Location header.")
                url = normalize_url(location, url)
                continue
            try:
                response.raise_for_status()
                if response.status_code == 206:
                    raise DownloadError("Server returned a partial file (HTTP 206).")
                yield response
            finally:
                await response.aclose()
            return
        raise DownloadError("Too many redirects.")

    async def download(self, job: dict):
        temporary = None
        try:
            if not is_media_candidate(job["url"], job["kind"]):
                self.store.update(job["id"], status="skipped", error=None)
                return
            async with self.response(job["url"], job["page_url"]) as response:
                content_type = media_content_type(response.headers.get("content-type", ""),
                                                  str(response.url), job["url"])
                chunks = response.aiter_bytes(64 * 1024)
                prefix = b""
                if content_type is None and response.headers.get("content-type", "").split(";", 1)[0].strip().lower() in GENERIC_TYPES:
                    prefix = await anext(chunks, b"")
                    content_type = sniff_media_type(prefix)
                if content_type is None:
                    self.store.update(job["id"], status="skipped", content_type=response.headers.get("content-type"), error=None)
                    return
                length = response.headers.get("content-length", "")
                if length.isdigit() and int(length) > self.max_bytes:
                    raise DownloadError(f"File exceeds the {self.max_bytes // (1024 * 1024)} MB size limit.")
                destination = resource_path(Path(job["folder"]), job["url"], content_type)
                destination.parent.mkdir(parents=True, exist_ok=True)
                # Multiple tabs can download the same URL into the same site folder.
                temporary = destination.with_name(destination.name + "." + job["id"] + ".part")
                size = len(prefix)
                with temporary.open("wb") as output:
                    if size > self.max_bytes:
                        raise DownloadError("Download exceeded the configured size limit.")
                    output.write(prefix)
                    async for chunk in chunks:
                        size += len(chunk)
                        if size > self.max_bytes:
                            raise DownloadError("Download exceeded the configured size limit.")
                        output.write(chunk)
                        # Give API requests and other workers time even for cached responses.
                        await asyncio.sleep(0)
                temporary.replace(destination)
                self.store.update(job["id"], status="completed", path=str(destination),
                                  bytes=size, content_type=content_type, error=None)
        finally:
            if temporary and temporary.exists():
                temporary.unlink(missing_ok=True)

    async def worker(self):
        while True:
            job = self.store.claim()
            if job is None:
                self.wakeup.clear()
                await self.wakeup.wait()
                continue
            for attempt in range(3):
                try:
                    await self.download(job)
                    break
                except asyncio.CancelledError:
                    self.store.update(job["id"], status="queued")
                    raise
                except Exception as exc:
                    retryable = isinstance(exc, (httpx.TransportError, httpx.HTTPStatusError))
                    if isinstance(exc, httpx.HTTPStatusError):
                        retryable = exc.response.status_code in {408, 425, 429, 500, 502, 503, 504}
                    if retryable and attempt < 2:
                        self.store.update(job["id"], attempts=job["attempts"] + attempt + 2)
                        try:
                            await asyncio.sleep(2 ** attempt)
                        except asyncio.CancelledError:
                            self.store.update(job["id"], status="queued")
                            raise
                        continue
                    # Avoid signed URLs and query tokens in error/log messages.
                    if isinstance(exc, httpx.HTTPStatusError):
                        error = f"HTTP {exc.response.status_code}: {exc.response.reason_phrase}"
                    elif isinstance(exc, httpx.TransportError):
                        error = f"Network error: {type(exc).__name__}"
                    else:
                        error = str(exc)[:400] or type(exc).__name__
                    self.store.update(job["id"], status="failed", error=error)
                    log.warning("Download %s failed: %s", job["id"], error)
                    break
