"""Multi-IP egress pool: per-proxy pacing, failover, cooldowns, QoS priority and observability."""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from types import TracebackType
from typing import Literal, Self
from urllib.parse import unquote

import httpx

Priority = Literal["interactive", "bulk"]
"""Request scheduling priority on a ``ProxyPool``.

``"interactive"`` requests (online reader pages, catalog queries, single-chapter reads) are
dispatched ahead of ``"bulk"`` requests (background whole-title downloads and archive exports)
when both share the same pool.
"""

CooldownReason = Literal["rate_limited", "blocked", "error"]
"""Why a ``(proxy, host)`` pair was placed into cooldown."""

DEFAULT_PROXY_REQUEST_DELAY = 0.2
"""Default minimum time, in seconds, between request starts per ``(proxy, host)``."""

DEFAULT_RATE_LIMIT_COOLDOWN = 30.0
"""Initial cooldown, in seconds, for a ``(proxy, host)`` that returned HTTP 429 without a
``Retry-After`` header (doubled per consecutive failure up to ``max_cooldown``)."""

DEFAULT_BLOCKED_COOLDOWN = 120.0
"""Initial cooldown, in seconds, for a ``(proxy, host)`` that returned an HTML 403 WAF page
(doubled per consecutive failure up to ``max_cooldown``)."""

DEFAULT_ERROR_COOLDOWN = 15.0
"""Initial cooldown, in seconds, for a ``(proxy, host)`` after a transport error or 5xx
response (doubled per consecutive failure up to ``max_cooldown``)."""

DEFAULT_MAX_COOLDOWN = 600.0
"""Upper cap, in seconds, on any exponential backoff cooldown."""

_SUPPORTED_SCHEMES = frozenset({"http", "https", "socks5", "socks5h"})
_PRIORITY_RANKS: dict[str, int] = {"interactive": 0, "bulk": 1}
_URL_CREDENTIALS_RE = re.compile(r"(?i)([a-z][a-z0-9+.-]*://)([^/\s@]+)@")


def validate_priority(priority: str) -> Priority:
    """Validate and narrow a QoS priority string."""
    if priority == "interactive":
        return "interactive"
    if priority == "bulk":
        return "bulk"
    raise ValueError(f"priority must be 'interactive' or 'bulk', got {priority!r}.")


def mask_proxy_url(proxy_url: str) -> str:
    """Validate ``proxy_url`` and return its credential-free ``scheme://host[:port]`` label.

    Raises:
        ValueError: If ``proxy_url`` is empty, malformed, missing a host, or uses an
            unsupported scheme. Credentials are scrubbed before being included in the error.
    """
    if not proxy_url or not proxy_url.strip():
        raise ValueError("Proxy URL must not be empty.")
    try:
        parsed = httpx.URL(proxy_url)
    except httpx.InvalidURL as exc:
        raise ValueError(f"Invalid proxy URL: {sanitize_proxy_text(proxy_url)!r}") from exc

    scheme = parsed.scheme.lower()
    if scheme not in _SUPPORTED_SCHEMES or not parsed.host:
        raise ValueError(
            f"Unsupported or incomplete proxy URL: {sanitize_proxy_text(proxy_url)!r}. "
            f"Expected one of: {', '.join(sorted(_SUPPORTED_SCHEMES))}."
        )
    host = f"[{parsed.host}]" if ":" in parsed.host else parsed.host
    if parsed.port is not None:
        return f"{scheme}://{host}:{parsed.port}"
    return f"{scheme}://{host}"


def _extract_secrets(proxy_url: str) -> tuple[str, ...]:
    """Collect credential substrings from ``proxy_url`` so they can be scrubbed from errors."""
    parsed = httpx.URL(proxy_url)
    raw: list[str] = []
    if parsed.userinfo:
        userinfo = parsed.userinfo.decode("utf-8", errors="ignore")
        if userinfo:
            raw.append(userinfo)
            unquoted_info = unquote(userinfo)
            if unquoted_info:
                raw.append(unquoted_info)
    if parsed.password:
        raw.append(parsed.password)
        unquoted_pw = unquote(parsed.password)
        if unquoted_pw:
            raw.append(unquoted_pw)
    # Longest first so replacing a full "user:pass" takes precedence over a shorter piece.
    unique = dict.fromkeys(s for s in raw if s)
    return tuple(sorted(unique, key=len, reverse=True))


def sanitize_proxy_text(text: str, secrets: Iterable[str] = ()) -> str:
    """Scrub proxy credentials from ``text`` so secrets never leak into logs or exceptions."""
    cleaned = _URL_CREDENTIALS_RE.sub(r"\1", text)
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "***")
    return cleaned


@dataclass(frozen=True)
class ProxySlotSnapshot:
    """Point-in-time status and counters for one egress slot in a ``ProxyPool``.

    Attributes:
        label: Masked egress label (``"http://1.2.3.4:8080"``, ``"socks5://5.6.7.8:1080"``,
            or ``"direct"``) — credentials are never included.
        healthy: ``True`` when the slot has no active cooldown (across all hosts, or on the
            ``host`` passed to ``ProxyPool.snapshot(host=...)``).
        cooldowns: Mapping of ``host -> remaining_seconds`` for hosts currently in cooldown.
        in_flight: Number of requests currently executing through this slot.
        ok: Total successful (``2xx``) responses served by this slot.
        rate_limited: Total ``429`` responses recorded on this slot.
        blocked: Total WAF HTML ``403`` responses recorded on this slot.
        errors: Total transport or ``5xx`` errors recorded on this slot.
    """

    label: str
    healthy: bool
    cooldowns: dict[str, float]
    in_flight: int
    ok: int
    rate_limited: int
    blocked: int
    errors: int


class _HostState:
    __slots__ = ("cooldown_reason", "cooldown_until", "failure_streak", "next_at")

    def __init__(self) -> None:
        self.next_at: float | None = None
        self.cooldown_until: float = 0.0
        self.cooldown_reason: CooldownReason | None = None
        self.failure_streak: int = 0


class _ProxySlot:
    __slots__ = (
        "blocked",
        "client",
        "errors",
        "hosts",
        "in_flight",
        "index",
        "label",
        "ok",
        "proxy_url",
        "rate_limited",
        "secrets",
    )

    def __init__(
        self,
        *,
        index: int,
        proxy_url: str | None,
        label: str,
        secrets: tuple[str, ...],
        client: httpx.AsyncClient,
    ) -> None:
        self.index = index
        self.proxy_url = proxy_url
        self.label = label
        self.secrets = secrets
        self.client = client
        self.in_flight = 0
        self.ok = 0
        self.rate_limited = 0
        self.blocked = 0
        self.errors = 0
        self.hosts: dict[str, _HostState] = {}

    def host_state(self, host: str) -> _HostState:
        state = self.hosts.get(host)
        if state is None:
            state = self.hosts[host] = _HostState()
        return state


class _Waiter:
    __slots__ = ("exclude", "priority_rank", "seq")

    def __init__(self, priority_rank: int, seq: int, exclude: frozenset[int]) -> None:
        self.priority_rank = priority_rank
        self.seq = seq
        self.exclude = exclude


class _HostQueue:
    """Priority-ordered queue of coroutines waiting for a paced slot on one host."""

    __slots__ = ("event", "waiters")

    def __init__(self) -> None:
        self.waiters: list[_Waiter] = []
        self.event = asyncio.Event()

    def add(self, waiter: _Waiter) -> bool:
        """Insert ``waiter`` in ``(priority_rank, seq)`` order.

        Returns ``True`` if it jumped ahead of at least one existing waiter.
        """
        key = (waiter.priority_rank, waiter.seq)
        position = len(self.waiters)
        for index, existing in enumerate(self.waiters):
            if key < (existing.priority_rank, existing.seq):
                position = index
                break
        self.waiters.insert(position, waiter)
        return position < len(self.waiters) - 1

    def remove(self, waiter: _Waiter) -> None:
        with contextlib.suppress(ValueError):
            self.waiters.remove(waiter)

    def waiters_before(self, waiter: _Waiter) -> list[_Waiter]:
        key = (waiter.priority_rank, waiter.seq)
        return [
            existing for existing in self.waiters if (existing.priority_rank, existing.seq) < key
        ]

    def notify(self) -> None:
        """Wake all current sleepers on this host and arm a fresh event for future waits."""
        old = self.event
        self.event = asyncio.Event()
        old.set()


class ProxyLease:
    """A leased egress slot for one request attempt, returned by ``ProxyPool.acquire()``.

    Use as an async context manager (``async with lease:``) so ``in_flight`` is always
    decremented when the attempt completes or is cancelled.
    """

    __slots__ = ("_host", "_pool", "_released", "_slot")

    def __init__(self, pool: ProxyPool, slot: _ProxySlot, host: str) -> None:
        self._pool = pool
        self._slot = slot
        self._host = host
        self._released = False

    @property
    def client(self) -> httpx.AsyncClient:
        """The slot's underlying ``httpx.AsyncClient``."""
        return self._slot.client

    @property
    def slot_index(self) -> int:
        """Zero-based index of this slot in the pool (for failover exclusion sets)."""
        return self._slot.index

    @property
    def label(self) -> str:
        """Masked label for this egress slot (never contains credentials)."""
        return self._slot.label

    def sanitize(self, text: str) -> str:
        """Scrub this slot's proxy credentials from ``text``."""
        return sanitize_proxy_text(text, self._slot.secrets)

    def record_ok(self) -> None:
        """Record a successful (``2xx``) response and reset this slot's failure streak."""
        self._pool._record_ok(self._slot, self._host)

    def record_rate_limited(self, *, retry_after: float | None = None) -> None:
        """Record a ``429`` response and place ``(slot, host)`` into cooldown."""
        self._pool._record_rate_limited(self._slot, self._host, retry_after=retry_after)

    def record_blocked(self) -> None:
        """Record a WAF HTML ``403`` response and place ``(slot, host)`` into cooldown."""
        self._pool._record_blocked(self._slot, self._host)

    def record_error(self) -> None:
        """Record a transport or ``5xx`` error and place ``(slot, host)`` into cooldown."""
        self._pool._record_error(self._slot, self._host)

    def release(self) -> None:
        """Decrement ``in_flight`` for this slot (idempotent)."""
        if not self._released:
            self._released = True
            self._slot.in_flight = max(0, self._slot.in_flight - 1)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.release()


class ProxyPool:
    """Reusable, lifecycle-managed pool of HTTP/HTTPS/SOCKS5 proxies with per-host pacing.

    Designed to be shared across many short-lived or concurrent ``TitleClient`` / ``Catalog`` /
    ``ApiClient`` instances (e.g. a single lifespan pool in a web application):

    - **Per-``(proxy, host)`` pacing:** each proxy slot keeps its own start-time pacer per
      target host, maintaining a safe per-IP request rate (default ``0.2s`` = 5 req/s per IP)
      while scaling aggregate throughput linearly with pool size.
    - **Earliest-available / least-loaded selection:** picks the healthy slot whose pacer is
      available earliest, breaking ties by lowest ``in_flight`` count so slow proxies don't
      stall fast ones.
    - **QoS priority:** ``"interactive"`` requests jump ahead of queued ``"bulk"`` requests
      without early pacer reservation starving interactive traffic.
    - **Per-``(proxy, host)`` cooldown & failover:** 429s, WAF HTML 403s, 5xx responses and
      transport errors cool down only the affected ``(proxy, host)`` pair with exponential
      backoff while healthy proxies keep serving.
    - **Credential masking & observability:** proxy ``user:pass`` never appears in ``repr()``,
      ``snapshot()``, logs or error messages.

    Example:
        ```python
        async with ProxyPool(
            proxies=[
                "http://user:pass@1.2.3.4:8080",
                "socks5://user:pass@5.6.7.8:1080",
            ],
            include_direct=False,
            request_delay=0.2,
        ) as pool:
            print(pool.snapshot())
        ```
    """

    def __init__(
        self,
        proxies: Sequence[str] = (),
        *,
        include_direct: bool = False,
        request_delay: float = DEFAULT_PROXY_REQUEST_DELAY,
        rate_limit_cooldown: float = DEFAULT_RATE_LIMIT_COOLDOWN,
        blocked_cooldown: float = DEFAULT_BLOCKED_COOLDOWN,
        error_cooldown: float = DEFAULT_ERROR_COOLDOWN,
        max_cooldown: float = DEFAULT_MAX_COOLDOWN,
        timeout: float = 30.0,
        limits: httpx.Limits | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        transport_factory: Callable[[str | None], httpx.AsyncBaseTransport] | None = None,
    ) -> None:
        """Initialize the proxy pool.

        Args:
            proxies: HTTP, HTTPS, or SOCKS5 proxy URLs (``http://``, ``https://``,
                ``socks5://``, ``socks5h://``), optionally with ``user:pass@`` credentials.
            include_direct: If ``True``, add a direct (no-proxy) egress slot to the pool
                alongside ``proxies``.
            request_delay: Default minimum delay, in seconds, between request starts on any
                single ``(proxy, host)`` pair.
            rate_limit_cooldown: Base cooldown, in seconds, after an HTTP 429 without a
                ``Retry-After`` header (doubled per consecutive failure, capped at
                ``max_cooldown``).
            blocked_cooldown: Base cooldown, in seconds, after a WAF HTML 403 response
                (doubled per consecutive failure, capped at ``max_cooldown``).
            error_cooldown: Base cooldown, in seconds, after a transport error or 5xx
                response (doubled per consecutive failure, capped at ``max_cooldown``).
            max_cooldown: Maximum cooldown duration, in seconds.
            timeout: Default per-request timeout, in seconds, for slot HTTP clients.
            limits: Connection pool limits applied to each slot's ``httpx.AsyncClient``.
            clock: Monotonic time source, in seconds. Overridable for tests.
            sleep: Async sleep function used for pacing waits. Overridable for tests.
            transport_factory: Optional callable ``(proxy_url_or_none) -> AsyncBaseTransport``
                used to build each slot's transport instead of live sockets (for tests).

        Raises:
            ValueError: If no slots are configured (empty ``proxies`` with
                ``include_direct=False``), any proxy URL is invalid, or any timing parameter
                is negative.
        """
        for name, value in (
            ("request_delay", request_delay),
            ("rate_limit_cooldown", rate_limit_cooldown),
            ("blocked_cooldown", blocked_cooldown),
            ("error_cooldown", error_cooldown),
            ("max_cooldown", max_cooldown),
        ):
            if value < 0:
                raise ValueError(f"{name} must be at least 0, got {value}.")

        entries: list[tuple[str | None, str, tuple[str, ...]]] = []
        for raw_url in proxies:
            label = mask_proxy_url(raw_url)
            entries.append((raw_url, label, _extract_secrets(raw_url)))
        if include_direct:
            entries.append((None, "direct", ()))
        if not entries:
            raise ValueError("ProxyPool requires at least one proxy or include_direct=True.")

        self._request_delay = request_delay
        self._rate_limit_cooldown = rate_limit_cooldown
        self._blocked_cooldown = blocked_cooldown
        self._error_cooldown = error_cooldown
        self._max_cooldown = max_cooldown
        self._clock = clock
        self._sleep = sleep
        self._closed = False
        self._seq = 0
        self._queues: dict[str, _HostQueue] = {}

        effective_limits = (
            limits
            if limits is not None
            else httpx.Limits(max_connections=100, max_keepalive_connections=20)
        )
        self._slots: list[_ProxySlot] = []
        for index, (proxy_url, label, secrets) in enumerate(entries):
            if transport_factory is not None:
                client = httpx.AsyncClient(
                    transport=transport_factory(proxy_url),
                    timeout=timeout,
                )
            else:
                client = httpx.AsyncClient(
                    proxy=proxy_url,
                    timeout=timeout,
                    limits=effective_limits,
                )
            self._slots.append(
                _ProxySlot(
                    index=index,
                    proxy_url=proxy_url,
                    label=label,
                    secrets=secrets,
                    client=client,
                )
            )

    def __len__(self) -> int:
        """Number of egress slots in the pool."""
        return len(self._slots)

    def __repr__(self) -> str:
        labels = [slot.label for slot in self._slots]
        return f"ProxyPool(slots={labels!r})"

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
        """Close every slot's underlying ``httpx.AsyncClient`` (idempotent)."""
        if self._closed:
            return
        self._closed = True
        for slot in self._slots:
            await slot.client.aclose()

    @property
    def request_delay(self) -> float:
        """Default per-``(proxy, host)`` pacing delay, in seconds."""
        return self._request_delay

    def snapshot(self, *, host: str | None = None) -> list[ProxySlotSnapshot]:
        """Return a credential-free status snapshot of every slot in the pool.

        Args:
            host: If given, filter each slot's ``cooldowns`` and ``healthy`` flag to that
                target host (matched case-insensitively). If ``None``, include every host
                currently in cooldown.
        """
        now = self._clock()
        host_filter = host.lower() if host is not None else None
        result: list[ProxySlotSnapshot] = []
        for slot in self._slots:
            cooldowns: dict[str, float] = {}
            for host_key, state in slot.hosts.items():
                if host_filter is not None and host_key != host_filter:
                    continue
                remaining = state.cooldown_until - now
                if remaining > 0:
                    cooldowns[host_key] = remaining
            result.append(
                ProxySlotSnapshot(
                    label=slot.label,
                    healthy=not cooldowns,
                    cooldowns=cooldowns,
                    in_flight=slot.in_flight,
                    ok=slot.ok,
                    rate_limited=slot.rate_limited,
                    blocked=slot.blocked,
                    errors=slot.errors,
                )
            )
        return result

    def min_cooldown_remaining(self, host: str) -> float | None:
        """Shortest remaining cooldown, in seconds, across cooled-down slots for ``host``.

        Returns ``None`` if at least one slot is healthy or no slot has an active cooldown.
        """
        now = self._clock()
        host_key = host.lower()
        remaining: list[float] = []
        for slot in self._slots:
            state = slot.hosts.get(host_key)
            if state is None or state.cooldown_until <= now:
                return None
            remaining.append(state.cooldown_until - now)
        return min(remaining) if remaining else None

    def dominant_cooldown_reason(self, host: str) -> CooldownReason | None:
        """Why slots for ``host`` are cooled down, when every slot is currently in cooldown."""
        now = self._clock()
        host_key = host.lower()
        reasons: list[CooldownReason] = []
        for slot in self._slots:
            state = slot.hosts.get(host_key)
            if state is None or state.cooldown_until <= now:
                return None
            if state.cooldown_reason is not None:
                reasons.append(state.cooldown_reason)
        if not reasons:
            return None
        if all(reason == "blocked" for reason in reasons):
            return "blocked"
        if "rate_limited" in reasons:
            return "rate_limited"
        return reasons[0]

    async def acquire(
        self,
        host: str,
        *,
        priority: Priority = "interactive",
        exclude: AbstractSet[int] = frozenset(),
        request_delay: float | None = None,
    ) -> ProxyLease | None:
        """Acquire the earliest-available healthy egress slot for ``host``.

        Slots are ordered by earliest next pacer availability, breaking ties by lowest
        ``in_flight`` count. ``"interactive"`` waiters are scheduled ahead of queued
        ``"bulk"`` waiters.

        Args:
            host: Target request host (e.g. ``"api.cdnlibs.org"``), matched
                case-insensitively.
            priority: ``"interactive"`` or ``"bulk"``.
            exclude: Slot indices already tried for the current request (skipped).
            request_delay: Per-request pacing delay override; ``None`` uses the pool's
                ``request_delay``.

        Returns:
            A ``ProxyLease`` (use with ``async with lease:``), or ``None`` if no healthy
            non-excluded slot is available for ``host``.

        Raises:
            RuntimeError: If the pool has already been closed.
            ValueError: If ``priority`` is invalid.
        """
        validate_priority(priority)
        if self._closed:
            raise RuntimeError("ProxyPool is closed.")

        host_key = host.lower()
        delay = self._request_delay if request_delay is None else request_delay
        queue = self._host_queue(host_key)
        self._seq += 1
        waiter = _Waiter(_PRIORITY_RANKS[priority], self._seq, frozenset(exclude))
        preempted_others = queue.add(waiter)
        if preempted_others:
            queue.notify()

        try:
            while True:
                now = self._clock()
                candidates = [
                    slot
                    for slot in self._slots
                    if slot.index not in waiter.exclude
                    and slot.host_state(host_key).cooldown_until <= now
                ]
                if not candidates:
                    return None

                best = min(
                    candidates,
                    key=lambda slot: (
                        max(now, slot.host_state(host_key).next_at or now),
                        slot.in_flight,
                        slot.index,
                    ),
                )
                blocked_by_earlier = any(
                    best.index not in earlier.exclude for earlier in queue.waiters_before(waiter)
                )
                if blocked_by_earlier:
                    await queue.event.wait()
                    continue

                state = best.host_state(host_key)
                target_at = state.next_at if state.next_at is not None else now
                wait_time = target_at - now
                if wait_time <= 0.0:
                    state.next_at = now + delay
                    best.in_flight += 1
                    return ProxyLease(self, best, host_key)

                current_event = queue.event

                async def _wait_delay(seconds: float = wait_time) -> None:
                    await self._sleep(seconds)

                sleep_task: asyncio.Task[None] = asyncio.create_task(_wait_delay())
                wake_task: asyncio.Task[bool] = asyncio.create_task(current_event.wait())
                try:
                    done, pending = await asyncio.wait(
                        {sleep_task, wake_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                except BaseException:
                    sleep_task.cancel()
                    wake_task.cancel()
                    await asyncio.gather(sleep_task, wake_task, return_exceptions=True)
                    raise

                if sleep_task in done and not sleep_task.cancelled():
                    sleep_task.result()
                    after_now = self._clock()
                    still_blocked = any(
                        best.index not in earlier.exclude
                        for earlier in queue.waiters_before(waiter)
                    )
                    if not still_blocked and state.cooldown_until <= after_now:
                        effective_now = max(after_now, target_at)
                        state.next_at = effective_now + delay
                        best.in_flight += 1
                        return ProxyLease(self, best, host_key)
        finally:
            queue.remove(waiter)
            queue.notify()

    def _host_queue(self, host_key: str) -> _HostQueue:
        queue = self._queues.get(host_key)
        if queue is None:
            queue = self._queues[host_key] = _HostQueue()
        return queue

    def _record_ok(self, slot: _ProxySlot, host_key: str) -> None:
        slot.ok += 1
        state = slot.host_state(host_key)
        state.failure_streak = 0

    def _record_rate_limited(
        self, slot: _ProxySlot, host_key: str, *, retry_after: float | None = None
    ) -> None:
        slot.rate_limited += 1
        state = slot.host_state(host_key)
        state.failure_streak += 1
        if retry_after is not None and retry_after > 0:
            duration = (
                min(retry_after, self._max_cooldown) if self._max_cooldown > 0 else retry_after
            )
        else:
            duration = self._backoff(self._rate_limit_cooldown, state.failure_streak)
        self._apply_cooldown(state, host_key, duration, "rate_limited")

    def _record_blocked(self, slot: _ProxySlot, host_key: str) -> None:
        slot.blocked += 1
        state = slot.host_state(host_key)
        state.failure_streak += 1
        duration = self._backoff(self._blocked_cooldown, state.failure_streak)
        self._apply_cooldown(state, host_key, duration, "blocked")

    def _record_error(self, slot: _ProxySlot, host_key: str) -> None:
        slot.errors += 1
        state = slot.host_state(host_key)
        state.failure_streak += 1
        duration = self._backoff(self._error_cooldown, state.failure_streak)
        self._apply_cooldown(state, host_key, duration, "error")

    def _backoff(self, base: float, streak: int) -> float:
        delay: float = min(base * (2 ** (streak - 1)), self._max_cooldown)
        return delay

    def _apply_cooldown(
        self, state: _HostState, host_key: str, duration: float, reason: CooldownReason
    ) -> None:
        now = self._clock()
        state.cooldown_until = max(state.cooldown_until, now + duration)
        state.cooldown_reason = reason
        queue = self._queues.get(host_key)
        if queue is not None:
            queue.notify()


def resolve_proxy_pool(
    *,
    proxy_pool: ProxyPool | None,
    proxies: Sequence[str] | None,
    request_delay: float | None = None,
    timeout: float = 30.0,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> tuple[ProxyPool | None, bool]:
    """Resolve ``proxy_pool`` / ``proxies`` constructor arguments into ``(pool, owned)``.

    Passing ``proxy_pool`` borrows an existing pool (``owned=False``); passing ``proxies``
    creates a temporary pool owned by the caller (``owned=True``). Passing both raises
    ``ValueError``.
    """
    if proxy_pool is not None and proxies is not None:
        raise ValueError("Pass at most one of proxy_pool or proxies, not both.")
    if proxy_pool is not None:
        return proxy_pool, False
    if proxies is not None:
        delay = DEFAULT_PROXY_REQUEST_DELAY if request_delay is None else request_delay
        return ProxyPool(proxies, request_delay=delay, timeout=timeout, sleep=sleep), True
    return None, False
