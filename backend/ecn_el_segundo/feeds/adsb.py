"""Live El Segundo / LAX ADS-B airspace Picogrid ECN integration (`opendata.adsb.fi`).

Polls real aircraft and helicopters within 12 nautical miles of El Segundo every
4 seconds (with automatic failover) and publishes each live aircraft as a typed
Picogrid `TRACK` entity with WGS84 position, barometric altitude, heading, and NED velocity.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime

import httpx
from picogrid_ecn_client import (
    Affiliation,
    DisplayMetadata,
    ECNClient,
    ECNConfig,
    Entity,
    EntityCategory,
    EntityMetadata,
    EntityStatus,
    Location,
    Velocity,
)
from picogrid_ecn_client.exceptions import ECNClientError

from ..contracts import (
    ADSB_INTEGRATION,
    EL_SEGUNDO_LAT,
    EL_SEGUNDO_LON,
    canonical_uuid,
)

ADSB_ENDPOINTS = (
    f"https://opendata.adsb.fi/api/v2/lat/{EL_SEGUNDO_LAT}/lon/{EL_SEGUNDO_LON}/dist/12",
    f"https://api.adsb.lol/v2/point/{EL_SEGUNDO_LAT}/{EL_SEGUNDO_LON}/12",
)
USER_AGENT = "ecn-el-segundo/0.2 (+https://github.com/SoumilRathi/ecn-el-segundo)"
KTS_TO_MPS = 0.514444
FT_TO_M = 0.3048

# Common helicopter ICAO type prefixes / ADS-B category A7 (rotorcraft)
_HELI_TYPES = frozenset(
    {"R22", "R44", "R66", "B06", "B206", "B407", "B412", "B429", "AS50", "AS55", "EC30", "EC35", "EC45", "H125", "H135", "H145", "S76", "S92", "UH60", "H60", "A109", "A139", "AW39", "MD52"}
)

ConfigFactory = Callable[[str], ECNConfig]


class LiveAirspaceECNFeed:
    """Streams real live aircraft & helicopters over El Segundo/LAX into Picogrid ECN."""

    def __init__(self, config_factory: ConfigFactory, *, poll_interval_s: float = 3.0) -> None:
        self._config_factory = config_factory
        self.poll_interval_s = poll_interval_s
        self._client: ECNClient | None = None
        self._http: httpx.AsyncClient | None = None
        self._poll_task: asyncio.Task[None] | None = None
        self.last_aircraft_count: int = 0

    async def start(self) -> None:
        self._http = httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=httpx.Timeout(8.0, connect=4.0),
        )
        self._client = ECNClient(self._config_factory(ADSB_INTEGRATION))
        await self._client.start()
        await self.poll_once()
        self._poll_task = asyncio.create_task(self._loop())

    async def close(self) -> None:
        if self._poll_task is not None:
            self._poll_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._poll_task
            self._poll_task = None

        if self._client is not None:
            with suppress(ECNClientError):
                await self._client.close()
            self._client = None

        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def poll_once(self) -> int:
        """Fetch live aircraft from ADS-B endpoints (with failover) and publish TRACK entities."""

        assert self._http is not None and self._client is not None
        aircraft: list[dict] = []
        for url in ADSB_ENDPOINTS:
            try:
                resp = await self._http.get(url)
                if resp.status_code != 200:
                    continue
                body = resp.json()
                raw_list = body.get("aircraft") or body.get("ac") or []
                if isinstance(raw_list, list) and raw_list:
                    aircraft = raw_list
                    break
            except (httpx.HTTPError, ValueError):
                continue
        if not aircraft:
            return 0

        ts = datetime.now(UTC)
        count = 0
        for ac in aircraft:
            lat = ac.get("lat")
            lon = ac.get("lon")
            hex_code = str(ac.get("hex", "")).strip().lower()
            if lat is None or lon is None or not hex_code:
                continue

            callsign = str(ac.get("flight") or "").strip() or hex_code.upper()
            ac_type = str(ac.get("t") or "").strip().upper()
            category = str(ac.get("category") or "").strip().upper()
            reg = str(ac.get("r") or "").strip()
            desc = str(ac.get("desc") or "").strip()

            raw_alt = ac.get("alt_baro")
            on_ground = raw_alt == "ground"
            alt_ft = 0.0 if on_ground else float(raw_alt) if isinstance(raw_alt, (int, float)) else 0.0
            alt_m = alt_ft * FT_TO_M

            gs_kts = float(ac["gs"]) if isinstance(ac.get("gs"), (int, float)) else 0.0
            gs_mps = gs_kts * KTS_TO_MPS
            heading = float(ac["track"]) % 360.0 if isinstance(ac.get("track"), (int, float)) else 0.0
            baro_rate = float(ac["baro_rate"]) if isinstance(ac.get("baro_rate"), (int, float)) else 0.0
            squawk = str(ac.get("squawk") or "").strip()

            is_heli = category == "A7" or ac_type in _HELI_TYPES or "HELI" in desc.upper()
            vn = gs_mps * math.cos(math.radians(heading))
            ve = gs_mps * math.sin(math.radians(heading))
            vd = -(baro_rate * FT_TO_M / 60.0)

            entity = Entity(
                id=canonical_uuid("aircraft", hex_code),
                category=EntityCategory.TRACK,
                integration=ADSB_INTEGRATION,
                recorded_at=ts,
                type="aircraft.rotorcraft" if is_heli else "aircraft.fixed-wing",
                fingerprint=hex_code,
                name=callsign,
                status=EntityStatus.ACTIVE,
                affiliation=Affiliation.NEUTRAL,
                metadata=EntityMetadata(
                    display=DisplayMetadata(
                        label=callsign,
                        symbol="helicopter" if is_heli else "aircraft",
                        color="#fbbf24" if is_heli else "#e4e4e7",
                    ),
                    properties={
                        "hex": hex_code,
                        "callsign": callsign,
                        "registration": reg,
                        "aircraft_type": ac_type,
                        "description": desc,
                        "adsb_category": category,
                        "is_helicopter": is_heli,
                        "on_ground": on_ground,
                        "altitude_ft": round(alt_ft),
                        "ground_speed_kts": round(gs_kts),
                        "heading_deg": round(heading, 1),
                        "vertical_rate_fpm": round(baro_rate),
                        "squawk": squawk,
                    },
                ),
                position=Location(
                    latitude=float(lat),
                    longitude=float(lon),
                    altitude=round(alt_m, 1),
                    bearing=heading,
                    velocity=Velocity(north=round(vn, 2), east=round(ve, 2), down=round(vd, 2)),
                    recorded_at=ts,
                    source=ADSB_INTEGRATION,
                ),
            )
            await self._client.entities.publish(entity)
            count += 1

        self.last_aircraft_count = count
        return count

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.poll_interval_s)
            with suppress(Exception):
                await self.poll_once()
