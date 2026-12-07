"""Healthy-origin TLS-verified HLS client & proxy for Caltrans Wowza (`wzmedia.dot.ca.gov`).

Caltrans's public DNS for `wzmedia.dot.ca.gov` frequently rotates across multiple IPv4 A-records
where some edge nodes drop TCP SYNs, causing browsers to stall 30-60s before timing out.
This module probes all A-records on startup (and refreshes on failure), pins the fastest
responsive origin IP while preserving full TLS SNI + certificate verification for
`wzmedia.dot.ca.gov`, and maintains a warm HTTP keep-alive pool for both probing and streaming.
"""

from __future__ import annotations

import asyncio
import socket
import time
from contextlib import suppress

import httpcore
import httpx

CALTRANS_HLS_HOST = "wzmedia.dot.ca.gov"
CALTRANS_HLS_PREFIX = f"https://{CALTRANS_HLS_HOST}/"


class _PinHostBackend(httpcore._backends.anyio.AnyIOBackend):
    """Routes TCP connections for pinned hosts to a verified healthy IP while keeping TLS SNI."""

    def __init__(self, overrides: dict[str, str]) -> None:
        super().__init__()
        self._overrides = overrides

    async def connect_tcp(self, host: str, port: int, **kwargs):  # type: ignore[override]
        target = self._overrides.get(host, host)
        return await super().connect_tcp(target, port, **kwargs)


async def resolve_fastest_healthy_ip(host: str, port: int = 443, timeout: float = 1.6) -> str | None:
    """Probe all IPv4 A-records concurrently and return the fastest TCP-reachable IP."""

    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo, host, port, socket.AF_INET, socket.SOCK_STREAM
        )
    except OSError:
        return None
    ips = list(dict.fromkeys(str(info[4][0]) for info in infos))
    if not ips:
        return None

    async def _probe(ip: str) -> tuple[float, str] | None:
        t0 = time.perf_counter()
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(ip, port), timeout=timeout
            )
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
            return (time.perf_counter() - t0, ip)
        except (OSError, TimeoutError):
            return None

    healthy = [r for r in await asyncio.gather(*(_probe(ip) for ip in ips)) if r is not None]
    if not healthy:
        return None
    healthy.sort(key=lambda item: item[0])
    return healthy[0][1]


def to_proxy_hls_url(raw_hls_url: str) -> str:
    """Convert `https://wzmedia.dot.ca.gov/D7/...` to `/api/hls/D7/...` for browser playback."""

    if raw_hls_url.startswith(CALTRANS_HLS_PREFIX):
        return "/api/hls/" + raw_hls_url[len(CALTRANS_HLS_PREFIX) :]
    return raw_hls_url


class HealthyOriginHLSClient:
    """Shared keep-alive httpx client pinned to the fastest healthy Caltrans HLS edge IP."""

    def __init__(self, user_agent: str = "ecn-el-segundo/0.2 (+https://github.com/SoumilRathi/ecn-el-segundo)") -> None:
        self._user_agent = user_agent
        self._overrides: dict[str, str] = {}
        self._client: httpx.AsyncClient | None = None
        self._refresh_lock = asyncio.Lock()
        self.healthy_ip: str | None = None
        # Tiny short-TTL RAM cache + in-flight deduplication for hover-prefetch
        self._cache: dict[str, tuple[float, bytes, str]] = {}
        self._inflight: dict[str, asyncio.Task[tuple[bytes, str] | None]] = {}
        self._prefetch_tasks: set[asyncio.Task[None]] = set()

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("HealthyOriginHLSClient not started")
        return self._client

    async def start(self) -> None:
        await self.refresh_origin()
        transport = httpx.AsyncHTTPTransport(
            limits=httpx.Limits(max_connections=40, max_keepalive_connections=20)
        )
        transport._pool._network_backend = _PinHostBackend(self._overrides)
        self._client = httpx.AsyncClient(
            transport=transport,
            headers={"User-Agent": self._user_agent},
            timeout=httpx.Timeout(12.0, connect=3.0),
            follow_redirects=True,
        )

    async def close(self) -> None:
        for t in list(self._prefetch_tasks):
            t.cancel()
        self._prefetch_tasks.clear()
        for t in list(self._inflight.values()):
            t.cancel()
        self._inflight.clear()
        self._cache.clear()
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def refresh_origin(self) -> str | None:
        async with self._refresh_lock:
            ip = await resolve_fastest_healthy_ip(CALTRANS_HLS_HOST)
            if ip:
                self._overrides[CALTRANS_HLS_HOST] = ip
                self.healthy_ip = ip
            return ip

    @staticmethod
    def _ttl_for_path(hls_path: str) -> float:
        if hls_path.endswith("playlist.m3u8"):
            return 30.0
        if hls_path.endswith(".m3u8"):
            return 3.0
        return 18.0

    def _evict_expired(self) -> None:
        now = time.monotonic()
        expired = [k for k, (exp, _, _) in self._cache.items() if exp <= now]
        for k in expired:
            self._cache.pop(k, None)
        # Keep memory bounded (~24 cached playlists/segments max)
        while len(self._cache) > 24:
            oldest_key = min(self._cache, key=lambda k: self._cache[k][0])
            self._cache.pop(oldest_key, None)

    async def fetch_hls(self, hls_path: str) -> tuple[bytes, str] | None:
        """Fetch HLS playlist or `.ts` segment via RAM cache + shared in-flight request."""

        now = time.monotonic()
        cached = self._cache.get(hls_path)
        if cached is not None and cached[0] > now:
            return cached[1], cached[2]

        existing = self._inflight.get(hls_path)
        if existing is not None:
            return await asyncio.shield(existing)

        async def _download() -> tuple[bytes, str] | None:
            upstream_url = CALTRANS_HLS_PREFIX + hls_path
            timeout = 6.0 if hls_path.endswith(".m3u8") else 14.0
            for attempt in range(2):
                try:
                    resp = await self.client.get(upstream_url, timeout=timeout)
                    if resp.status_code != 200:
                        return None
                    media_type = (
                        "application/vnd.apple.mpegurl"
                        if hls_path.endswith(".m3u8")
                        else (
                            resp.headers.get("content-type")
                            or ("video/mp2t" if hls_path.endswith(".ts") else "application/octet-stream")
                        )
                    )
                    self._evict_expired()
                    self._cache[hls_path] = (
                        time.monotonic() + self._ttl_for_path(hls_path),
                        resp.content,
                        media_type,
                    )
                    return resp.content, media_type
                except httpx.HTTPError:
                    if attempt == 0:
                        await self.refresh_origin()
                        continue
                    return None
            return None

        task = asyncio.create_task(_download())
        self._inflight[hls_path] = task
        try:
            return await asyncio.shield(task)
        finally:
            self._inflight.pop(hls_path, None)

    def schedule_prefetch(self, raw_hls_url: str) -> None:
        """Pre-warm master playlist, chunklist, and latest `.ts` segment on hover."""

        if not raw_hls_url.startswith(CALTRANS_HLS_PREFIX):
            return
        master_path = raw_hls_url[len(CALTRANS_HLS_PREFIX) :]
        base_dir = master_path.rsplit("/", 1)[0]

        async def _run() -> None:
            with suppress(Exception):
                m_res = await self.fetch_hls(master_path)
                if not m_res:
                    return
                master_txt = m_res[0].decode("utf-8", errors="ignore")
                subs = [
                    ln.strip()
                    for ln in master_txt.splitlines()
                    if ln.strip() and not ln.startswith("#")
                ]
                if not subs:
                    return
                sub_path = subs[0] if subs[0].startswith("D7/") else f"{base_dir}/{subs[0]}"
                c_res = await self.fetch_hls(sub_path)
                if not c_res:
                    return
                chunk_txt = c_res[0].decode("utf-8", errors="ignore")
                segs = [
                    ln.strip()
                    for ln in chunk_txt.splitlines()
                    if ln.strip() and not ln.startswith("#")
                ]
                if not segs:
                    return
                # Pre-warm the latest segment (matches hls.js liveSyncDurationCount=1)
                latest_seg = segs[-1]
                seg_path = latest_seg if latest_seg.startswith("D7/") else f"{base_dir}/{latest_seg}"
                await self.fetch_hls(seg_path)

        task = asyncio.create_task(_run())
        self._prefetch_tasks.add(task)
        task.add_done_callback(self._prefetch_tasks.discard)
