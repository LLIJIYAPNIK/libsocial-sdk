"""Multi-IP egress with ProxyPool, QoS priority, concurrent download_title() and pipelined export.

A single IP against api.cdnlibs.org and the image servers is paced at 5 req/s (0.2 s between
starts). Sharing one `ProxyPool` across clients scales both chapter fetches and page image
downloads horizontally while keeping that safe per-`(proxy, host)` rate:

- Pass `proxy_pool=pool` to borrow a long-lived pool (closing `MangaLib` / `Catalog` never
  closes the pool — ideal for web apps creating short-lived clients per request).
- Pass `priority="interactive"` for online reader / catalog requests and `priority="bulk"`
  for background `download_title()` + `export()` jobs sharing the same pool.
- With a pool, `download_title()` fetches chapters concurrently, image concurrency scales up
  to `min(5 * len(pool), 100)`, and `export()` prefetches upcoming chapters with a bounded
  page buffer (`prefetch_chapters=`, `max_buffered_pages=`).

Set `MANGALIB_PROXIES="http://user:pass@1.2.3.4:8080,socks5://user:pass@5.6.7.8:1080"` to run
through real proxies; without it, this script uses `include_direct=True`.
"""

import asyncio
import os
import tempfile
from pathlib import Path

from mangalib import Catalog, MangaLib, Priority, ProxyPool, ProxySlotSnapshot

TITLE_URL = "https://mangalib.me/ru/manga/7965--chainsaw-man"


def summarize(slots: list[ProxySlotSnapshot]) -> str:
    return ", ".join(
        f"{s.label} (healthy={s.healthy}, ok={s.ok}, 429={s.rate_limited}, err={s.errors})"
        for s in slots
    )


async def main() -> None:
    raw = os.environ.get("MANGALIB_PROXIES", "")
    proxies = [item.strip() for item in raw.split(",") if item.strip()]

    with tempfile.TemporaryDirectory() as tmp:
        cache_dir = Path(tmp) / "cache"
        cbz_path = Path(tmp) / "chapters.cbz"

        async with ProxyPool(
            proxies=proxies,
            include_direct=not proxies,
            request_delay=0.2,
        ) as pool:
            reader_priority: Priority = "interactive"
            async with Catalog(
                cache_dir=cache_dir, proxy_pool=pool, priority=reader_priority
            ) as catalog:
                page = await catalog.list_titles(query="chainsaw", per_page=10)
            print(f"catalog hits: {len(page.items)}")

            # Bulk download + pipelined CBZ export on the same shared pool.
            async with MangaLib(
                TITLE_URL, cache_dir=cache_dir, proxy_pool=pool, priority="bulk"
            ) as lib:
                chapter = await lib.get_chapter(volume=1, number="1", branch_id=4667)
                await lib.export(
                    [chapter],
                    fmt="cbz",
                    path=cbz_path,
                    prefetch_chapters=2,
                )
            print(f"exported {cbz_path.name} ({cbz_path.stat().st_size} bytes)")
            print("pool snapshot:", summarize(pool.snapshot()))


if __name__ == "__main__":
    asyncio.run(main())
