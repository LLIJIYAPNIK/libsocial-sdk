"""Unit tests for MangaLib multi-proxy ImageFetcher, scaled concurrency, and pipelined export."""

from __future__ import annotations

import asyncio
import zipfile
from pathlib import Path

import httpx
import pytest

import libsocial
import mangalib
from mangalib import Catalog, MangaLib, PageDownloadError, ProxyPool
from mangalib.images import ImageFetcher
from mangalib.models import Chapter, ImageServer, Page

COMPRESS = ImageServer(id="compress", label="Сжатия", url="https://img3.cdnlibs.org")
DOWNLOAD = ImageServer(id="download", label="Скачивание", url="https://img4.cdnlibs.org")
MAIN = ImageServer(id="main", label="Первый", url="https://img2.imglib.info")
PAGE = Page(id=1, number=1, image="01.jpg", url="//manga/x/chapters/1-1/01.jpg")
JPEG = b"\xff\xd8\xff\xe0jpeg-bytes"

SERVERS_PAYLOAD = [
    {"id": "compress", "label": "Сжатия", "url": COMPRESS.url, "site_ids": [1]},
    {"id": "download", "label": "Скачивание", "url": DOWNLOAD.url, "site_ids": [1]},
    {"id": "main", "label": "Первый", "url": MAIN.url, "site_ids": [1]},
]

TITLE_PAYLOAD = {
    "id": 7965,
    "name": "Chainsaw Man",
    "slug": "chainsaw-man",
    "slug_url": "7965--chainsaw-man",
    "cover": {},
    "ageRestriction": {"id": 1, "label": "16+"},
    "status": {"id": 1, "label": "Онгоинг"},
    "items_count": {"uploaded": 4},
}


def _chapter(number: int, page_count: int) -> Chapter:
    return Chapter(
        id=number,
        volume="1",
        number=str(number),
        name=f"Chapter {number}",
        pages=[
            Page(
                id=number * 100 + i,
                number=i,
                image=f"{i}.jpg",
                url=f"//manga/x/chapters/1-{number}/{i}.jpg",
            )
            for i in range(1, page_count + 1)
        ],
    )


def test_mangalib_reexports_proxy_pool_types() -> None:
    assert mangalib.ProxyPool is libsocial.ProxyPool
    assert mangalib.ProxySlotSnapshot is libsocial.ProxySlotSnapshot
    assert mangalib.Priority is libsocial.Priority


def test_image_fetcher_requires_client_or_proxy_pool() -> None:
    with pytest.raises(ValueError, match="either client or proxy_pool"):
        ImageFetcher()


async def test_image_fetcher_fails_over_across_proxies_on_same_server_before_next_server() -> None:
    attempts: list[tuple[str, str]] = []

    def make_transport(proxy_url: str | None) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            assert proxy_url is not None
            attempts.append((proxy_url, request.url.host))
            if "1.1.1.1" in proxy_url:
                return httpx.Response(429, headers={"Retry-After": "30"}, text="rate limited")
            if "2.2.2.2" in proxy_url:
                raise httpx.ConnectError(f"proxy {proxy_url} unreachable")
            if "3.3.3.3" in proxy_url:
                return httpx.Response(403, headers={"Content-Type": "text/html"}, text="WAF 403")
            if "4.4.4.4" in proxy_url:
                return httpx.Response(503, text="unavailable")
            return httpx.Response(200, content=JPEG, headers={"Content-Type": "image/jpeg"})

        return httpx.MockTransport(handler)

    async with ProxyPool(
        proxies=[
            "http://u:secret@1.1.1.1:8080",
            "socks5://u:secret@2.2.2.2:1080",
            "http://u:secret@3.3.3.3:8080",
            "http://u:secret@4.4.4.4:8080",
            "http://u:secret@5.5.5.5:8080",
        ],
        request_delay=0.0,
        transport_factory=make_transport,
    ) as pool:
        fetcher = ImageFetcher(proxy_pool=pool, priority="bulk")
        data = await fetcher.download(PAGE, [COMPRESS, DOWNLOAD])

        assert data == JPEG
        # All 5 attempts stayed on `compress` (`img3.cdnlibs.org`) — never touched `download`.
        assert len(attempts) == 5
        assert all(host == "img3.cdnlibs.org" for _, host in attempts)
        snap = pool.snapshot(host="img3.cdnlibs.org")
        assert snap[0].rate_limited == 1
        assert snap[1].errors == 1
        assert snap[2].blocked == 1
        assert snap[3].errors == 1
        assert snap[4].ok == 1


async def test_image_fetcher_falls_back_to_next_server_when_all_proxies_fail_on_first() -> None:
    def make_transport(proxy_url: str | None) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "img3.cdnlibs.org":
                return httpx.Response(429, headers={"Retry-After": "bad"}, text="429")
            return httpx.Response(
                200,
                content=JPEG,
                headers={"Content-Type": "image/jpeg", "Content-Length": str(len(JPEG))},
            )

        return httpx.MockTransport(handler)

    async with ProxyPool(
        proxies=["http://1.1.1.1:8080", "http://2.2.2.2:8080"],
        request_delay=0.0,
        transport_factory=make_transport,
    ) as pool:
        fetcher = ImageFetcher(proxy_pool=pool)
        assert await fetcher.download(PAGE, [COMPRESS, DOWNLOAD]) == JPEG
        # `compress` proxies are cooled down, so `size()` skips straight to healthy `download`.
        assert await fetcher.size(PAGE, [COMPRESS, DOWNLOAD]) == len(JPEG)


async def test_image_fetcher_sanitizes_credentials_and_handles_non_retryable_responses() -> None:
    def make_transport(proxy_url: str | None) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "img3.cdnlibs.org":
                raise httpx.ConnectError(f"failed via {proxy_url}")
            if request.url.host == "img4.cdnlibs.org":
                return httpx.Response(200, headers={"Content-Type": "text/html"}, text="html")
            return httpx.Response(404, text="missing")

        return httpx.MockTransport(handler)

    async with ProxyPool(
        proxies=["socks5://alice:topsecret@1.1.1.1:1080"],
        request_delay=0.0,
        transport_factory=make_transport,
    ) as pool:
        fetcher = ImageFetcher(proxy_pool=pool)
        with pytest.raises(PageDownloadError) as exc_info:
            await fetcher.download(PAGE, [COMPRESS, DOWNLOAD, MAIN])

    message = str(exc_info.value)
    assert "topsecret" not in message
    assert "alice" not in message
    assert "socks5://1.1.1.1:1080" in message
    assert "not an image" in message
    assert "HTTP 404" in message


async def test_image_fetcher_does_not_penalize_proxy_on_json_403() -> None:
    async with ProxyPool(
        proxies=["http://1.1.1.1:8080", "http://2.2.2.2:8080"],
        request_delay=0.0,
        transport_factory=lambda _: httpx.MockTransport(
            lambda req: httpx.Response(403, json={"message": "forbidden"})
        ),
    ) as pool:
        fetcher = ImageFetcher(proxy_pool=pool)
        with pytest.raises(PageDownloadError):
            await fetcher.download(PAGE, [COMPRESS])
        assert all(s.healthy and s.blocked == 0 for s in pool.snapshot())


async def test_mangalib_and_catalog_borrowed_owned_pools_and_scaled_concurrency(
    tmp_path: Path,
) -> None:
    def make_transport(proxy_url: str | None) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "api.cdnlibs.org":
                if "imageServers" in str(request.url):
                    return httpx.Response(200, json={"data": {"imageServers": SERVERS_PAYLOAD}})
                return httpx.Response(
                    200,
                    json={"data": [], "meta": {"current_page": 1, "has_next_page": False}},
                )
            return httpx.Response(200, content=JPEG, headers={"Content-Type": "image/jpeg"})

        return httpx.MockTransport(handler)

    async with ProxyPool(
        proxies=[f"http://10.0.0.{i}:8080" for i in range(1, 5)],
        request_delay=0.0,
        transport_factory=make_transport,
    ) as pool:
        async with MangaLib("7965--chainsaw-man", cache_dir=tmp_path, proxy_pool=pool) as lib:
            assert lib._resolve_image_concurrency(None) == 20  # min(5 * 4, 100)
            assert lib._resolve_image_concurrency(3) == 3
            pages = await lib.download_pages(_chapter(1, 4))
            assert pages == [JPEG] * 4
        assert not pool._closed

        async with Catalog(cache_dir=tmp_path, proxy_pool=pool, priority="interactive") as cat:
            page = await cat.list_titles()
            assert page.items == []
        assert not pool._closed

    # Cap at 100 for very large pools.
    async with (
        ProxyPool(
            proxies=[f"http://10.0.1.{i}:8080" for i in range(1, 30)],
            request_delay=0.0,
            transport_factory=make_transport,
        ) as big_pool,
        MangaLib("7965--chainsaw-man", cache_dir=tmp_path, proxy_pool=big_pool) as lib,
    ):
        assert lib._resolve_image_concurrency(None) == 100

    # Without pool, default is 5.
    async with MangaLib("7965--chainsaw-man", cache_dir=tmp_path) as plain:
        assert plain._resolve_image_concurrency(None) == 5

    # Owned pool closes on aclose().
    owned_lib = MangaLib("7965--chainsaw-man", cache_dir=tmp_path, proxies=["http://1.1.1.1:8080"])
    assert owned_lib._proxy_pool is not None
    await owned_lib.aclose()
    assert owned_lib._proxy_pool._closed is True

    owned_cat = Catalog(cache_dir=tmp_path, proxies=["http://1.1.1.1:8080"])
    assert owned_cat._proxy_pool is not None
    await owned_cat.aclose()
    assert owned_cat._proxy_pool._closed is True


async def test_export_pipelined_prefetches_next_chapter_before_current_finishes(
    tmp_path: Path,
) -> None:
    ch1_last_gate = asyncio.Event()
    ch2_started = asyncio.Event()

    def make_transport(proxy_url: str | None) -> httpx.MockTransport:
        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "api.cdnlibs.org":
                if "imageServers" in str(request.url):
                    return httpx.Response(200, json={"data": {"imageServers": SERVERS_PAYLOAD}})
                return httpx.Response(200, json={"data": TITLE_PAYLOAD})
            path = request.url.path
            if path.endswith("/1-1/2.jpg"):
                # Hold chapter 1's last page until chapter 2 has ALREADY started downloading!
                await ch2_started.wait()
                ch1_last_gate.set()
            if "/1-2/" in path:
                ch2_started.set()
            return httpx.Response(
                200,
                content=JPEG + path.encode(),
                headers={"Content-Type": "image/jpeg"},
            )

        return httpx.MockTransport(handler)

    chapters = [_chapter(1, 2), _chapter(2, 2), _chapter(3, 2)]
    progress: list[tuple[int, int]] = []
    out_path = tmp_path / "pipelined.cbz"

    async with (
        ProxyPool(
            proxies=["http://1.1.1.1:8080", "http://2.2.2.2:8080"],
            request_delay=0.0,
            transport_factory=make_transport,
        ) as pool,
        MangaLib(
            "7965--chainsaw-man", cache_dir=tmp_path / "cache", proxy_pool=pool, priority="bulk"
        ) as lib,
    ):
        result = await lib.export(
            chapters,
            fmt="cbz",
            path=out_path,
            on_chapter=lambda done, total: progress.append((done, total)),
        )

    assert ch1_last_gate.is_set()
    assert result == out_path
    assert progress == [(1, 3), (2, 3), (3, 3)]
    with zipfile.ZipFile(out_path) as archive:
        image_names = [n for n in archive.namelist() if n.endswith(".jpg")]
        assert len(image_names) == 6
        contents = [archive.read(name) for name in image_names]
        assert contents == [
            JPEG + f"/manga/x/chapters/1-{ch}/{p}.jpg".encode() for ch in (1, 2, 3) for p in (1, 2)
        ]


async def test_export_pipelined_handles_chapter_larger_than_max_buffered_pages(
    tmp_path: Path,
) -> None:
    def make_transport(proxy_url: str | None) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "api.cdnlibs.org":
                if "imageServers" in str(request.url):
                    return httpx.Response(200, json={"data": {"imageServers": SERVERS_PAYLOAD}})
                return httpx.Response(200, json={"data": TITLE_PAYLOAD})
            return httpx.Response(200, content=JPEG, headers={"Content-Type": "image/jpeg"})

        return httpx.MockTransport(handler)

    # First chapter has 5 pages > max_buffered_pages=2: must still succeed without deadlocking.
    chapters = [_chapter(1, 5), _chapter(2, 2)]
    out_path = tmp_path / "bounded.cbz"

    async with (
        ProxyPool(
            proxies=["http://1.1.1.1:8080", "http://2.2.2.2:8080"],
            request_delay=0.0,
            transport_factory=make_transport,
        ) as pool,
        MangaLib("7965--chainsaw-man", cache_dir=tmp_path / "cache", proxy_pool=pool) as lib,
    ):
        await lib.export(chapters, fmt="cbz", path=out_path, max_buffered_pages=2)
        with pytest.raises(ValueError, match="prefetch_chapters"):
            await lib.export(chapters, fmt="cbz", path=out_path, prefetch_chapters=0)
        with pytest.raises(ValueError, match="max_buffered_pages"):
            await lib.export(chapters, fmt="cbz", path=out_path, max_buffered_pages=0)

    with zipfile.ZipFile(out_path) as archive:
        assert len([n for n in archive.namelist() if n.endswith(".jpg")]) == 7


async def test_export_pipelined_cancels_remaining_tasks_and_leaves_no_file_on_error(
    tmp_path: Path,
) -> None:
    hold_ch3 = asyncio.Event()

    def make_transport(proxy_url: str | None) -> httpx.MockTransport:
        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "api.cdnlibs.org":
                if "imageServers" in str(request.url):
                    return httpx.Response(200, json={"data": {"imageServers": SERVERS_PAYLOAD}})
                return httpx.Response(200, json={"data": TITLE_PAYLOAD})
            if "/1-2/" in request.url.path:
                return httpx.Response(404)
            if "/1-3/" in request.url.path:
                await hold_ch3.wait()
            return httpx.Response(200, content=JPEG, headers={"Content-Type": "image/jpeg"})

        return httpx.MockTransport(handler)

    chapters = [_chapter(1, 1), _chapter(2, 1), _chapter(3, 1)]
    out_path = tmp_path / "failed.cbz"

    async with (
        ProxyPool(
            proxies=["http://1.1.1.1:8080", "http://2.2.2.2:8080"],
            request_delay=0.0,
            transport_factory=make_transport,
        ) as pool,
        MangaLib("7965--chainsaw-man", cache_dir=tmp_path / "cache", proxy_pool=pool) as lib,
    ):
        with pytest.raises(PageDownloadError):
            await lib.export(chapters, fmt="cbz", path=out_path, prefetch_chapters=3)

    assert not out_path.exists()
