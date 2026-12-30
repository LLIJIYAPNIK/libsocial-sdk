"""Multi-IP egress with ProxyPool, QoS priority and concurrent download_title().

Sharing one `ProxyPool` across `RanobeLib` and `Catalog` scales chapter downloads across
multiple HTTP/HTTPS/SOCKS5 proxies while keeping a safe per-`(proxy, host)` request rate
(default 0.2 s). Pass `proxy_pool=pool` to borrow a lifespan pool (closing `RanobeLib` never
closes `pool`), or `proxies=[...]` for a temporary owned pool.

When a `ProxyPool` is configured, `download_title()` fetches chapters concurrently (preserving
chapter/volume ordering), and `export(fmt="epub" | "pdf")` routes cover and chapter
illustration downloads through the same pool.

Set `RANOBELIB_PROXIES="http://user:pass@1.2.3.4:8080,socks5://user:pass@5.6.7.8:1080"` to run
through real proxies; without it, this script uses `include_direct=True`.
"""

import asyncio
import os
import tempfile
from pathlib import Path

from ranobelib import Catalog, Priority, ProxyPool, ProxySlotSnapshot, RanobeLib

TITLE_URL = "https://ranobelib.me/ru/book/6712--high-school-dxd-novel"


def summarize(slots: list[ProxySlotSnapshot]) -> str:
    return ", ".join(
        f"{s.label} (healthy={s.healthy}, ok={s.ok}, 429={s.rate_limited}, err={s.errors})"
        for s in slots
    )


async def main() -> None:
    raw = os.environ.get("RANOBELIB_PROXIES", "")
    proxies = [item.strip() for item in raw.split(",") if item.strip()]

    with tempfile.TemporaryDirectory() as tmp:
        cache_dir = Path(tmp) / "cache"
        epub_path = Path(tmp) / "sample.epub"

        async with ProxyPool(
            proxies=proxies,
            include_direct=not proxies,
            request_delay=0.2,
        ) as pool:
            interactive: Priority = "interactive"
            async with Catalog(
                cache_dir=cache_dir, proxy_pool=pool, priority=interactive
            ) as catalog:
                page = await catalog.list_titles(query="dxd", per_page=10)
            print(f"catalog hits: {len(page.items)}")

            async with RanobeLib(
                TITLE_URL, cache_dir=cache_dir, proxy_pool=pool, priority="bulk"
            ) as lib:
                chapter = await lib.get_chapter(volume=1, number="1")
                await lib.export([chapter], fmt="epub", path=epub_path)
            print(f"exported {epub_path.name} ({epub_path.stat().st_size} bytes)")
            print("pool snapshot:", summarize(pool.snapshot()))


if __name__ == "__main__":
    asyncio.run(main())
