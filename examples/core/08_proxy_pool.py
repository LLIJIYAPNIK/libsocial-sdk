"""Multi-IP egress with ProxyPool: per-proxy pacing, failover, QoS priority and observability.

A single IP against api.cdnlibs.org is paced at 5 req/s (0.2 s between starts) to avoid
rate limits. `ProxyPool` scales throughput horizontally across multiple HTTP/HTTPS/SOCKS5
proxies (and optionally direct egress) while keeping that safe 0.2 s rate *per (proxy, host)*.

Pass `proxy_pool=pool` to borrow one shared lifespan pool across many short-lived clients
(clients never close a borrowed pool in `aclose()`), or pass `proxies=[...]` to let a single
client create and close its own temporary pool. Interactive requests (`priority="interactive"`)
jump ahead of bulk downloads (`priority="bulk"`) on the same pool.

Pass your own proxies via `LIBSOCIAL_PROXIES` (comma-separated) to run against real proxies;
without it, this script uses `include_direct=True` so it still runs out of the box.
"""

import asyncio
import os

from libsocial import (
    ApiClient,
    Priority,
    ProxyLease,
    ProxyPool,
    ProxySlotSnapshot,
    Site,
)

MANGALIB = Site(id=1, origin="https://mangalib.me")


def format_snapshot(slots: list[ProxySlotSnapshot]) -> str:
    return ", ".join(
        f"{s.label} (healthy={s.healthy}, ok={s.ok}, 429={s.rate_limited}, "
        f"blocked={s.blocked}, err={s.errors})"
        for s in slots
    )


async def main() -> None:
    raw = os.environ.get("LIBSOCIAL_PROXIES", "")
    proxies = [item.strip() for item in raw.split(",") if item.strip()]

    async with ProxyPool(
        proxies=proxies,
        include_direct=not proxies,
        request_delay=0.2,
    ) as pool:
        print("pool:", repr(pool), f"({len(pool)} slot(s))")

        # Low-level lease API (used internally by ApiClient and site image fetchers).
        priority: Priority = "interactive"
        lease: ProxyLease | None = await pool.acquire("api.cdnlibs.org", priority=priority)
        if lease is not None:
            async with lease:
                print("leased slot:", lease.label)

        # Borrowed pool: closing ApiClient leaves `pool` open for other clients.
        async with ApiClient(MANGALIB, proxy_pool=pool, priority="interactive") as interactive:
            statuses = await interactive.list_statuses()
        async with ApiClient(MANGALIB, proxy_pool=pool, priority="bulk") as bulk:
            genres = await bulk.list_genres()

        print(f"fetched {len(statuses)} statuses and {len(genres)} genres")
        print("snapshot:", format_snapshot(pool.snapshot()))


if __name__ == "__main__":
    asyncio.run(main())
