"""Unit tests for libsocial.proxy.ProxyPool and pooled ApiClient/TitleClient/Catalog."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

from libsocial import (
    AccessBlockedError,
    ApiClient,
    AuthRequiredError,
    Catalog,
    CatalogPage,
    Chapter,
    DownloadTitleInterruptedError,
    LibSocialError,
    ProxyPool,
    ProxySlotSnapshot,
    RateLimitError,
    Site,
    Title,
    TitleClient,
    TitleNotFoundError,
    Volume,
)
from libsocial.proxy import (
    mask_proxy_url,
    sanitize_proxy_text,
    validate_priority,
)

SITE = Site(id=1, origin="https://mangalib.me")
SLUG = "7--example"


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def __call__(self) -> float:
        return self.now


async def _no_sleep(delay: float) -> None:
    await asyncio.sleep(0)


def _advancing_sleep(clock: _FakeClock, recorded: list[float] | None = None):
    async def sleep(delay: float) -> None:
        if recorded is not None:
            recorded.append(delay)
        clock.advance(delay)
        await asyncio.sleep(0)

    return sleep


# ---------------------------------------------------------------------------
# URL masking, validation, credential scrubbing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://user:secret@1.2.3.4:8080", "http://1.2.3.4:8080"),
        ("https://alice:p%40ss@proxy.example.com:8443", "https://proxy.example.com:8443"),
        ("socks5://bob:hunter2@5.6.7.8:1080", "socks5://5.6.7.8:1080"),
        ("socks5h://user:pw@[::1]:1080", "socks5h://[::1]:1080"),
        ("http://proxy.internal", "http://proxy.internal"),
    ],
)
def test_mask_proxy_url_strips_credentials(raw: str, expected: str) -> None:
    assert mask_proxy_url(raw) == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "ftp://alice:supersecret@1.2.3.4:21",
        "http://",
        "http://alice:supersecret@:badport",
        "not-a-url",
    ],
)
def test_mask_proxy_url_rejects_invalid_urls_without_leaking_credentials(bad_url: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        mask_proxy_url(bad_url)
    assert "supersecret" not in str(exc_info.value)
    assert "alice" not in str(exc_info.value)


def test_sanitize_proxy_text_scrubs_urls_and_explicit_secrets() -> None:
    text = (
        "ConnectError via socks5://alice:s3cr3t@5.6.7.8:1080 "
        "auth rejected for s3cr3t (alice:s3cr3t)"
    )
    cleaned = sanitize_proxy_text(text, ("alice:s3cr3t", "s3cr3t"))
    assert "alice" not in cleaned
    assert "s3cr3t" not in cleaned
    assert "socks5://5.6.7.8:1080" in cleaned


def test_validate_priority() -> None:
    assert validate_priority("interactive") == "interactive"
    assert validate_priority("bulk") == "bulk"
    with pytest.raises(ValueError, match="priority"):
        validate_priority("urgent")


# ---------------------------------------------------------------------------
# ProxyPool construction, lifecycle, repr, snapshot
# ---------------------------------------------------------------------------


def test_pool_requires_at_least_one_slot() -> None:
    with pytest.raises(ValueError, match="at least one proxy"):
        ProxyPool([])


@pytest.mark.parametrize(
    "kwargs",
    [
        {"request_delay": -0.1},
        {"rate_limit_cooldown": -1.0},
        {"blocked_cooldown": -1.0},
        {"error_cooldown": -1.0},
        {"max_cooldown": -1.0},
    ],
)
def test_pool_rejects_negative_timing_parameters(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        ProxyPool(["http://1.2.3.4:8080"], **kwargs)


async def test_pool_supports_http_socks5_and_direct_and_masks_credentials() -> None:
    async with ProxyPool(
        proxies=[
            "http://user1:topsecret1@1.2.3.4:8080",
            "socks5://user2:topsecret2@5.6.7.8:1080",
        ],
        include_direct=True,
        request_delay=0.25,
    ) as pool:
        assert len(pool) == 3
        assert pool.request_delay == 0.25
        text = repr(pool)
        assert "topsecret1" not in text
        assert "topsecret2" not in text
        assert "user1" not in text
        assert "user2" not in text
        assert "http://1.2.3.4:8080" in text
        assert "socks5://5.6.7.8:1080" in text
        assert "direct" in text

        snap = pool.snapshot()
        assert [s.label for s in snap] == [
            "http://1.2.3.4:8080",
            "socks5://5.6.7.8:1080",
            "direct",
        ]
        assert all(isinstance(s, ProxySlotSnapshot) and s.healthy for s in snap)

    # aclose() is idempotent, and acquire() after close raises RuntimeError.
    await pool.aclose()
    with pytest.raises(RuntimeError, match="closed"):
        await pool.acquire("api.cdnlibs.org")


# ---------------------------------------------------------------------------
# Per-(proxy, host) pacing, earliest-available & least-loaded selection
# ---------------------------------------------------------------------------


async def test_per_proxy_per_host_pacing_is_independent() -> None:
    clock = _FakeClock(start=0.0)
    sleeps: list[float] = []
    async with ProxyPool(
        proxies=["http://1.1.1.1:8080", "http://2.2.2.2:8080"],
        request_delay=0.2,
        clock=clock,
        sleep=_advancing_sleep(clock, sleeps),
        transport_factory=lambda _: httpx.MockTransport(lambda req: httpx.Response(200)),
    ) as pool:
        # First two acquires on host-a go to slot 0 and slot 1 with zero wait.
        l0 = await pool.acquire("host-a.example")
        l1 = await pool.acquire("host-a.example")
        assert l0 is not None and l1 is not None
        assert {l0.slot_index, l1.slot_index} == {0, 1}
        assert sleeps == []

        # Host-b has its own pacer: zero wait on slot 0 or 1 even immediately after host-a.
        lb = await pool.acquire("host-b.example")
        assert lb is not None
        assert sleeps == []

        l0.release()
        l1.release()
        lb.release()

        # Third acquire on host-a must wait 0.2s for the earliest-available slot.
        l2 = await pool.acquire("host-a.example")
        assert l2 is not None
        assert sleeps == [pytest.approx(0.2)]
        l2.release()


async def test_selection_breaks_ties_by_lowest_in_flight() -> None:
    clock = _FakeClock(start=0.0)
    async with ProxyPool(
        proxies=["http://1.1.1.1:8080", "http://2.2.2.2:8080"],
        request_delay=0.0,
        clock=clock,
        sleep=_no_sleep,
        transport_factory=lambda _: httpx.MockTransport(lambda req: httpx.Response(200)),
    ) as pool:
        # Slot 0 stays in-flight (simulating a slow proxy).
        slow = await pool.acquire("api.cdnlibs.org")
        assert slow is not None
        assert slow.slot_index == 0

        # Next request should pick slot 1 (in_flight=0) over slot 0 (in_flight=1).
        fast = await pool.acquire("api.cdnlibs.org")
        assert fast is not None
        assert fast.slot_index == 1
        assert pool.snapshot()[0].in_flight == 1
        assert pool.snapshot()[1].in_flight == 1

        # Releasing fast returns slot 1 to in_flight=0, so it's chosen again over slow slot 0.
        fast.release()
        fast2 = await pool.acquire("api.cdnlibs.org")
        assert fast2 is not None
        assert fast2.slot_index == 1

        fast2.release()
        slow.release()
        assert all(s.in_flight == 0 for s in pool.snapshot())


# ---------------------------------------------------------------------------
# QoS priority: interactive preempts queued bulk requests
# ---------------------------------------------------------------------------


async def test_interactive_priority_preempts_queued_bulk_requests() -> None:
    order: list[str] = []
    release_first_wait = asyncio.Event()

    async def gated_sleep(delay: float) -> None:
        # Let bulk tasks queue up, then release when interactive arrives.
        await release_first_wait.wait()

    clock = _FakeClock(start=0.0)
    async with ProxyPool(
        proxies=["http://1.1.1.1:8080"],
        request_delay=0.2,
        clock=clock,
        sleep=gated_sleep,
        transport_factory=lambda _: httpx.MockTransport(lambda req: httpx.Response(200)),
    ) as pool:
        # First acquire takes t=0.0 immediately, pushing slot 0's next_at to 0.2.
        first = await pool.acquire("api.cdnlibs.org", priority="bulk")
        assert first is not None
        first.release()

        async def worker(name: str, priority: Any) -> None:
            lease = await pool.acquire("api.cdnlibs.org", priority=priority)
            assert lease is not None
            order.append(name)
            lease.release()

        bulk1 = asyncio.create_task(worker("bulk-1", "bulk"))
        bulk2 = asyncio.create_task(worker("bulk-2", "bulk"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        # Interactive request arrives while bulk-1 and bulk-2 are waiting on the paced slot.
        interactive = asyncio.create_task(worker("interactive-1", "interactive"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        clock.advance(0.2)
        release_first_wait.set()
        await asyncio.gather(bulk1, bulk2, interactive)

    assert order[0] == "interactive-1"
    assert order[1:] == ["bulk-1", "bulk-2"]


# ---------------------------------------------------------------------------
# Cooldown math, exponential backoff, streak reset, host isolation, snapshot
# ---------------------------------------------------------------------------


async def test_cooldowns_exponential_backoff_and_streak_reset() -> None:
    clock = _FakeClock(start=100.0)
    async with ProxyPool(
        proxies=["http://1.1.1.1:8080"],
        request_delay=0.0,
        rate_limit_cooldown=30.0,
        blocked_cooldown=120.0,
        error_cooldown=15.0,
        max_cooldown=200.0,
        clock=clock,
        sleep=_no_sleep,
        transport_factory=lambda _: httpx.MockTransport(lambda req: httpx.Response(200)),
    ) as pool:
        # 1st 429 without Retry-After -> 30s cooldown on api host only.
        lease = await pool.acquire("api.cdnlibs.org")
        assert lease is not None
        async with lease:
            lease.record_rate_limited()

        assert await pool.acquire("api.cdnlibs.org") is None
        assert pool.min_cooldown_remaining("api.cdnlibs.org") == pytest.approx(30.0)
        assert pool.dominant_cooldown_reason("api.cdnlibs.org") == "rate_limited"
        # Different host is still completely healthy!
        other_lease = await pool.acquire("img.cdnlibs.org")
        assert other_lease is not None
        other_lease.release()

        # Filtered snapshot shows healthy on img host and unhealthy on api host.
        assert pool.snapshot(host="img.cdnlibs.org")[0].healthy is True
        api_snap = pool.snapshot(host="api.cdnlibs.org")[0]
        assert api_snap.healthy is False
        assert api_snap.cooldowns["api.cdnlibs.org"] == pytest.approx(30.0)
        assert api_snap.rate_limited == 1

        # After 30s, slot recovers; 2nd consecutive 429 -> 60s backoff.
        clock.advance(30.0)
        lease = await pool.acquire("api.cdnlibs.org")
        assert lease is not None
        async with lease:
            lease.record_rate_limited()
        assert pool.min_cooldown_remaining("api.cdnlibs.org") == pytest.approx(60.0)

        # After 60s, a 2xx resets the failure streak back to 0!
        clock.advance(60.0)
        lease = await pool.acquire("api.cdnlibs.org")
        assert lease is not None
        async with lease:
            lease.record_ok()

        # Next 429 starts back at 30s (or honors Retry-After capped at max_cooldown=200s).
        lease = await pool.acquire("api.cdnlibs.org")
        assert lease is not None
        async with lease:
            lease.record_rate_limited(retry_after=999.0)
        assert pool.min_cooldown_remaining("api.cdnlibs.org") == pytest.approx(200.0)

        # Blocked cooldown (120s -> 200s capped) and error cooldown (15s).
        clock.advance(200.0)
        lease = await pool.acquire("api.cdnlibs.org")
        assert lease is not None
        async with lease:
            lease.record_ok()
        lease = await pool.acquire("api.cdnlibs.org")
        assert lease is not None
        async with lease:
            lease.record_blocked()
        assert pool.min_cooldown_remaining("api.cdnlibs.org") == pytest.approx(120.0)
        assert pool.dominant_cooldown_reason("api.cdnlibs.org") == "blocked"

        clock.advance(120.0)
        lease = await pool.acquire("api.cdnlibs.org")
        assert lease is not None
        async with lease:
            lease.record_ok()
        lease = await pool.acquire("api.cdnlibs.org")
        assert lease is not None
        async with lease:
            lease.record_error()
        assert pool.min_cooldown_remaining("api.cdnlibs.org") == pytest.approx(15.0)
        assert pool.dominant_cooldown_reason("api.cdnlibs.org") == "error"

        snap = pool.snapshot()[0]
        assert (snap.ok, snap.rate_limited, snap.blocked, snap.errors) == (3, 3, 1, 1)


# ---------------------------------------------------------------------------
# ApiClient integration: borrowed vs owned lifecycle, failover, non-penalized errors
# ---------------------------------------------------------------------------


async def test_api_client_borrowed_vs_owned_proxy_pool() -> None:
    pool = ProxyPool(
        proxies=["http://1.1.1.1:8080"],
        request_delay=0.0,
        transport_factory=lambda _: httpx.MockTransport(
            lambda req: httpx.Response(200, json={"data": {"id": 1}})
        ),
    )
    async with ApiClient(SITE, proxy_pool=pool) as client:
        assert await client.get_title("1--x") == {"id": 1}

    # Borrowed pool is STILL open and usable after client.aclose().
    assert not pool._closed
    async with ApiClient(SITE, proxy_pool=pool) as client2:
        assert await client2.get_title("1--x") == {"id": 1}
    await pool.aclose()

    # Owned pool via proxies=[...] IS closed when client closes.
    client_owned = ApiClient(SITE, proxies=["http://user:pw@1.1.1.1:8080"])
    assert client_owned._proxy_pool is not None
    assert client_owned._owns_proxy_pool is True
    await client_owned.aclose()
    assert client_owned._proxy_pool._closed is True

    with pytest.raises(ValueError, match="at most one"):
        ApiClient(SITE, proxy_pool=pool, proxies=["http://1.1.1.1:8080"])


async def test_api_client_failover_on_429_waf403_5xx_and_transport_error() -> None:
    clock = _FakeClock(start=0.0)
    calls: list[str] = []

    def make_transport(proxy_url: str | None) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            assert proxy_url is not None
            calls.append(proxy_url)
            if "1.1.1.1" in proxy_url:
                return httpx.Response(429, headers={"Retry-After": "45"}, json={"data": {}})
            if "2.2.2.2" in proxy_url:
                return httpx.Response(
                    403,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text="<html>DDoS-Guard 403</html>",
                )
            if "3.3.3.3" in proxy_url:
                raise httpx.ConnectError(f"failed via {proxy_url}")
            if "4.4.4.4" in proxy_url:
                return httpx.Response(502, text="Bad Gateway")
            return httpx.Response(200, json={"data": {"id": 42}})

        return httpx.MockTransport(handler)

    async with ProxyPool(
        proxies=[
            "http://u:secret@1.1.1.1:8080",
            "http://u:secret@2.2.2.2:8080",
            "socks5://u:secret@3.3.3.3:1080",
            "http://u:secret@4.4.4.4:8080",
            "http://u:secret@5.5.5.5:8080",
        ],
        request_delay=0.0,
        clock=clock,
        sleep=_no_sleep,
        transport_factory=make_transport,
    ) as pool:
        async with ApiClient(SITE, proxy_pool=pool) as client:
            data = await client.get_title("42--ok")

        assert data == {"id": 42}
        assert len(calls) == 5
        snap = pool.snapshot(host="api.cdnlibs.org")
        assert [s.healthy for s in snap] == [False, False, False, False, True]
        assert snap[0].rate_limited == 1
        assert snap[1].blocked == 1
        assert snap[2].errors == 1
        assert snap[3].errors == 1
        assert snap[4].ok == 1


async def test_api_client_valid_404_and_json_403_do_not_penalize_proxy_or_retry() -> None:
    attempts = 0

    def make_transport(proxy_url: str | None) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if "missing" in request.url.path:
                return httpx.Response(404, json={"data": {}})
            return httpx.Response(403, json={"message": "Unauthorized"})

        return httpx.MockTransport(handler)

    async with ProxyPool(
        proxies=["http://1.1.1.1:8080", "http://2.2.2.2:8080"],
        request_delay=0.0,
        transport_factory=make_transport,
    ) as pool:
        async with ApiClient(SITE, proxy_pool=pool) as client:
            with pytest.raises(TitleNotFoundError):
                await client.get_title("1--missing")
            with pytest.raises(AuthRequiredError):
                await client.get_title("1--paywalled")

        assert attempts == 2
        snap = pool.snapshot()
        assert all(
            s.healthy and s.rate_limited == 0 and s.blocked == 0 and s.errors == 0 for s in snap
        )


async def test_api_client_raises_when_all_proxies_fail_or_are_cooled_down() -> None:
    clock = _FakeClock(start=0.0)

    # All proxies WAF 403 -> AccessBlockedError, and subsequent call while cooled down also raises.
    async with (
        ProxyPool(
            proxies=["http://u:pw@1.1.1.1:8080", "http://u:pw@2.2.2.2:8080"],
            request_delay=0.0,
            blocked_cooldown=120.0,
            clock=clock,
            transport_factory=lambda _: httpx.MockTransport(
                lambda req: httpx.Response(403, headers={"Content-Type": "text/html"}, text="WAF")
            ),
        ) as pool,
        ApiClient(SITE, proxy_pool=pool) as client,
    ):
        with pytest.raises(AccessBlockedError) as exc1:
            await client.get_title("1--x")
        assert "pw" not in str(exc1.value)
        # Second call hits pre-cooled-down pool immediately.
        with pytest.raises(AccessBlockedError):
            await client.get_title("1--x")

    # All proxies 429 without Retry-After -> RateLimitError carries pool's cooldown as retry_after.
    async with (
        ProxyPool(
            proxies=["http://1.1.1.1:8080"],
            request_delay=0.0,
            rate_limit_cooldown=30.0,
            clock=clock,
            transport_factory=lambda _: httpx.MockTransport(
                lambda req: httpx.Response(429, json={"data": {}})
            ),
        ) as pool,
        ApiClient(SITE, proxy_pool=pool) as client,
    ):
        with pytest.raises(RateLimitError) as rl1:
            await client.get_title("1--x")
        assert rl1.value.retry_after == pytest.approx(30.0)
        with pytest.raises(RateLimitError) as rl2:
            await client.get_title("1--x")
        assert rl2.value.retry_after == pytest.approx(30.0)

    # All proxies transport error -> sanitized httpx.TransportError, then LibSocialError.
    async with (
        ProxyPool(
            proxies=["socks5://alice:supersecret@1.1.1.1:1080"],
            request_delay=0.0,
            error_cooldown=15.0,
            clock=clock,
            transport_factory=lambda url: httpx.MockTransport(
                lambda req: (_ for _ in ()).throw(httpx.ConnectError(f"proxy {url} refused"))
            ),
        ) as pool,
        ApiClient(SITE, proxy_pool=pool) as client,
    ):
        with pytest.raises(httpx.ConnectError) as err:
            await client.get_title("1--x")
        assert "supersecret" not in str(err.value)
        assert "alice" not in str(err.value)
        assert "socks5://1.1.1.1:1080" in str(err.value)
        with pytest.raises(LibSocialError, match="unavailable"):
            await client.get_title("1--x")


# ---------------------------------------------------------------------------
# TitleClient concurrent download_title() and Catalog with ProxyPool
# ---------------------------------------------------------------------------


class _TextChapter(Chapter):
    content: str | None = None


class _TextVolume(Volume[_TextChapter]):
    pass


class _TestTitleClient(TitleClient[Title, _TextChapter, _TextVolume]):
    site = SITE
    title_model = Title
    chapter_model = _TextChapter
    volume_model = _TextVolume


class _TestCatalog(Catalog[Title]):
    site = SITE
    page_model = CatalogPage[Title]


def _toc(count: int) -> list[dict[str, Any]]:
    return [
        {
            "id": i + 1,
            "volume": str(1 if i < count // 2 else 2),
            "number": str(i + 1),
            "name": f"Ch {i + 1}",
            "branches_count": 1,
            "branches": [
                {
                    "id": i + 100,
                    "branch_id": None,
                    "created_at": "2024-01-01T00:00:00.000000Z",
                    "teams": [],
                    "user": {"id": 1, "username": "u"},
                }
            ],
        }
        for i in range(count)
    ]


async def test_download_title_concurrent_preserves_order_and_scales_with_pool(
    tmp_path: Path,
) -> None:
    toc = _toc(6)
    in_flight = 0
    max_in_flight = 0

    def make_transport(proxy_url: str | None) -> httpx.MockTransport:
        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal in_flight, max_in_flight
            if request.url.path.endswith("/chapters"):
                return httpx.Response(200, json={"data": toc})
            number = request.url.params["number"]
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            # Earlier chapters sleep longer so responses finish OUT OF ORDER.
            await asyncio.sleep(0.01 * (7 - int(number)))
            in_flight -= 1
            entry = next(e for e in toc if e["number"] == number)
            return httpx.Response(200, json={"data": {**entry, "content": f"body-{number}"}})

        return httpx.MockTransport(handler)

    progress: list[tuple[int, int]] = []
    async with ProxyPool(
        proxies=["http://1.1.1.1:8080", "http://2.2.2.2:8080", "http://3.3.3.3:8080"],
        request_delay=0.0,
        transport_factory=make_transport,
    ) as pool:
        async with _TestTitleClient(
            SLUG, cache_dir=tmp_path, proxy_pool=pool, priority="bulk"
        ) as client:
            volumes = await client.download_title(
                on_chapter=lambda done, total: progress.append((done, total))
            )

        assert not pool._closed  # Borrowed pool stays open.

    assert max_in_flight > 1  # Auto-scaled to min(3 * 2, 32) = 6 concurrent workers.
    assert [v.number for v in volumes] == ["1", "2"]
    assert [c.content for v in volumes for c in v.chapters] == [f"body-{i}" for i in range(1, 7)]
    assert progress == [(i, 6) for i in range(1, 7)]


async def test_download_title_concurrent_preserves_partial_results_on_failure(
    tmp_path: Path,
) -> None:
    toc = _toc(6)
    gate = asyncio.Event()

    def make_transport(proxy_url: str | None) -> httpx.MockTransport:
        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/chapters"):
                return httpx.Response(200, json={"data": toc})
            number = request.url.params["number"]
            if number in {"1", "2"}:
                entry = next(e for e in toc if e["number"] == number)
                return httpx.Response(200, json={"data": {**entry, "content": f"ok-{number}"}})
            if number == "3":
                await asyncio.sleep(0.02)
                return httpx.Response(403, json={"message": "paid"})
            await gate.wait()
            return httpx.Response(200, json={"data": {}})  # pragma: no cover

        return httpx.MockTransport(handler)

    async with (
        ProxyPool(
            proxies=["http://1.1.1.1:8080", "http://2.2.2.2:8080"],
            request_delay=0.0,
            transport_factory=make_transport,
        ) as pool,
        _TestTitleClient(SLUG, cache_dir=tmp_path, proxy_pool=pool) as client,
    ):
        with pytest.raises(DownloadTitleInterruptedError) as exc_info:
            await client.download_title(concurrency=4)

    err = exc_info.value
    assert isinstance(err.__cause__, AuthRequiredError)
    assert err.total == 6
    assert err.completed == 2
    assert [c.number for v in err.volumes for c in v.chapters] == ["1", "2"]


async def test_download_title_rejects_invalid_concurrency_and_respects_chapter_delay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    toc = _toc(3)
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("libsocial.title.asyncio.sleep", fake_sleep)

    def make_transport(proxy_url: str | None) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/chapters"):
                return httpx.Response(200, json={"data": toc})
            number = request.url.params["number"]
            entry = next(e for e in toc if e["number"] == number)
            return httpx.Response(200, json={"data": {**entry, "content": number}})

        return httpx.MockTransport(handler)

    async with (
        ProxyPool(
            proxies=["http://1.1.1.1:8080", "http://2.2.2.2:8080"],
            request_delay=0.0,
            transport_factory=make_transport,
        ) as pool,
        _TestTitleClient(SLUG, cache_dir=tmp_path, proxy_pool=pool) as client,
    ):
        with pytest.raises(ValueError, match="concurrency"):
            await client.download_title(concurrency=0)

        # With chapter_delay > 0 and concurrency=None, falls back to sequential (1).
        volumes = await client.download_title(chapter_delay=0.5)
        assert [c.number for v in volumes for c in v.chapters] == ["1", "2", "3"]
        assert sleeps == [0.5, 0.5]

        # Explicit concurrency > 1 with chapter_delay still works.
        sleeps.clear()
        await client.download_title(concurrency=2, chapter_delay=0.25)
        assert len(sleeps) >= 1


async def test_title_client_and_catalog_owned_and_borrowed_proxy_pool(tmp_path: Path) -> None:
    # Owned pool on TitleClient is closed on aclose().
    owned_tc = _TestTitleClient(SLUG, cache_dir=tmp_path, proxies=["http://1.1.1.1:8080"])
    assert owned_tc._proxy_pool is not None
    await owned_tc.aclose()
    assert owned_tc._proxy_pool._closed is True

    # Borrowed pool on Catalog routes requests and stays open on aclose().
    def make_transport(proxy_url: str | None) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"data": [], "meta": {"current_page": 1, "has_next_page": False}},
            )

        return httpx.MockTransport(handler)

    async with ProxyPool(
        proxies=["http://1.1.1.1:8080"],
        request_delay=0.0,
        transport_factory=make_transport,
    ) as pool:
        async with _TestCatalog(cache_dir=tmp_path, proxy_pool=pool, priority="interactive") as cat:
            page = await cat.list_titles()
        assert page.items == []
        assert not pool._closed
        assert pool.snapshot()[0].ok == 1

    # Owned pool on Catalog is closed on aclose().
    owned_cat = _TestCatalog(cache_dir=tmp_path, proxies=["http://1.1.1.1:8080"])
    assert owned_cat._proxy_pool is not None
    await owned_cat.aclose()
    assert owned_cat._proxy_pool._closed is True
