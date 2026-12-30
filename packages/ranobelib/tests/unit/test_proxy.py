"""Unit tests for RanobeLib / Catalog / ApiClient / EPUB & PDF exporters with ProxyPool."""

from __future__ import annotations

import zipfile
from pathlib import Path

import httpx
import pytest

import libsocial
import ranobelib
from ranobelib import Catalog, ProxyPool, RanobeLib
from ranobelib.client import ApiClient
from ranobelib.exporters import EXPORTERS
from ranobelib.exporters._illustrations import download_images_via_pool
from ranobelib.models import Chapter, Cover, Title

JPEG = b"\xff\xd8\xff\xe0fake-jpeg"
COVER_URL = "https://cover.cdnlibs.org/cover.jpg"
INLINE_URL = "https://ranobelib.me/uploads/ch1/illu.jpg"

TITLE_PAYLOAD = {
    "id": 6712,
    "name": "Example Novel",
    "slug": "example-novel",
    "slug_url": "6712--example-novel",
    "cover": {"default": COVER_URL},
    "ageRestriction": {"id": 1, "label": "16+"},
    "status": {"id": 1, "label": "Онгоинг"},
    "items_count": {"uploaded": 1},
}


def _chapter() -> Chapter:
    return Chapter(
        id=1,
        volume="1",
        number="1",
        name="Opening",
        content=f'<p>Hello</p><img src="{INLINE_URL}" />',
    )


def test_ranobelib_reexports_proxy_pool_types() -> None:
    assert ranobelib.ProxyPool is libsocial.ProxyPool
    assert ranobelib.ProxySlotSnapshot is libsocial.ProxySlotSnapshot
    assert ranobelib.Priority is libsocial.Priority


async def test_ranobelib_api_client_catalog_and_owned_vs_borrowed_pools(tmp_path: Path) -> None:
    def make_transport(proxy_url: str | None) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/manga":
                return httpx.Response(
                    200,
                    json={"data": [], "meta": {"current_page": 1, "has_next_page": False}},
                )
            return httpx.Response(200, json={"data": TITLE_PAYLOAD})

        return httpx.MockTransport(handler)

    async with ProxyPool(
        proxies=["http://u:pw@1.1.1.1:8080"],
        request_delay=0.0,
        transport_factory=make_transport,
    ) as pool:
        async with ApiClient(proxy_pool=pool, priority="interactive") as api:
            data = await api.get_title("6712--example-novel")
            assert data["id"] == 6712
        async with Catalog(cache_dir=tmp_path, proxy_pool=pool, priority="bulk") as cat:
            page = await cat.list_titles()
            assert page.items == []
        async with RanobeLib(
            "6712--example-novel", cache_dir=tmp_path, proxy_pool=pool, priority="bulk"
        ) as lib:
            info = await lib.get_info()
            assert info.id == 6712
            # Non-image exporter (txt) ignores proxy_pool seamlessly.
            txt_path = await lib.export([_chapter()], fmt="txt", path=tmp_path / "out.txt")
            assert txt_path.is_file()
        assert not pool._closed

    # Owned pools close with client.
    owned_lib = RanobeLib(
        "6712--example-novel", cache_dir=tmp_path, proxies=["http://1.1.1.1:8080"]
    )
    assert owned_lib._proxy_pool is not None
    await owned_lib.aclose()
    assert owned_lib._proxy_pool._closed is True

    owned_cat = Catalog(cache_dir=tmp_path, proxies=["http://1.1.1.1:8080"])
    assert owned_cat._proxy_pool is not None
    await owned_cat.aclose()
    assert owned_cat._proxy_pool._closed is True


async def test_download_images_via_pool_failover_and_best_effort_skip() -> None:
    def make_transport(proxy_url: str | None) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            assert proxy_url is not None
            if request.url.path.endswith("/missing.jpg"):
                return httpx.Response(404)
            if request.url.path.endswith("/json403.jpg"):
                return httpx.Response(403, json={"message": "forbidden"})
            if "1.1.1.1" in proxy_url:
                return httpx.Response(429, headers={"Retry-After": "10"})
            if "2.2.2.2" in proxy_url:
                return httpx.Response(403, headers={"Content-Type": "text/html"}, text="WAF")
            if "3.3.3.3" in proxy_url:
                raise httpx.ConnectError("connection reset")
            if "4.4.4.4" in proxy_url:
                return httpx.Response(502)
            return httpx.Response(200, content=JPEG, headers={"Content-Type": "image/jpeg"})

        return httpx.MockTransport(handler)

    async with ProxyPool(
        proxies=[
            "http://1.1.1.1:8080",
            "http://2.2.2.2:8080",
            "http://3.3.3.3:8080",
            "http://4.4.4.4:8080",
            "http://5.5.5.5:8080",
        ],
        request_delay=0.0,
        transport_factory=make_transport,
    ) as pool:
        assert await download_images_via_pool(pool, [], headers={}) == {}
        images = await download_images_via_pool(
            pool,
            [
                COVER_URL,
                "https://cover.cdnlibs.org/missing.jpg",
                "https://cover.cdnlibs.org/json403.jpg",
            ],
            headers={"Referer": "https://ranobelib.me/"},
            priority="bulk",
        )
        assert images == {COVER_URL: JPEG}


async def test_ranobelib_epub_export_routes_illustrations_through_proxy_pool(
    tmp_path: Path,
) -> None:
    def make_transport(proxy_url: str | None) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            assert proxy_url is not None
            if request.url.host == "api.cdnlibs.org":
                return httpx.Response(200, json={"data": TITLE_PAYLOAD})
            # Proxy 1 gets 429 on images; proxy 2 serves cover + inline illustration.
            if "1.1.1.1" in proxy_url:
                return httpx.Response(429, headers={"Retry-After": "bad"})
            return httpx.Response(200, content=JPEG, headers={"Content-Type": "image/jpeg"})

        return httpx.MockTransport(handler)

    out_path = tmp_path / "novel.epub"
    async with (
        ProxyPool(
            proxies=["http://1.1.1.1:8080", "http://2.2.2.2:8080"],
            request_delay=0.0,
            transport_factory=make_transport,
        ) as pool,
        RanobeLib(
            "6712--example-novel", cache_dir=tmp_path / "cache", proxy_pool=pool, priority="bulk"
        ) as lib,
    ):
        await lib.export([_chapter()], fmt="epub", path=out_path)
        snap = pool.snapshot()
        assert snap[0].rate_limited >= 1
        assert snap[1].ok >= 2

    with zipfile.ZipFile(out_path) as epub_zip:
        names = epub_zip.namelist()
        assert any("cover.jpg" in name for name in names)
        assert any("img0001.jpg" in name for name in names)


@pytest.mark.skipif("pdf" not in EXPORTERS, reason="WeasyPrint native libraries unavailable")
async def test_ranobelib_pdf_export_routes_illustrations_through_proxy_pool(
    tmp_path: Path,
) -> None:
    def make_transport(proxy_url: str | None) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "api.cdnlibs.org":
                return httpx.Response(200, json={"data": TITLE_PAYLOAD})
            return httpx.Response(200, content=JPEG, headers={"Content-Type": "image/jpeg"})

        return httpx.MockTransport(handler)

    out_path = tmp_path / "novel.pdf"
    async with (
        ProxyPool(
            proxies=["http://1.1.1.1:8080"],
            request_delay=0.0,
            transport_factory=make_transport,
        ) as pool,
        RanobeLib("6712--example-novel", cache_dir=tmp_path / "cache", proxy_pool=pool) as lib,
    ):
        await lib.export([_chapter()], fmt="pdf", path=out_path)
        assert pool.snapshot()[0].ok >= 2

    assert out_path.read_bytes().startswith(b"%PDF")
    assert Title.model_validate(TITLE_PAYLOAD).cover == Cover(default=COVER_URL)
