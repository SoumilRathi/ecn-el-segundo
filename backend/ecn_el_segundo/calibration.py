"""Cross-view satellite-to-ground camera orientation calibration using Gemini 4 Hydrogen.

Uncalibrated public CCTV feeds (like Caltrans District 7) report GPS coordinates and a highway
route sign name, not the compass azimuth or FOV of the camera lens. This module matches each
camera's live HD frame against a zoom-18 north-up satellite crop centered on the camera pole
with a 30-degree compass reticle, persists every calibration (including low-confidence ones)
to SQLite so restarts cost $0, and returns calibrated bearing + FOV for publication back onto
Picogrid's ECN.
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import os
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx
from google import genai
from google.genai import types
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, Field

DEFAULT_MODEL = "gemini-4-hydrogen"
# Verified pricing for gemini-4-hydrogen ($1.50 / 1M input, $7.50 / 1M output)
INPUT_USD_PER_M = 1.50
OUTPUT_USD_PER_M = 7.50


def load_dotenv_file(env_path: Path) -> None:
    """Load simple KEY=VALUE lines from `env_path` into `os.environ` if unset."""

    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key and val:
            os.environ.setdefault(key, val)


class CameraOrientationSchema(BaseModel):
    bearing_deg: float = Field(
        ...,
        ge=0.0,
        le=360.0,
        description="Compass azimuth (0=North, 90=East, 180=South, 270=West) the center of the camera lens is looking toward.",
    )
    fov_deg: float = Field(
        default=50.0,
        ge=20.0,
        le=90.0,
        description="Estimated horizontal field of view in degrees.",
    )
    confidence: Literal["high", "medium", "low"] = Field(
        ...,
        description="Confidence in the compass bearing based on matched road/ramp/landmark geometry.",
    )
    landmarks_matched: str = Field(
        ...,
        description="Concise 1-sentence explanation of the visual landmarks matched between camera frame and satellite crop.",
    )


@dataclass(frozen=True)
class StoredCalibration:
    camera_id: str
    name: str
    bearing_deg: float
    fov_deg: float
    confidence: str
    landmarks_matched: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    calibrated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "camera_id": self.camera_id,
            "name": self.name,
            "bearing_deg": self.bearing_deg,
            "fov_deg": self.fov_deg,
            "confidence": self.confidence,
            "landmarks_matched": self.landmarks_matched,
            "model": self.model,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": self.cost_usd,
            "calibrated_at": self.calibrated_at,
        }


def _latlon_to_tile_xy(lat: float, lon: float, zoom: int) -> tuple[float, float]:
    lat_rad = math.radians(lat)
    n = 2**zoom
    x = (lon + 180.0) / 360.0 * n
    y = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n
    return x, y


async def fetch_satellite_crop(
    http: httpx.AsyncClient, lat: float, lon: float, *, zoom: int = 18, size: int = 640
) -> Image.Image:
    """Stitch 3x3 Esri World Imagery tiles and crop centered on `(lat, lon)`."""

    fx, fy = _latlon_to_tile_xy(lat, lon, zoom)
    cx, cy = int(fx), int(fy)

    async def get_tile(dx: int, dy: int) -> tuple[int, int, Image.Image]:
        url = (
            "https://server.arcgisonline.com/ArcGIS/rest/services/"
            f"World_Imagery/MapServer/tile/{zoom}/{cy + dy}/{cx + dx}"
        )
        resp = await http.get(url, timeout=8.0)
        resp.raise_for_status()
        return dx, dy, Image.open(io.BytesIO(resp.content)).convert("RGB")

    tiles = await asyncio.gather(
        *(get_tile(dx, dy) for dy in (-1, 0, 1) for dx in (-1, 0, 1))
    )
    canvas = Image.new("RGB", (256 * 3, 256 * 3))
    for dx, dy, im in tiles:
        canvas.paste(im, ((dx + 1) * 256, (dy + 1) * 256))

    px = 256 + (fx - cx) * 256
    py = 256 + (fy - cy) * 256
    half = size / 2.0
    crop = canvas.crop((px - half, py - half, px + half, py + half))
    return crop.resize((size, size), Image.Resampling.LANCZOS)


def draw_compass_overlay(sat_img: Image.Image) -> Image.Image:
    """Overlay crisp 30-degree compass spokes centered on the exact camera position."""

    im = sat_img.convert("RGBA")
    overlay = Image.new("RGBA", im.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    w, h = im.size
    cx, cy = w // 2, h // 2
    r_outer = int(min(w, h) * 0.44)
    r_label = int(min(w, h) * 0.47)

    try:
        font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 16)
    except OSError:
        font = ImageFont.load_default()

    draw.ellipse(
        (cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer),
        outline=(255, 255, 255, 165),
        width=2,
    )

    cardinals = {0: "0° N", 90: "90° E", 180: "180° S", 270: "270° W"}
    for deg in range(0, 360, 30):
        az = math.radians(deg)
        x2 = cx + r_outer * math.sin(az)
        y2 = cy - r_outer * math.cos(az)
        is_card = deg in cardinals
        draw.line(
            (cx, cy, x2, y2),
            fill=(255, 230, 120, 200) if is_card else (255, 255, 255, 115),
            width=2 if is_card else 1,
        )
        lx = cx + r_label * math.sin(az)
        ly = cy - r_label * math.cos(az)
        label = cardinals.get(deg, f"{deg}°")
        bbox = draw.textbbox((0, 0), label, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        pad = 3
        draw.rectangle(
            (lx - tw / 2 - pad, ly - th / 2 - pad, lx + tw / 2 + pad, ly + th / 2 + pad),
            fill=(9, 9, 11, 210),
        )
        draw.text(
            (lx - tw / 2, ly - th / 2),
            label,
            fill=(255, 230, 120, 255) if is_card else (255, 255, 255, 240),
            font=font,
        )

    draw.ellipse(
        (cx - 8, cy - 8, cx + 8, cy + 8),
        fill=(248, 113, 113, 255),
        outline=(255, 255, 255, 255),
        width=2,
    )
    return Image.alpha_composite(im, overlay).convert("RGB")


class CameraCalibrator:
    """Runs and caches cross-view satellite-to-ground camera calibration in SQLite."""

    def __init__(self, db_path: str | Path, *, model: str = DEFAULT_MODEL) -> None:
        self.db_path = str(db_path)
        self.model = model
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._load_seed_if_empty()
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        self._client = genai.Client(api_key=api_key) if api_key else None
        self._sem = asyncio.Semaphore(6)

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def close(self) -> None:
        self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS camera_calibrations (
                camera_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                bearing_deg REAL NOT NULL,
                fov_deg REAL NOT NULL,
                confidence TEXT NOT NULL,
                landmarks_matched TEXT NOT NULL,
                model TEXT NOT NULL,
                input_tokens INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL,
                cost_usd REAL NOT NULL,
                calibrated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS camera_catalog (
                camera_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                short_name TEXT NOT NULL,
                route TEXT NOT NULL,
                direction TEXT NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                distance_km REAL NOT NULL,
                hls_url TEXT NOT NULL,
                snapshot_url TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        self._conn.commit()

    def _load_seed_if_empty(self) -> None:
        count = self._conn.execute("SELECT COUNT(*) FROM camera_calibrations").fetchone()[0]
        if count > 0:
            return
        seed_path = Path(__file__).resolve().parent / "calibration_seed.json"
        if not seed_path.exists():
            return
        try:
            items = json.loads(seed_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self._conn.executemany(
            """
            INSERT OR IGNORE INTO camera_calibrations (
                camera_id, name, bearing_deg, fov_deg, confidence, landmarks_matched,
                model, input_tokens, output_tokens, cost_usd, calibrated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, 0.0, ?)
            """,
            [
                (
                    it["camera_id"],
                    it["name"],
                    float(it["bearing_deg"]),
                    float(it.get("fov_deg", 50.0)),
                    str(it.get("confidence", "high")),
                    str(it.get("landmarks_matched", "")),
                    str(it.get("model", DEFAULT_MODEL)),
                    str(it.get("calibrated_at", "")),
                )
                for it in items
            ],
        )
        self._conn.commit()

    def save_catalog(self, items: list[dict[str, Any]]) -> None:
        ts = datetime.now(UTC).isoformat()
        self._conn.executemany(
            """
            INSERT OR REPLACE INTO camera_catalog (
                camera_id, name, short_name, route, direction,
                lat, lon, distance_km, hls_url, snapshot_url, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    it["camera_id"],
                    it["name"],
                    it["short_name"],
                    it["route"],
                    it["direction"],
                    float(it["lat"]),
                    float(it["lon"]),
                    float(it["distance_km"]),
                    it["hls_url"],
                    it["snapshot_url"],
                    ts,
                )
                for it in items
            ],
        )
        self._conn.commit()

    def _load_seed_if_empty(self) -> None:
        count = self._conn.execute("SELECT COUNT(*) FROM camera_calibrations").fetchone()[0]
        if count > 0:
            return
        seed_path = Path(__file__).resolve().parent / "calibration_seed.json"
        if not seed_path.exists():
            return
        try:
            items = json.loads(seed_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self._conn.executemany(
            """
            INSERT OR IGNORE INTO camera_calibrations (
                camera_id, name, bearing_deg, fov_deg, confidence, landmarks_matched,
                model, input_tokens, output_tokens, cost_usd, calibrated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, 0.0, ?)
            """,
            [
                (
                    it["camera_id"],
                    it["name"],
                    float(it["bearing_deg"]),
                    float(it.get("fov_deg", 50.0)),
                    str(it.get("confidence", "high")),
                    str(it.get("landmarks_matched", "")),
                    str(it.get("model", DEFAULT_MODEL)),
                    str(it.get("calibrated_at", "")),
                )
                for it in items
            ],
        )
        self._conn.commit()

    def load_catalog(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM camera_catalog ORDER BY distance_km ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def get(self, camera_id: str, name: str | None = None) -> StoredCalibration | None:
        row = self._conn.execute(
            "SELECT * FROM camera_calibrations WHERE camera_id = ?", (camera_id,)
        ).fetchone()
        if row is None and name:
            row = self._conn.execute(
                "SELECT * FROM camera_calibrations WHERE LOWER(name) = LOWER(?)", (name,)
            ).fetchone()
        return self._row_to_cal(row) if row else None

    def list_all(self) -> list[StoredCalibration]:
        rows = self._conn.execute(
            "SELECT * FROM camera_calibrations ORDER BY calibrated_at DESC"
        ).fetchall()
        return [self._row_to_cal(r) for r in rows]

    def stats(self) -> dict[str, Any]:
        row = self._conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN confidence = 'high' THEN 1 ELSE 0 END) AS high_count,
                SUM(CASE WHEN confidence = 'medium' THEN 1 ELSE 0 END) AS medium_count,
                SUM(CASE WHEN confidence = 'low' THEN 1 ELSE 0 END) AS low_count,
                COALESCE(SUM(input_tokens), 0) AS total_input_tokens,
                COALESCE(SUM(output_tokens), 0) AS total_output_tokens,
                COALESCE(SUM(cost_usd), 0.0) AS total_cost_usd
            FROM camera_calibrations
            """
        ).fetchone()
        return {
            "enabled": self.enabled,
            "model": self.model,
            "total": int(row["total"] or 0),
            "high": int(row["high_count"] or 0),
            "medium": int(row["medium_count"] or 0),
            "low": int(row["low_count"] or 0),
            "total_input_tokens": int(row["total_input_tokens"] or 0),
            "total_output_tokens": int(row["total_output_tokens"] or 0),
            "total_cost_usd": round(float(row["total_cost_usd"] or 0.0), 6),
        }

    @staticmethod
    def _row_to_cal(r: sqlite3.Row) -> StoredCalibration:
        return StoredCalibration(
            camera_id=r["camera_id"],
            name=r["name"],
            bearing_deg=float(r["bearing_deg"]),
            fov_deg=float(r["fov_deg"]),
            confidence=str(r["confidence"]),
            landmarks_matched=str(r["landmarks_matched"]),
            model=str(r["model"]),
            input_tokens=int(r["input_tokens"]),
            output_tokens=int(r["output_tokens"]),
            cost_usd=float(r["cost_usd"]),
            calibrated_at=str(r["calibrated_at"]),
        )

    def _save(self, cal: StoredCalibration) -> None:
        self._conn.execute(
            """
            INSERT OR REPLACE INTO camera_calibrations (
                camera_id, name, bearing_deg, fov_deg, confidence, landmarks_matched,
                model, input_tokens, output_tokens, cost_usd, calibrated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cal.camera_id,
                cal.name,
                cal.bearing_deg,
                cal.fov_deg,
                cal.confidence,
                cal.landmarks_matched,
                cal.model,
                cal.input_tokens,
                cal.output_tokens,
                cal.cost_usd,
                cal.calibrated_at,
            ),
        )
        self._conn.commit()

    def _load_seed_if_empty(self) -> None:
        count = self._conn.execute("SELECT COUNT(*) FROM camera_calibrations").fetchone()[0]
        if count > 0:
            return
        seed_path = Path(__file__).resolve().parent / "calibration_seed.json"
        if not seed_path.exists():
            return
        try:
            items = json.loads(seed_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self._conn.executemany(
            """
            INSERT OR IGNORE INTO camera_calibrations (
                camera_id, name, bearing_deg, fov_deg, confidence, landmarks_matched,
                model, input_tokens, output_tokens, cost_usd, calibrated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, 0.0, ?)
            """,
            [
                (
                    it["camera_id"],
                    it["name"],
                    float(it["bearing_deg"]),
                    float(it.get("fov_deg", 50.0)),
                    str(it.get("confidence", "high")),
                    str(it.get("landmarks_matched", "")),
                    str(it.get("model", DEFAULT_MODEL)),
                    str(it.get("calibrated_at", "")),
                )
                for it in items
            ],
        )
        self._conn.commit()

    async def calibrate_camera(
        self,
        *,
        camera_id: str,
        name: str,
        route: str,
        lat: float,
        lon: float,
        frame_bytes: bytes,
        http: httpx.AsyncClient,
        force: bool = False,
    ) -> StoredCalibration | None:
        """Calibrate `camera_id` (or return cached SQLite result unless `force=True`)."""

        if not force:
            existing = self.get(camera_id)
            if existing is not None:
                return existing

        if self._client is None:
            return None

        async with self._sem:
            cam_img = Image.open(io.BytesIO(frame_bytes)).convert("RGB")
            sat_clean = await fetch_satellite_crop(http, lat, lon, zoom=18, size=640)
            sat_compass = draw_compass_overlay(sat_clean)

            cam_buf = io.BytesIO()
            target_h = max(1, int(768 * cam_img.height / max(1, cam_img.width)))
            cam_img.resize((768, target_h), Image.Resampling.LANCZOS).save(
                cam_buf, format="JPEG", quality=88
            )
            sat_buf = io.BytesIO()
            sat_compass.save(sat_buf, format="JPEG", quality=90)

            prompt = (
                f"You are calibrating the compass heading of a highway CCTV camera named '{name}' "
                f"(mounted near {route} at GPS {lat:.5f}, {lon:.5f}).\n"
                "Image 1 is the live view FROM the camera.\n"
                "Image 2 is a NORTH-UP satellite image centered EXACTLY on the camera pole "
                "(red dot at center), with compass bearing spokes (0° N straight up, 90° E right, "
                "180° S down, 270° W left).\n\n"
                "Determine the exact compass bearing (0-360 degrees) that the CENTER of Image 1 "
                "is looking TOWARD from the red dot.\n"
                "Carefully match:\n"
                "1. Which side of the roadway the pole sits on, and whether traffic/ramps/barriers curve left or right into the distance.\n"
                "2. Overpass bridges, off-ramps, retaining walls, overhead sign gantries, trees, or buildings visible on the left vs right side of the frame.\n"
                "3. Caltrans cameras may look WITH traffic, AGAINST traffic, or PERPENDICULAR across the roadway—never assume it matches the route name.\n"
                "Return JSON with bearing_deg, fov_deg, confidence, and landmarks_matched."
            )

            resp = await asyncio.to_thread(
                self._client.models.generate_content,
                model=self.model,
                contents=[
                    types.Part.from_bytes(data=cam_buf.getvalue(), mime_type="image/jpeg"),
                    types.Part.from_bytes(data=sat_buf.getvalue(), mime_type="image/jpeg"),
                    prompt,
                ],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=CameraOrientationSchema,
                    temperature=0.1,
                    thinking_config=types.ThinkingConfig(thinking_level="LOW"),
                ),
            )
            parsed = CameraOrientationSchema.model_validate_json(resp.text)
            usage = resp.usage_metadata
            in_tok = int(usage.prompt_token_count or 0) if usage else 0
            out_tok = int(usage.candidates_token_count or 0) if usage else 0
            cost = (in_tok / 1_000_000) * INPUT_USD_PER_M + (out_tok / 1_000_000) * OUTPUT_USD_PER_M

            # Always persist EVERY calibration—even low-confidence ones—for later inspection/gating
            cal = StoredCalibration(
                camera_id=camera_id,
                name=name,
                bearing_deg=round(parsed.bearing_deg % 360.0, 1),
                fov_deg=round(parsed.fov_deg, 1),
                confidence=parsed.confidence,
                landmarks_matched=parsed.landmarks_matched,
                model=self.model,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_usd=round(cost, 6),
                calibrated_at=datetime.now(UTC).isoformat(),
            )
            self._save(cal)
            return cal
