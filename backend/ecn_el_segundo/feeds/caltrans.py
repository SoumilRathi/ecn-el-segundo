"""Live Caltrans District 7 street & highway CCTV + lane-closure Picogrid ECN integrations.

Pulls real public Caltrans cameras surrounding El Segundo, CA (PCH / SR-1 surface-street
intersections, I-105, and I-405), probes each camera's live HLS `.m3u8` stream, publishes
real `SENSOR` and `ALERT` entities onto Picogrid's ECN, and registers a typed
`inspect_camera` task handler on every camera UUID.
"""

from __future__ import annotations

import asyncio
import base64
import re
import shutil
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlencode
from uuid import UUID, uuid4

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
    TaskRegistration,
    TaskRequestContext,
)
from picogrid_ecn_client.exceptions import ECNClientError

from ..calibration import CameraCalibrator, StoredCalibration
from ..contracts import (
    CCTV_INTEGRATION,
    EL_SEGUNDO_LAT,
    EL_SEGUNDO_LON,
    INCIDENTS_INTEGRATION,
    INSPECT_CAMERA_COMMAND,
    MAX_TASK_IMAGE_BYTES,
    InspectCameraRequest,
    InspectCameraResult,
    canonical_uuid,
    haversine_km,
)

CALTRANS_CCTV_URL = "https://cwwp2.dot.ca.gov/data/d7/cctv/cctvStatusD07.json"
CALOES_CCTV_FALLBACK_URL = (
    "https://services.arcgis.com/BLN4oKB0N1YSgvY8/arcgis/rest/services/"
    "CalOES_California_Webcams/FeatureServer/0/query"
)
CALTRANS_CLOSURES_URL = "https://cwwp2.dot.ca.gov/data/d7/cc/ccStatusD07.json"
USER_AGENT = "ecn-el-segundo/0.2 (+https://github.com/SoumilRathi/ecn-el-segundo)"

ConfigFactory = Callable[[str], ECNConfig]
_RES_RE = re.compile(r"RESOLUTION=(\d+x\d+)")
_CCTV_NUM_RE = re.compile(r"^(\S+)\s*:\s*\((\d+)\)\s*(.+)$")


@dataclass
class LiveCamera:
    camera_id: str
    entity_id: UUID
    name: str
    short_name: str
    route: str
    direction: str
    lat: float
    lon: float
    distance_km: float
    hls_url: str
    snapshot_url: str
    hls_live: bool = False
    resolution: str = ""
    in_service: bool = True
    bearing_deg: float | None = None
    fov_deg: float = 50.0
    calibrated: bool = False
    calibration_confidence: str = ""
    calibration_notes: str = ""


def _clean_camera_name(raw: str, route: str) -> tuple[str, str]:
    """Return `(display_name, short_map_label)` from raw Caltrans location string."""

    cleaned = re.sub(r"^\S+\s*:\s*\(\d+\)\s*", "", raw).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if cleaned.isupper():
        cleaned = cleaned.title()
    replacements = [
        (r"\b[Ss]/[Oo]\b", "South of"),
        (r"\b[Nn]/[Oo]\b", "North of"),
        (r"\b[Ee]/[Oo]\b", "East of"),
        (r"\b[Ww]/[Oo]\b", "West of"),
        (r"\bNb\b", "NB"),
        (r"\bSb\b", "SB"),
        (r"\bEb\b", "EB"),
        (r"\bWb\b", "WB"),
        (r"\bHwy\b", "Hwy"),
        (r"\bBlvd\b", "Blvd"),
        (r"\bPrarie\b", "Prairie"),
        (r"\bHawthorn\b", "Hawthorne"),
    ]
    for pat, rep in replacements:
        cleaned = re.sub(pat, rep, cleaned)

    full = f"PCH & {cleaned}" if route == "SR-1" else (f"{route} · {cleaned}" if cleaned else raw)

    # Concise map label: strip directional/ramp filler like "South of", "EB", "On-Ramp", "Off-Ramp"
    short = re.sub(r"^(?:North|South|East|West)\s+of\s+", "", cleaned, flags=re.IGNORECASE)
    short = re.sub(r"^(?:NB|SB|EB|WB)\s+", "", short)
    short = re.sub(r"\s+(?:On-Ramp|Off-Ramp|Connector|IC|Jct)\b.*$", "", short, flags=re.IGNORECASE)
    short = short.split("/")[0].strip()
    if len(short) > 20:
        short = short[:19].rstrip() + "…"
    return full, (short or cleaned or route)


class CaltransECNFeed:
    """Publishes verified live LA / El Segundo Caltrans HD cameras & incidents via Picogrid ECN."""

    def __init__(
        self,
        config_factory: ConfigFactory,
        *,
        calibrator: CameraCalibrator | None = None,
        http_client: httpx.AsyncClient | None = None,
        refresh_origin: Callable[[], Awaitable[object]] | None = None,
        auto_calibrate: bool = False,
        core_radius_km: float = 12.0,
        expanded_radius_km: float = 28.0,
        max_cameras: int = 40,
    ) -> None:
        self._config_factory = config_factory
        self._calibrator = calibrator
        self._shared_http = http_client
        self._refresh_origin = refresh_origin
        self._auto_calibrate = auto_calibrate
        self.core_radius_km = core_radius_km
        self.expanded_radius_km = expanded_radius_km
        self.max_cameras = max_cameras

        self.cameras: dict[str, LiveCamera] = {}
        self.cameras_by_uuid: dict[UUID, LiveCamera] = {}
        self.captures: dict[str, bytes] = {}
        self._snap_cache: dict[str, tuple[float, bytes]] = {}
        self._cwwp2_down_until: float = 0.0
        self._ffmpeg_sem = asyncio.Semaphore(4)
        self._deferred_candidates: list[LiveCamera] = []

        self._cctv_client: ECNClient | None = None
        self._incidents_client: ECNClient | None = None
        self._registrations: list[TaskRegistration] = []
        self._http: httpx.AsyncClient | None = None
        self._refresh_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._shared_http is not None:
            self._http = self._shared_http
        else:
            self._http = httpx.AsyncClient(
                headers={"User-Agent": USER_AGENT},
                timeout=httpx.Timeout(10.0, connect=5.0),
                follow_redirects=True,
            )
        self._cctv_client = ECNClient(self._config_factory(CCTV_INTEGRATION))
        await self._cctv_client.start()

        self._incidents_client = ECNClient(self._config_factory(INCIDENTS_INTEGRATION))
        await self._incidents_client.start()

        await self._discover_and_publish_cameras()
        self._refresh_task = asyncio.create_task(self._periodic_refresh())

    async def close(self) -> None:
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._refresh_task
            self._refresh_task = None

        if self._cctv_client is not None:
            for reg in self._registrations:
                with suppress(ECNClientError):
                    await self._cctv_client.tasks.unregister(reg)
            self._registrations.clear()
            with suppress(ECNClientError):
                await self._cctv_client.close()
            self._cctv_client = None

        if self._incidents_client is not None:
            with suppress(ECNClientError):
                await self._incidents_client.close()
            self._incidents_client = None

        if self._http is not None:
            if self._shared_http is None:
                await self._http.aclose()
            self._http = None

    async def _extract_frame_from_hls(self, cam: LiveCamera) -> bytes | None:
        """Fallback: grab a real live JPEG frame from the camera's live HLS stream via ffmpeg."""

        if not cam.hls_url or self._http is None or not shutil.which("ffmpeg"):
            return None
        async with self._ffmpeg_sem:
            try:
                r1 = await self._http.get(cam.hls_url, timeout=4.0)
                if r1.status_code != 200 or "#EXTM3U" not in r1.text:
                    return None
                subs = [ln.strip() for ln in r1.text.splitlines() if ln.strip() and not ln.startswith("#")]
                if not subs:
                    return None
                base = cam.hls_url.rsplit("/", 1)[0]
                sub_url = subs[0] if subs[0].startswith("http") else f"{base}/{subs[0]}"
                r2 = await self._http.get(sub_url, timeout=4.0)
                if r2.status_code != 200:
                    return None
                segs = [ln.strip() for ln in r2.text.splitlines() if ln.strip() and not ln.startswith("#")]
                if not segs:
                    return None
                seg_url = segs[-1] if segs[-1].startswith("http") else f"{base}/{segs[-1]}"
                r3 = await self._http.get(seg_url, timeout=8.0)
                if r3.status_code != 200 or len(r3.content) < 4096:
                    return None
                proc = await asyncio.create_subprocess_exec(
                    "ffmpeg",
                    "-loglevel",
                    "error",
                    "-i",
                    "pipe:0",
                    "-frames:v",
                    "1",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "mjpeg",
                    "-q:v",
                    "5",
                    "pipe:1",
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                out, _ = await asyncio.wait_for(proc.communicate(r3.content), timeout=5.0)
                if out and out.startswith(b"\xff\xd8"):
                    return out
            except (httpx.HTTPError, OSError, TimeoutError):
                return None
        return None

    async def fetch_live_snapshot(self, camera_id: str) -> bytes | None:
        """Fetch a live JPEG frame from Caltrans (falling back to live HLS frame extraction)."""

        cam = self.cameras.get(camera_id)
        if cam is None or self._http is None:
            return None

        now = time.monotonic()
        cached = self._snap_cache.get(camera_id)
        if cached is not None and cached[0] > now:
            return cached[1]

        if cam.snapshot_url and now >= self._cwwp2_down_until:
            try:
                resp = await self._http.get(
                    cam.snapshot_url,
                    params={"_": str(int(datetime.now(UTC).timestamp()))},
                    timeout=2.5,
                )
                if resp.status_code == 200 and resp.content.startswith(b"\xff\xd8"):
                    self._snap_cache[camera_id] = (now + 12.0, resp.content)
                    return resp.content
            except httpx.HTTPError:
                # Circuit-break cwwp2 static snapshots briefly so thumbnails fail over cleanly
                self._cwwp2_down_until = now + 60.0

        frame = await self._extract_frame_from_hls(cam)
        if frame:
            self._snap_cache[camera_id] = (now + 45.0, frame)
            return frame
        return None

    async def _probe_hls(self, cam: LiveCamera, sem: asyncio.Semaphore | None = None) -> None:
        if not cam.hls_url or self._http is None:
            cam.hls_live = False
            return

        async def _check() -> None:
            assert self._http is not None
            try:
                resp = await self._http.get(cam.hls_url, timeout=2.5)
                if resp.status_code != 200 or "#EXTM3U" not in resp.text:
                    cam.hls_live = False
                    return
                m = _RES_RE.search(resp.text)
                if m:
                    cam.resolution = m.group(1)

                # Verify that the media chunklist actually serves live video segments
                lines = [
                    ln.strip()
                    for ln in resp.text.splitlines()
                    if ln.strip() and not ln.startswith("#")
                ]
                if not lines:
                    cam.hls_live = "#EXTINF" in resp.text
                    return
                sub_url = lines[0]
                if not sub_url.startswith("http"):
                    sub_url = cam.hls_url.rsplit("/", 1)[0] + "/" + sub_url
                sub_resp = await self._http.get(sub_url, timeout=2.5)
                cam.hls_live = sub_resp.status_code == 200 and "#EXTINF" in sub_resp.text
            except httpx.HTTPError:
                cam.hls_live = False

        if sem is not None:
            async with sem:
                await _check()
        else:
            await _check()

    def _apply_calibration(self, cam: LiveCamera, cal: StoredCalibration) -> None:
        cam.bearing_deg = cal.bearing_deg
        cam.fov_deg = cal.fov_deg
        cam.calibrated = True
        cam.calibration_confidence = cal.confidence
        cam.calibration_notes = cal.landmarks_matched

    async def recalibrate_camera(self, camera_id: str, *, force: bool = True) -> StoredCalibration | None:
        cam = self.cameras.get(camera_id)
        if cam is None or self._calibrator is None or self._http is None:
            return None
        frame = await self.fetch_live_snapshot(camera_id)
        if not frame:
            return None
        cal = await self._calibrator.calibrate_camera(
            camera_id=cam.camera_id,
            name=cam.name,
            route=cam.route,
            lat=cam.lat,
            lon=cam.lon,
            frame_bytes=frame,
            http=self._http,
            force=force,
        )
        if cal is not None:
            self._apply_calibration(cam, cal)
            await self._publish_camera_entity(cam)
        return cal

    async def _calibrate_uncalibrated_cameras(self) -> None:
        if self._calibrator is None or not self._calibrator.enabled or self._http is None:
            return

        sem = asyncio.Semaphore(4)

        async def _one(cam: LiveCamera) -> None:
            if cam.calibrated:
                return
            async with sem:
                for attempt in range(2):
                    with suppress(httpx.HTTPError, ValueError, RuntimeError, OSError):
                        cal = await self.recalibrate_camera(cam.camera_id, force=False)
                        if cal is not None:
                            return
                    if attempt == 0:
                        await asyncio.sleep(2.0)

        await asyncio.gather(*(_one(c) for c in list(self.cameras.values())))

    async def _register_and_publish_camera(self, cam: LiveCamera) -> None:
        assert self._cctv_client is not None
        if cam.camera_id in self.cameras:
            return
        if self._calibrator is not None:
            cached = self._calibrator.get(cam.camera_id, name=cam.name)
            if cached is not None:
                self._apply_calibration(cam, cached)
        self.cameras[cam.camera_id] = cam
        self.cameras_by_uuid[cam.entity_id] = cam
        await self._publish_camera_entity(cam)

        reg = await self._cctv_client.tasks.register(
            entity_id=cam.entity_id,
            command=INSPECT_CAMERA_COMMAND,
            request_model=InspectCameraRequest,
            result_model=InspectCameraResult,
            handler=self._handle_inspect_camera,
        )
        self._registrations.append(reg)

    async def _load_candidate_cameras(self) -> list[LiveCamera]:
        """Load LA basin Caltrans cameras from cwwp2.dot.ca.gov, falling back to CalOES ArcGIS."""

        assert self._http is not None
        candidates: list[LiveCamera] = []

        # Primary: live Caltrans District 7 CWWP2 JSON
        try:
            resp = await self._http.get(CALTRANS_CCTV_URL, timeout=10.0)
            resp.raise_for_status()
            payload = resp.json()
            for item in payload.get("data", []):
                c = item.get("cctv", {})
                if c.get("inService") != "true":
                    continue
                loc = c.get("location", {})
                img = c.get("imageData", {})
                snap = str((img.get("static") or {}).get("currentImageURL") or "").strip()
                hls = str(img.get("streamingVideoURL") or "").strip()
                if not snap or not hls:
                    continue
                try:
                    lat = float(loc["latitude"])
                    lon = float(loc["longitude"])
                except (KeyError, TypeError, ValueError):
                    continue
                dist = haversine_km(EL_SEGUNDO_LAT, EL_SEGUNDO_LON, lat, lon)
                if dist > self.expanded_radius_km:
                    continue
                idx = str(c.get("index", "")).strip()
                if not idx:
                    continue
                cam_id = f"d7-{idx}"
                route = str(loc.get("route", "")).strip()
                raw_name = str(loc.get("locationName", f"Camera {idx}")).strip()
                direction = str(loc.get("direction", "")).strip()
                full_name, short_name = _clean_camera_name(raw_name, route)
                candidates.append(
                    LiveCamera(
                        camera_id=cam_id,
                        entity_id=canonical_uuid("caltrans-camera", cam_id),
                        name=full_name,
                        short_name=short_name,
                        route=route,
                        direction=direction,
                        lat=lat,
                        lon=lon,
                        distance_km=round(dist, 2),
                        hls_url=hls,
                        snapshot_url=snap,
                        in_service=True,
                    )
                )
            if candidates:
                if self._calibrator is not None:
                    self._calibrator.save_catalog(
                        [
                            {
                                "camera_id": cam.camera_id,
                                "name": cam.name,
                                "short_name": cam.short_name,
                                "route": cam.route,
                                "direction": cam.direction,
                                "lat": cam.lat,
                                "lon": cam.lon,
                                "distance_km": cam.distance_km,
                                "hls_url": cam.hls_url,
                                "snapshot_url": cam.snapshot_url,
                            }
                            for cam in candidates
                        ]
                    )
                return candidates
        except (httpx.HTTPError, ValueError):
            self._cwwp2_down_until = time.monotonic() + 60.0

        # Secondary fallback: persistent local SQLite catalog from prior live cwwp2 fetch
        if self._calibrator is not None:
            cached_rows = self._calibrator.load_catalog()
            if cached_rows:
                return [
                    LiveCamera(
                        camera_id=r["camera_id"],
                        entity_id=canonical_uuid("caltrans-camera", r["camera_id"]),
                        name=r["name"],
                        short_name=r["short_name"],
                        route=r["route"],
                        direction=r["direction"],
                        lat=float(r["lat"]),
                        lon=float(r["lon"]),
                        distance_km=float(r["distance_km"]),
                        hls_url=r["hls_url"],
                        snapshot_url=r["snapshot_url"],
                        in_service=True,
                    )
                    for r in cached_rows
                ]

        # Tertiary fallback: official CalOES ArcGIS mirror (still streams live video from wzmedia.dot.ca.gov)
        try:
            qs = urlencode(
                {
                    "where": (
                        "Source='CalTrans' AND Latitude > 33.65 AND Latitude < 34.20 "
                        "AND Longitude > -118.65 AND Longitude < -118.10"
                    ),
                    "outFields": "Location,Webcam_URL,Latitude,Longitude,View_Direction",
                    "f": "json",
                    "resultRecordCount": "1000",
                }
            )
            resp = await self._http.get(f"{CALOES_CCTV_FALLBACK_URL}?{qs}", timeout=8.0)
            resp.raise_for_status()
            feats = resp.json().get("features", [])
        except (httpx.HTTPError, ValueError):
            return []

        seen_nums: set[str] = set()
        for feat in feats:
            attr = feat.get("attributes") or {}
            raw_loc = str(attr.get("Location") or "").strip()
            m = _CCTV_NUM_RE.match(raw_loc)
            if not m:
                continue
            route, num, _rest = m.groups()
            if num in seen_nums:
                continue
            seen_nums.add(num)
            try:
                lat = float(attr["Latitude"])
                lon = float(attr["Longitude"])
            except (KeyError, TypeError, ValueError):
                continue
            dist = haversine_km(EL_SEGUNDO_LAT, EL_SEGUNDO_LON, lat, lon)
            if dist > self.expanded_radius_km:
                continue
            cam_id = f"d7-{num}"
            direction = str(attr.get("View_Direction") or "").strip()
            snap = str(attr.get("Webcam_URL") or "").strip()
            hls = f"https://wzmedia.dot.ca.gov/D7/CCTV-{num}.stream/playlist.m3u8"
            full_name, short_name = _clean_camera_name(raw_loc, route)
            candidates.append(
                LiveCamera(
                    camera_id=cam_id,
                    entity_id=canonical_uuid("caltrans-camera", cam_id),
                    name=full_name,
                    short_name=short_name,
                    route=route,
                    direction=direction,
                    lat=lat,
                    lon=lon,
                    distance_km=round(dist, 2),
                    hls_url=hls,
                    snapshot_url=snap,
                    in_service=True,
                )
            )
        return candidates

    async def _discover_and_publish_cameras(self) -> None:
        assert self._http is not None and self._cctv_client is not None
        candidates = await self._load_candidate_cameras()
        # With saved calibrations and auto-calibration off, show only calibrated cameras, so
        # a stream that is down at boot leaves a gap instead of a camera with no bearing.
        calibrator = self._calibrator
        if (
            calibrator is not None
            and not self._auto_calibrate
            and calibrator.stats()["total"] > 0
        ):
            candidates = [c for c in candidates if calibrator.get(c.camera_id, name=c.name)]
        if not candidates:
            return

        candidates.sort(key=lambda x: x.distance_km)

        # Phase 1 (fast boot): probe closest 36 candidates concurrently (always >= 12 live cams)
        core_pool = candidates[:36]

        sem = asyncio.Semaphore(12)
        await asyncio.gather(*(self._probe_hls(c, sem) for c in core_pool))

        live_core = [c for c in core_pool if c.hls_live]
        selected: list[LiveCamera] = []
        for cam in live_core:
            too_close = any(
                haversine_km(cam.lat, cam.lon, other.lat, other.lon) < 0.25
                for other in selected
            )
            if too_close:
                continue
            selected.append(cam)
            if len(selected) >= 16:
                break

        if not selected:
            selected = core_pool[: min(6, len(core_pool))]

        # Everything not shown at boot, including core cameras past the boot cap, gets a
        # second chance in the background expansion.
        selected_ids = {c.camera_id for c in selected}
        self._deferred_candidates = [c for c in candidates if c.camera_id not in selected_ids][:120]

        for cam in selected:
            await self._register_and_publish_camera(cam)

    async def _expand_wider_la_cameras(self) -> None:
        """Phase 2 (non-blocking): stream additional live LA basin HD cameras after boot."""

        if not self._deferred_candidates or len(self.cameras) >= self.max_cameras:
            return
        batch = self._deferred_candidates
        self._deferred_candidates = []

        sem = asyncio.Semaphore(24)
        await asyncio.gather(*(self._probe_hls(c, sem) for c in batch))

        for cam in batch:
            if not cam.hls_live:
                continue
            if len(self.cameras) >= self.max_cameras:
                break
            min_spacing = 0.55 if cam.distance_km > 8.0 else 0.28
            too_close = any(
                haversine_km(cam.lat, cam.lon, other.lat, other.lon) < min_spacing
                for other in self.cameras.values()
            )
            if too_close:
                continue
            await self._register_and_publish_camera(cam)

    async def _publish_camera_entity(self, cam: LiveCamera) -> None:
        assert self._cctv_client is not None
        ts = datetime.now(UTC)
        entity = Entity(
            id=cam.entity_id,
            category=EntityCategory.SENSOR,
            integration=CCTV_INTEGRATION,
            recorded_at=ts,
            type="street-camera" if cam.route == "SR-1" else "highway-camera",
            name=cam.name,
            status=EntityStatus.ACTIVE if cam.in_service else EntityStatus.INACTIVE,
            affiliation=Affiliation.NEUTRAL,
            metadata=EntityMetadata(
                display=DisplayMetadata(
                    label=cam.short_name,
                    symbol="camera",
                    color="#7dd3fc" if cam.hls_live else "#71717a",
                ),
                properties={
                    "camera_id": cam.camera_id,
                    "short_name": cam.short_name,
                    "route": cam.route,
                    "direction": cam.direction,
                    "bearing_deg": cam.bearing_deg,
                    "fov_deg": cam.fov_deg,
                    "calibrated": cam.calibrated,
                    "calibration_confidence": cam.calibration_confidence,
                    "calibration_notes": cam.calibration_notes,
                    "distance_km": cam.distance_km,
                    "hls_url": cam.hls_url,
                    "hls_live": cam.hls_live,
                    "resolution": cam.resolution,
                    "snapshot_url": cam.snapshot_url,
                    "is_surface_street": cam.route == "SR-1",
                },
            ),
            position=Location(
                latitude=cam.lat,
                longitude=cam.lon,
                bearing=cam.bearing_deg if cam.calibrated else None,
                recorded_at=ts,
                source=CCTV_INTEGRATION,
            ),
        )
        await self._cctv_client.entities.publish(entity)

    async def _handle_inspect_camera(
        self, context: TaskRequestContext, request: InspectCameraRequest
    ) -> InspectCameraResult:
        """Picogrid ECN typed task handler: pull a fresh live frame and publish DETECTION."""

        assert self._cctv_client is not None
        cam = self.cameras_by_uuid[context.target_entity_id]
        raw = await self.fetch_live_snapshot(cam.camera_id)
        ts = datetime.now(UTC)
        capture_id = uuid4().hex[:12]

        if raw:
            self.captures[capture_id] = raw
            # Keep bounded capture cache (latest 40 frames)
            if len(self.captures) > 40:
                oldest = next(iter(self.captures))
                del self.captures[oldest]

            det = Entity(
                id=canonical_uuid("capture", capture_id),
                category=EntityCategory.DETECTION,
                integration=CCTV_INTEGRATION,
                recorded_at=ts,
                type="camera.live-capture",
                name=f"{cam.name} capture",
                status=EntityStatus.ACTIVE,
                affiliation=Affiliation.UNKNOWN,
                parent_id=cam.entity_id,
                metadata=EntityMetadata(
                    display=DisplayMetadata(label=cam.name),
                    properties={
                        "camera_id": cam.camera_id,
                        "camera_name": cam.name,
                        "route": cam.route,
                        "capture_id": capture_id,
                        "reason": request.reason,
                        "image_bytes": len(raw),
                        "hls_live": cam.hls_live,
                    },
                ),
                position=Location(
                    latitude=cam.lat,
                    longitude=cam.lon,
                    recorded_at=ts,
                    source=CCTV_INTEGRATION,
                ),
            )
            await self._cctv_client.entities.publish(det)

        if not raw:
            message = f"Unable to pull live frame from {cam.name}."
        elif len(raw) > MAX_TASK_IMAGE_BYTES:
            message = f"Frame from {cam.name} is too large to return ({len(raw) // 1024} KB)."
        else:
            message = f"Captured live frame from {cam.name} ({len(raw) // 1024} KB)."
        return InspectCameraResult(
            camera_id=cam.camera_id,
            camera_name=cam.name,
            capture_id=capture_id,
            captured_at=ts,
            image_bytes=len(raw) if raw else 0,
            hls_live=cam.hls_live,
            message=message,
            image_jpeg_b64=(
                base64.b64encode(raw).decode("ascii")
                if raw and len(raw) <= MAX_TASK_IMAGE_BYTES
                else ""
            ),
        )

    async def _poll_incidents_once(self) -> None:
        assert self._http is not None and self._incidents_client is not None
        try:
            resp = await self._http.get(CALTRANS_CLOSURES_URL, timeout=10.0)
            resp.raise_for_status()
            payload = resp.json()
        except (httpx.HTTPError, ValueError):
            return

        ts = datetime.now(UTC)
        published = 0
        for item in payload.get("data", []):
            lc = item.get("lcs", {})
            loc = (lc.get("location") or {}).get("begin") or {}
            closure = lc.get("closure") or {}
            try:
                lat = float(loc["beginLatitude"])
                lon = float(loc["beginLongitude"])
            except (KeyError, TypeError, ValueError):
                continue

            dist = haversine_km(EL_SEGUNDO_LAT, EL_SEGUNDO_LON, lat, lon)
            if dist > 15.0:
                continue

            cid = str(closure.get("closureID") or f"{lat:.4f},{lon:.4f}")
            route = str(loc.get("beginRoute") or "").strip()
            loc_name = str(loc.get("beginLocationName") or "Roadway closure").strip()
            work_type = str(closure.get("typeOfWork") or "Lane closure").strip()
            lanes = str(closure.get("lanesClosed") or "").strip()

            alert = Entity(
                id=canonical_uuid("caltrans-closure", cid),
                category=EntityCategory.ALERT,
                integration=INCIDENTS_INTEGRATION,
                recorded_at=ts,
                type="roadway.closure",
                name=f"{route} · {loc_name}" if route else loc_name,
                status=EntityStatus.ACTIVE,
                affiliation=Affiliation.NEUTRAL,
                metadata=EntityMetadata(
                    display=DisplayMetadata(label=work_type, color="#fbbf24"),
                    properties={
                        "closure_id": cid,
                        "route": route,
                        "location_name": loc_name,
                        "work_type": work_type,
                        "lanes_closed": lanes,
                        "distance_km": round(dist, 2),
                    },
                ),
                position=Location(
                    latitude=lat,
                    longitude=lon,
                    recorded_at=ts,
                    source=INCIDENTS_INTEGRATION,
                ),
            )
            await self._incidents_client.entities.publish(alert)
            published += 1
            if published >= 10:
                break

    async def _periodic_refresh(self) -> None:
        with suppress(Exception):
            await asyncio.gather(
                self._expand_wider_la_cameras(),
                self._poll_incidents_once(),
            )
        if self._auto_calibrate:
            with suppress(Exception):
                await self._calibrate_uncalibrated_cameras()
        while True:
            await asyncio.sleep(90.0)
            with suppress(Exception):
                sem = asyncio.Semaphore(24)
                await asyncio.gather(*(self._probe_hls(c, sem) for c in self.cameras.values()))
                # Every probe goes through one pinned Caltrans edge IP. If none came back live,
                # that IP has likely gone dark: re-pick a reachable one and probe again.
                if self._refresh_origin is not None and self.cameras and not any(
                    c.hls_live for c in self.cameras.values()
                ):
                    await self._refresh_origin()
                    await asyncio.gather(*(self._probe_hls(c, sem) for c in self.cameras.values()))
                for cam in self.cameras.values():
                    await self._publish_camera_entity(cam)
                await self._poll_incidents_once()
