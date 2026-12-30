"""Page images: their URLs on an image server, and downloading them with server fallback.

The API lists several image servers (``ImageServer``) and doesn't say which one a page is
on — every server serves every page under the same path. They don't all let a script in,
though: when checked, the DDoS-Guard edge in front of ``main``/``secondary`` answered every
request with an HTML 403 whatever the headers, while ``compress``/``download`` served the
full-size image (see docs/api-notes.md, "MangaLib"). So downloads start from
``compress`` and fall back through the others.

Requests to each image host are paced by the process-wide ``libsocial.shared_pacer`` for
that host (not api.cdnlibs.org's), and a 429, a 5xx or a network error is retried with
backoff on the same server before moving on to the next one: the image host rate-limits
too (DDoS-Guard's HTML 429, without ``Retry-After``, see docs/api-notes.md).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping

import httpx

from libsocial.pacing import shared_pacer
from libsocial.proxy import Priority, ProxyPool
from mangalib._http import image_headers
from mangalib.exceptions import PageDownloadError
from mangalib.models import ImageServer, Page

__all__ = [
    "DEFAULT_IMAGE_CONCURRENCY",
    "DEFAULT_IMAGE_REQUEST_DELAY",
    "DEFAULT_MAX_BUFFERED_PAGES",
    "DEFAULT_PREFETCH_CHAPTERS",
    "DEFAULT_SERVER_ORDER",
    "MAX_POOLED_IMAGE_CONCURRENCY",
    "page_url",
]

DEFAULT_SERVER_ORDER = ("compress", "download", "main", "secondary")
"""Image servers tried, in this order, when no server is chosen. ``crop`` isn't one of
them: it serves 310×450 previews, not the page itself — choose it explicitly if that's what
you want."""

DEFAULT_IMAGE_CONCURRENCY = 5
"""Page requests in flight at once by default without a ``ProxyPool`` (``download_pages()``,
``export()``, size methods)."""

MAX_POOLED_IMAGE_CONCURRENCY = 100
"""Upper cap on auto-scaled image concurrency when a ``ProxyPool`` is configured
(``min(5 * len(pool), 100)``)."""

DEFAULT_PREFETCH_CHAPTERS = 3
"""Default number of chapters kept in flight during ``MangaLib.export()`` when a
``ProxyPool`` is configured."""

DEFAULT_MAX_BUFFERED_PAGES = 100
"""Default upper bound on prefetched pages held in memory during pipelined
``MangaLib.export()``."""

DEFAULT_IMAGE_REQUEST_DELAY = 0.2
"""Minimum time, in seconds, between the starts of two requests to the same image host,
across every client in the process. With five at once, 300 full-size pages went through
without a single 429 when checked; much denser request rates got DDoS-Guard's 429."""

_MAX_RETRIES = 3
"""Retries of one request on the same server (429, 5xx, network error) before falling back
to the next server."""

_RETRY_BASE_DELAY = 1.0
"""Backoff before the first retry, in seconds, doubled per retry. The 429 sends no
``Retry-After``; when checked, the host let requests through again a minute or two later."""


def page_url(page: Page, server: ImageServer) -> str:
    """The full URL of ``page``'s image on ``server``.

    ``Page.url`` starts with ``//``; the slashes are collapsed to one (both forms serve the
    same image, checked on every server).
    """
    return f"{server.url.rstrip('/')}/{page.url.lstrip('/')}"


def server_order(servers: list[ImageServer], server: str | None) -> list[ImageServer]:
    """The servers to try for a page, in order (not public API).

    ``server`` first, if given, then ``DEFAULT_SERVER_ORDER``, skipping any that has the
    same URL as one already in the list — retrying the same host under another name
    wouldn't help.

    Raises:
        ValueError: If ``server`` isn't one of ``servers``, or none of the servers is known.
    """
    by_id = {item.id: item for item in servers}
    if server is not None and server not in by_id:
        available = ", ".join(sorted(by_id)) or "(none)"
        raise ValueError(f"Unknown image server {server!r}. Available: {available}")

    ids = [server] if server is not None else []
    ids += [item for item in DEFAULT_SERVER_ORDER if item != server]
    order: list[ImageServer] = []
    for item in ids:
        candidate = by_id.get(item)
        if candidate is not None and all(other.url != candidate.url for other in order):
            order.append(candidate)
    if not order:
        raise ValueError(
            "None of the API's image servers is one the SDK knows how to use "
            f"({', '.join(sorted(by_id)) or 'none listed'}); pass server= explicitly."
        )
    return order


class ImageFetcher:
    """Paced, retried requests for page images, falling back across servers (not public API).

    When ``proxy_pool`` is given, requests are routed through the pool with per-``(proxy,
    host)`` pacing and QoS priority: on ``429``, WAF HTML ``403``, ``5xx``, or transport
    errors, the fetcher fails over across every healthy proxy on the same image server
    (e.g. ``compress``) before falling back to the next image server (``download``, ...).

    Args:
        client: The HTTP client to send requests with when not using ``proxy_pool`` (browser
            headers, ``Accept: image/*``).
        request_delay: Per-host pacing delay override; ``None`` uses
            ``DEFAULT_IMAGE_REQUEST_DELAY`` without a pool or ``proxy_pool.request_delay``
            with a pool.
        sleep: Sleep function for pacing and backoff (unpooled mode). Overridable for tests.
        proxy_pool: Optional ``ProxyPool`` for multi-IP image downloads.
        priority: QoS scheduling priority on ``proxy_pool``.
        headers: Extra HTTP headers merged over mangalib's image headers (used in pooled mode).
        timeout: Per-request timeout, in seconds (used in pooled mode).
    """

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        request_delay: float | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        proxy_pool: ProxyPool | None = None,
        priority: Priority = "interactive",
        headers: Mapping[str, str] | None = None,
        timeout: float = 30.0,
    ) -> None:
        if client is None and proxy_pool is None:
            raise ValueError("ImageFetcher requires either client or proxy_pool.")
        self._client = client
        self._request_delay_override = request_delay
        self._request_delay = (
            DEFAULT_IMAGE_REQUEST_DELAY if request_delay is None else request_delay
        )
        self._sleep = sleep
        self._proxy_pool = proxy_pool
        self._priority = priority
        self._headers = image_headers(headers)
        self._timeout = timeout

    async def download(self, page: Page, servers: list[ImageServer]) -> bytes:
        """Download ``page`` from the first of ``servers`` that serves it.

        A server is given up on after a non-retryable error (a 4xx other than 429, or a
        response that isn't an image — DDoS-Guard's refusal is an HTML page) or once its
        retries run out.

        Raises:
            PageDownloadError: If every server failed.
        """
        response = await self._first_image(page, servers, "GET")
        return response.content

    async def size(self, page: Page, servers: list[ImageServer]) -> int:
        """The size in bytes of ``page``'s image, from a ``HEAD`` request's ``Content-Length``.

        The image servers answer ``HEAD`` with the exact length of the file (checked against
        the downloaded body), so this costs no image traffic. A server that sends no
        ``Content-Length`` is treated like one that failed.

        Raises:
            PageDownloadError: If no server gave a size.
        """
        response = await self._first_image(page, servers, "HEAD", needs_length=True)
        return int(response.headers["Content-Length"])

    async def _first_image(
        self, page: Page, servers: list[ImageServer], method: str, *, needs_length: bool = False
    ) -> httpx.Response:
        failures: list[tuple[str, str]] = []
        for server in servers:
            url = page_url(page, server)
            outcome = await self._request(method, url)
            if isinstance(outcome, str):
                failures.append((url, outcome))
                continue
            length = outcome.headers.get("Content-Length", "")
            if needs_length and not length.isdigit():
                failures.append((url, "no Content-Length"))
                continue
            return outcome
        raise PageDownloadError(failures)

    async def _request(self, method: str, url: str) -> httpx.Response | str:
        """One server's answer: an image response, or why it failed (after any retries)."""
        if self._proxy_pool is not None:
            return await self._request_via_pool(self._proxy_pool, method, url)
        assert self._client is not None
        pacer = shared_pacer(httpx.URL(url).host)
        attempt = 0
        while True:
            await pacer.wait(self._request_delay, sleep=self._sleep)
            try:
                response = await self._client.request(method, url)
            except httpx.TransportError as exc:
                # Includes a connection DDoS-Guard broke by sending a body with its 429 to a
                # HEAD request: the next response on it can't be parsed (see api-notes).
                reason = f"{type(exc).__name__}: {exc}"
                retryable = True
            else:
                content_type = response.headers.get("Content-Type", "")
                if response.is_success:
                    if content_type.lower().startswith("image/"):
                        return response
                    return f"not an image ({content_type or 'no type'})"
                reason = f"HTTP {response.status_code} ({content_type or 'no type'})"
                retryable = response.status_code == 429 or response.status_code >= 500
            if not retryable or attempt >= _MAX_RETRIES:
                return reason
            await self._sleep(_RETRY_BASE_DELAY * (2**attempt))
            attempt += 1

    async def _request_via_pool(
        self, pool: ProxyPool, method: str, url: str
    ) -> httpx.Response | str:
        """Fail over across healthy proxies on the same image host before giving up."""
        host = httpx.URL(url).host
        tried: set[int] = set()
        last_reason: str | None = None

        while True:
            lease = await pool.acquire(
                host,
                priority=self._priority,
                exclude=tried,
                request_delay=self._request_delay_override,
            )
            if lease is None:
                return last_reason or f"all proxies unavailable for {host}"

            tried.add(lease.slot_index)
            async with lease:
                try:
                    response = await lease.client.request(
                        method, url, headers=self._headers, timeout=self._timeout
                    )
                except httpx.TransportError as exc:
                    lease.record_error()
                    last_reason = f"{type(exc).__name__}: {lease.sanitize(str(exc))}"
                    continue

                content_type = response.headers.get("Content-Type", "")
                if response.is_success:
                    if content_type.lower().startswith("image/"):
                        lease.record_ok()
                        return response
                    return f"not an image ({content_type or 'no type'})"

                reason = f"HTTP {response.status_code} ({content_type or 'no type'})"
                if response.status_code == 429:
                    lease.record_rate_limited(retry_after=_parse_retry_after(response))
                    last_reason = reason
                    continue
                if response.status_code == 403:
                    media_type = content_type.split(";")[0].strip().lower()
                    if media_type != "application/json":
                        lease.record_blocked()
                        last_reason = reason
                        continue
                    return reason
                if response.status_code >= 500:
                    lease.record_error()
                    last_reason = reason
                    continue
                return reason


def _parse_retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None
