"""Low-level HTTP client for the api.cdnlibs.org JSON API, scoped to one site."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from types import TracebackType
from typing import Any, ClassVar, Self

import httpx

from libsocial._http import browser_headers_for
from libsocial.exceptions import (
    DEFAULT_HEADERS_HINT,
    AccessBlockedError,
    AuthRequiredError,
    ChapterNotFoundError,
    LibSocialError,
    RateLimitError,
    TitleNotFoundError,
)
from libsocial.pacing import Pacer, shared_pacer
from libsocial.proxy import (
    Priority,
    ProxyLease,
    ProxyPool,
    resolve_proxy_pool,
    validate_priority,
)
from libsocial.site import Site

API_BASE_URL = "https://api.cdnlibs.org/api"
"""Base URL of the lib.social JSON API shared across the network's sites."""

_RETRYABLE_STATUSES = frozenset({429, *range(500, 600)})

DEFAULT_REQUEST_DELAY = 0.2
"""Default minimum time, in seconds, between the start of one request and the next."""


class ApiClient:
    """Thin async wrapper around the undocumented api.cdnlibs.org JSON API, for one site.

    The API is shared by the whole lib.social network; ``site`` scopes requests to one site
    (``Site-Id`` header, ``site_id[]`` on catalog listings — see docs/api-notes.md).

    Bounds concurrency with a semaphore, paces request starts with a small fixed delay, and
    retries 429/5xx responses with exponential backoff — see docs/api-notes.md for why a
    manual implementation was chosen over a dependency like ``tenacity`` for this. Pacing is
    shared, by default, with every other ``ApiClient`` in the process talking to the same
    host (see ``Pacer``), so clients for different sites don't add up their request rates.

    Every request carries browser-like ``Origin``/``Referer``/``User-Agent`` headers on top
    of the API-specific ``Site-Id``/``Accept``: without a non-empty ``Referer``, the
    DDoS-Guard edge in front of the API answers every request with an HTML 403 page (see
    docs/api-notes.md, section "WAF 403").

    Attributes:
        headers_hint: Where ``AccessBlockedError``'s message suggests passing different
            headers. A site package's subclass names its own entry points here.
    """

    headers_hint: ClassVar[str] = DEFAULT_HEADERS_HINT

    def __init__(
        self,
        site: Site,
        *,
        base_url: str = API_BASE_URL,
        timeout: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
        headers: Mapping[str, str] | None = None,
        max_concurrency: int = 5,
        request_delay: float | None = None,
        max_retries: int = 3,
        retry_base_delay: float = 1.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        pacer: Pacer | None = None,
        proxy_pool: ProxyPool | None = None,
        proxies: Sequence[str] | None = None,
        priority: Priority = "interactive",
    ) -> None:
        """Initialize the client.

        Args:
            site: Which site the requests are made for — its ``id`` scopes the API to it,
                its ``origin`` goes into the browser-like ``Origin``/``Referer`` headers.
            base_url: API base URL.
            timeout: Per-request timeout, in seconds.
            transport: Custom ``httpx`` transport, e.g. a mock transport for tests.
            headers: Extra headers merged over the defaults (browser-like ``Origin``/
                ``Referer``/``User-Agent`` plus the API's ``Site-Id``/``Accept``); a key
                given here replaces the default one, matched case-insensitively. Meant for
                swapping in a different ``User-Agent`` if the site's edge protection changes
                its rules, without waiting for an SDK release. Overriding ``Site-Id`` or
                ``Accept`` is possible but breaks the API's contract (see
                docs/api-notes.md) — only do it knowingly.
            max_concurrency: Maximum number of requests in flight at once.
            request_delay: Minimum time, in seconds, between the start of one request and
                the next, even under ``max_concurrency`` — counted across every client
                sharing ``pacer``. ``None`` (the default) uses ``DEFAULT_REQUEST_DELAY``.
            max_retries: How many times to retry a 429 or 5xx response before giving up and
                raising.
            retry_base_delay: Base delay, in seconds, for exponential backoff between
                retries (doubled per attempt) — used unless a 429 response's
                ``Retry-After`` header says otherwise.
            sleep: Sleep function used for pacing and backoff. Overridable for tests.
            pacer: Pacer to space request starts with. ``None`` (the default) uses the
                process-wide one for ``base_url``'s host (``shared_pacer()``); pass a
                separate ``Pacer`` to opt out of sharing, or one with a fake clock in tests.
            proxy_pool: Reusable ``ProxyPool`` to route requests through (borrowed — not
                closed by ``aclose()``). Mutually exclusive with ``proxies``.
            proxies: Proxy URLs to construct an owned temporary ``ProxyPool`` from (closed by
                ``aclose()``). Mutually exclusive with ``proxy_pool``.
            priority: QoS scheduling priority when using a ``ProxyPool`` — ``"interactive"``
                (default) or ``"bulk"``.
        """
        self._priority = validate_priority(priority)
        self._request_delay_override = request_delay
        self._proxy_pool, self._owns_proxy_pool = resolve_proxy_pool(
            proxy_pool=proxy_pool,
            proxies=proxies,
            request_delay=request_delay,
            timeout=timeout,
            sleep=sleep,
        )
        self.site = site
        self._timeout = timeout
        self._http = httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout,
            transport=transport,
            headers={
                **browser_headers_for(site.origin),
                "Site-Id": str(site.id),
                "Accept": "application/json",
            },
        )
        if headers is not None:
            self._http.headers.update(headers)
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._request_delay = DEFAULT_REQUEST_DELAY if request_delay is None else request_delay
        self._max_retries = max_retries
        self._retry_base_delay = retry_base_delay
        self._sleep = sleep
        self._pacer = pacer if pacer is not None else shared_pacer(self._http.base_url.host)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying HTTP connection pool (and an owned ``ProxyPool``, if any)."""
        await self._http.aclose()
        if self._owns_proxy_pool and self._proxy_pool is not None:
            await self._proxy_pool.aclose()

    async def get_title(self, slug_url: str, *, fields: list[str] | None = None) -> dict[str, Any]:
        """Fetch raw title metadata for ``slug_url``.

        Args:
            slug_url: The title's ``{id}--{slug}`` identifier.
            fields: Extra ``fields[]`` values to request from the API.

        Returns:
            The ``data`` object from the API response.
        """
        params = httpx.QueryParams([("fields[]", field) for field in fields or []])
        response = await self._get(f"/manga/{slug_url}", params=params)
        self._raise_for_status(response, not_found=TitleNotFoundError(slug_url))
        data: dict[str, Any] = response.json()["data"]
        return data

    async def get_chapters(self, slug_url: str) -> list[dict[str, Any]]:
        """Fetch the raw chapter list for ``slug_url`` (single request, no pagination).

        Args:
            slug_url: The title's ``{id}--{slug}`` identifier.

        Returns:
            The ``data`` array from the API response.
        """
        response = await self._get(f"/manga/{slug_url}/chapters")
        self._raise_for_status(response, not_found=TitleNotFoundError(slug_url))
        data: list[dict[str, Any]] = response.json()["data"]
        return data

    async def get_relations(self, slug_url: str) -> list[dict[str, Any]]:
        """Fetch the raw list of titles related to ``slug_url`` (single request, no pagination).

        Unlike the other title endpoints, this one doesn't depend on ``Site-Id`` (any value,
        or none, gives the same answer — see docs/api-notes.md); the header is sent anyway,
        like on every request.

        Args:
            slug_url: The title's ``{id}--{slug}`` identifier.

        Returns:
            The ``data`` array from the API response, in the site's display order.
        """
        response = await self._get(f"/manga/{slug_url}/relations")
        self._raise_for_status(response, not_found=TitleNotFoundError(slug_url))
        data: list[dict[str, Any]] = response.json()["data"]
        return data

    async def get_chapter(
        self,
        slug_url: str,
        *,
        number: str,
        volume: str,
        branch_id: int | None = None,
    ) -> dict[str, Any]:
        """Fetch a single chapter's metadata and content.

        Args:
            slug_url: The title's ``{id}--{slug}`` identifier.
            number: The chapter number, as returned by the API (may contain a decimal).
            volume: The volume number.
            branch_id: Which translation team's branch to fetch, for chapters with more
                than one. Defaults to whichever branch the API picks (see
                docs/api-notes.md — this is not simply the first branch listed).

        Returns:
            The ``data`` object from the API response.
        """
        params = {"number": number, "volume": volume}
        if branch_id is not None:
            params["branch_id"] = str(branch_id)
        response = await self._get(f"/manga/{slug_url}/chapter", params=params)
        self._raise_for_status(
            response, not_found=ChapterNotFoundError(slug_url, volume=volume, number=number)
        )
        data: dict[str, Any] = response.json()["data"]
        return data

    async def list_titles(
        self,
        *,
        page: int,
        per_page: int,
        query: str | None,
        genres: list[int] | None,
        tags: list[int] | None,
        statuses: list[int] | None,
        countries: list[int] | None,
        min_chapters: int | None,
        max_chapters: int | None,
        sort: str,
    ) -> dict[str, Any]:
        """Fetch one page of the catalog listing/search results.

        Unlike the other ``ApiClient`` methods, this returns the *whole* response body, not
        just ``data`` — callers need ``meta.has_next_page`` too, and there's no total count
        to derive it from otherwise (see docs/api-notes.md).

        Args:
            page: 1-based page number.
            per_page: Page size. The API only accepts ``10..60`` (validated by the caller,
                see ``Catalog.list_titles``); values outside that raise here via a 422.
            query: Free-text search term, matched against name/rus_name/eng_name. ``None``
                or empty omits the ``q`` parameter entirely.
            genres: Genre ids to filter by. A title must have *all* of them (AND, not OR —
                see docs/api-notes.md), not just any one.
            tags: Tag ids to filter by. Same AND semantics as ``genres`` — a title must have
                *all* of them, not just any one (see docs/api-notes.md).
            statuses: ``Title.status.id``s to filter by. A title matches if its own status
                is *any* of these (OR, like ``countries`` — a title only has one status, see
                docs/api-notes.md). Sent on the wire as repeated ``status[]`` parameters.
            countries: ``Country.id``s to filter by. A title matches if its own country is
                *any* of these (OR, not AND like ``genres``/``tags`` — a title only has one
                country, confirmed against the live API, see docs/api-notes.md). Sent on the
                wire as repeated ``types[]`` parameters — the API's own name for this concept
                is "type", not "country" (see docs/api-notes.md).
            min_chapters: Minimum chapter count, inclusive. Sent as ``chap_count_min``.
            max_chapters: Maximum chapter count, inclusive. Sent as ``chap_count_max``.
            sort: Forwarded as the API's ``sort_by`` parameter, not ``sort`` — the API
                silently ignores an actual ``sort`` parameter (see docs/api-notes.md); this
                mismatch between the SDK's public keyword and the wire parameter name is
                deliberate, not a typo.

        Returns:
            The full JSON response: ``{"data": [...], "meta": {...}, "links": {...}}``.
        """
        params: list[tuple[str, str | int | float | bool | None]] = [
            ("site_id[]", str(self.site.id)),
            ("page", str(page)),
            ("limit", str(per_page)),
            ("sort_by", sort),
        ]
        if query:
            params.append(("q", query))
        for genre_id in genres or []:
            params.append(("genres[]", str(genre_id)))
        for tag_id in tags or []:
            params.append(("tags[]", str(tag_id)))
        for status_id in statuses or []:
            params.append(("status[]", str(status_id)))
        for country_id in countries or []:
            params.append(("types[]", str(country_id)))
        if min_chapters is not None:
            params.append(("chap_count_min", str(min_chapters)))
        if max_chapters is not None:
            params.append(("chap_count_max", str(max_chapters)))

        response = await self._get("/manga", params=httpx.QueryParams(params))
        self._raise_for_status(
            response,
            not_found=LibSocialError(f"Unexpected 404 from catalog listing (page={page})"),
        )
        result: dict[str, Any] = response.json()
        return result

    async def list_genres(self) -> list[dict[str, Any]]:
        """Fetch the raw genre list shared across the whole lib.social network.

        Unlike ``list_titles``, this endpoint isn't site-scoped by any request parameter
        (confirmed: a ``Site-Id`` header changes nothing about the response) — it returns
        every genre known to the network at once, each tagged with the site ids it applies
        to via a ``site_ids`` field. Callers must filter to their site themselves (see
        ``Catalog.list_genres``, which drops e.g. site-5-only genres like "Детское" when
        listing for ranobelib.me).

        Returns:
            The raw ``data.genres`` array from the API response, unfiltered by site.
        """
        response = await self._get("/constants", params=httpx.QueryParams([("fields[]", "genres")]))
        self._raise_for_status(response, not_found=LibSocialError("Unexpected 404 from genre list"))
        data: list[dict[str, Any]] = response.json()["data"]["genres"]
        return data

    async def list_countries(self) -> list[dict[str, Any]]:
        """Fetch the raw country/type list shared across the whole lib.social network.

        Same shape and caveats as ``list_genres``: not site-scoped by any request parameter,
        returns every "type" known to the network at once, each tagged with the site ids it
        applies to via ``site_ids``. Named ``list_countries``/``fields[]=types`` mismatch is
        deliberate — see ``Catalog.list_countries`` and docs/api-notes.md for why this reuses
        the API's own "type" concept rather than the unrelated ``fields[]=countries`` field.

        Returns:
            The raw ``data.types`` array from the API response, unfiltered by site.
        """
        response = await self._get("/constants", params=httpx.QueryParams([("fields[]", "types")]))
        self._raise_for_status(response, not_found=LibSocialError("Unexpected 404 from type list"))
        data: list[dict[str, Any]] = response.json()["data"]["types"]
        return data

    async def list_statuses(self) -> list[dict[str, Any]]:
        """Fetch the raw title status list shared across the whole lib.social network.

        Same shape and caveats as ``list_genres``: not site-scoped by any request parameter,
        returns every status known to the network at once, each tagged with the site ids it
        applies to via ``site_ids``.

        Returns:
            The raw ``data.status`` array from the API response, unfiltered by site.
        """
        response = await self._get("/constants", params=httpx.QueryParams([("fields[]", "status")]))
        self._raise_for_status(
            response, not_found=LibSocialError("Unexpected 404 from status list")
        )
        data: list[dict[str, Any]] = response.json()["data"]["status"]
        return data

    async def list_relation_types(self) -> list[dict[str, Any]]:
        """Fetch the raw list of relation types (adaptation, source, sequel, ...).

        Unlike ``list_genres``/``list_statuses``, the entries carry no ``site_ids``: the
        vocabulary is the same on every site, as relations themselves cross sites.

        Returns:
            The raw ``data.relationTypes`` array from the API response.
        """
        response = await self._get(
            "/constants", params=httpx.QueryParams([("fields[]", "relationTypes")])
        )
        self._raise_for_status(
            response, not_found=LibSocialError("Unexpected 404 from relation type list")
        )
        data: list[dict[str, Any]] = response.json()["data"]["relationTypes"]
        return data

    async def _get(self, url: str, *, params: Any = None) -> httpx.Response:
        """Issue a GET request, bounded by concurrency/pacing and retried on 429/5xx."""
        if self._proxy_pool is not None:
            return await self._get_via_pool(self._proxy_pool, url, params=params)
        attempt = 0
        while True:
            async with self._semaphore:
                await self._pacer.wait(self._request_delay, sleep=self._sleep)
                response = await self._http.get(url, params=params)
            if response.status_code not in _RETRYABLE_STATUSES or attempt >= self._max_retries:
                return response
            await self._sleep(self._backoff_delay(attempt, response))
            attempt += 1

    async def _get_via_pool(
        self, pool: ProxyPool, url: str, *, params: Any = None
    ) -> httpx.Response:
        """Route a GET request through ``pool`` with instant failover across healthy slots."""
        request = self._http.build_request("GET", url, params=params)
        full_url = str(request.url)
        host = request.url.host
        headers = request.headers
        tried: set[int] = set()
        last_response: httpx.Response | None = None
        last_transport_error: httpx.TransportError | None = None

        while True:
            lease = await pool.acquire(
                host,
                priority=self._priority,
                exclude=tried,
                request_delay=self._request_delay_override,
            )
            if lease is None:
                if last_response is not None:
                    if (
                        last_response.status_code == 429
                        and "Retry-After" not in last_response.headers
                    ):
                        cooldown = pool.min_cooldown_remaining(host)
                        if cooldown is not None:
                            last_response.headers["Retry-After"] = f"{cooldown:.3f}"
                    return last_response
                if last_transport_error is not None:
                    raise last_transport_error
                reason = pool.dominant_cooldown_reason(host)
                if reason == "blocked":
                    raise AccessBlockedError(full_url, headers_hint=self.headers_hint)
                if reason == "rate_limited":
                    raise RateLimitError(pool.min_cooldown_remaining(host))
                raise LibSocialError(f"All proxies in pool are currently unavailable for {host}")

            tried.add(lease.slot_index)
            async with lease:
                try:
                    response = await lease.client.get(
                        full_url, headers=headers, timeout=self._timeout
                    )
                except httpx.TransportError as exc:
                    lease.record_error()
                    last_transport_error = _sanitize_transport_error(exc, lease)
                    continue

                if 200 <= response.status_code < 300:
                    lease.record_ok()
                    return response
                if response.status_code == 429:
                    lease.record_rate_limited(retry_after=_parse_retry_after(response))
                    last_response = response
                    continue
                if response.status_code == 403:
                    media_type = (
                        response.headers.get("Content-Type", "").split(";")[0].strip().lower()
                    )
                    if media_type == "application/json":
                        return response
                    lease.record_blocked()
                    last_response = response
                    continue
                if 500 <= response.status_code < 600:
                    lease.record_error()
                    last_response = response
                    continue
                return response

    def _backoff_delay(self, attempt: int, response: httpx.Response) -> float:
        if response.status_code == 429:
            retry_after = _parse_retry_after(response)
            if retry_after is not None:
                return retry_after
        delay: float = self._retry_base_delay * (2**attempt)
        return delay

    def _raise_for_status(self, response: httpx.Response, *, not_found: LibSocialError) -> None:
        if response.status_code == 404:
            raise not_found
        if response.status_code == 403:
            # The API's own 403 is JSON; the DDoS-Guard edge in front of it answers with an
            # HTML page instead. Told apart by Content-Type, not by the page's wording, which
            # can change (see docs/api-notes.md, section "WAF 403").
            media_type = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if media_type != "application/json":
                raise AccessBlockedError(str(response.request.url), headers_hint=self.headers_hint)
            raise AuthRequiredError(str(response.request.url))
        if response.status_code == 429:
            raise RateLimitError(_parse_retry_after(response))
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise LibSocialError(f"Unexpected API response: {exc}") from exc


def _parse_retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _sanitize_transport_error(exc: httpx.TransportError, lease: ProxyLease) -> httpx.TransportError:
    """Return an ``httpx.TransportError`` with any proxy credentials scrubbed from its message."""
    raw = str(exc)
    cleaned = lease.sanitize(raw)
    if cleaned == raw:
        return exc
    return type(exc)(cleaned)
