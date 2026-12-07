"""Persistent SQLite world-state and rolling history over live Picogrid ECN streams."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from picogrid_ecn_client import Entity, EntityCategory, EntityEvent, EntityStatus

from .hls_proxy import to_proxy_hls_url


class LiveWorldMemory:
    """Subscribes to Picogrid ECN events and maintains queryable SQLite live state + history."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self.message_count: int = 0

    def close(self) -> None:
        self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sensors (
                entity_id TEXT PRIMARY KEY,
                camera_id TEXT NOT NULL,
                integration TEXT NOT NULL,
                name TEXT NOT NULL,
                short_name TEXT NOT NULL,
                route TEXT NOT NULL,
                direction TEXT NOT NULL,
                bearing_deg REAL,
                fov_deg REAL NOT NULL,
                calibrated INTEGER NOT NULL,
                calibration_confidence TEXT NOT NULL,
                calibration_notes TEXT NOT NULL,
                distance_km REAL NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                hls_url TEXT NOT NULL,
                hls_live INTEGER NOT NULL,
                resolution TEXT NOT NULL,
                snapshot_url TEXT NOT NULL,
                is_surface_street INTEGER NOT NULL,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS aircraft (
                entity_id TEXT PRIMARY KEY,
                hex TEXT NOT NULL,
                callsign TEXT NOT NULL,
                registration TEXT NOT NULL,
                aircraft_type TEXT NOT NULL,
                description TEXT NOT NULL,
                is_helicopter INTEGER NOT NULL,
                on_ground INTEGER NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                altitude_ft REAL NOT NULL,
                ground_speed_kts REAL NOT NULL,
                heading_deg REAL NOT NULL,
                vertical_rate_fpm REAL NOT NULL,
                squawk TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS aircraft_trail (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entity_id TEXT NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                altitude_ft REAL NOT NULL,
                recorded_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_trail_entity ON aircraft_trail(entity_id, id);

            CREATE TABLE IF NOT EXISTS alerts (
                entity_id TEXT PRIMARY KEY,
                integration TEXT NOT NULL,
                name TEXT NOT NULL,
                short_name TEXT NOT NULL,
                route TEXT NOT NULL,
                work_type TEXT NOT NULL,
                lanes_closed TEXT NOT NULL,
                distance_km REAL NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS captures (
                entity_id TEXT PRIMARY KEY,
                camera_id TEXT NOT NULL,
                camera_name TEXT NOT NULL,
                route TEXT NOT NULL,
                capture_id TEXT NOT NULL,
                reason TEXT NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                captured_at TEXT NOT NULL
            );
            """
        )
        self._conn.commit()

    def ingest_event(self, event: EntityEvent) -> None:
        self.message_count += 1
        entity = event.entity
        if entity.category == EntityCategory.SENSOR:
            self._ingest_sensor(entity)
        elif entity.category == EntityCategory.TRACK:
            self._ingest_aircraft(entity)
        elif entity.category == EntityCategory.ALERT:
            self._ingest_alert(entity)
        elif entity.category == EntityCategory.DETECTION:
            self._ingest_capture(entity)

    def _ingest_sensor(self, entity: Entity) -> None:
        p = entity.metadata.properties
        pos = entity.position
        raw_bearing = p.get("bearing_deg")
        bearing_val = (
            float(raw_bearing)
            if raw_bearing is not None
            else (float(pos.bearing) if pos and pos.bearing is not None else None)
        )
        self._conn.execute(
            """
            INSERT OR REPLACE INTO sensors (
                entity_id, camera_id, integration, name, short_name, route, direction,
                bearing_deg, fov_deg, calibrated, calibration_confidence, calibration_notes,
                distance_km, lat, lon, hls_url, hls_live, resolution, snapshot_url,
                is_surface_street, status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(entity.id),
                str(p.get("camera_id", entity.id)),
                entity.integration,
                entity.name or str(entity.id),
                str(p.get("short_name", entity.name or str(entity.id))),
                str(p.get("route", "")),
                str(p.get("direction", "")),
                bearing_val,
                float(p.get("fov_deg", 50.0)),
                1 if p.get("calibrated") else 0,
                str(p.get("calibration_confidence", "")),
                str(p.get("calibration_notes", "")),
                float(p.get("distance_km", 0.0)),
                pos.latitude if pos else 0.0,
                pos.longitude if pos else 0.0,
                str(p.get("hls_url", "")),
                1 if p.get("hls_live") else 0,
                str(p.get("resolution", "")),
                str(p.get("snapshot_url", "")),
                1 if p.get("is_surface_street") else 0,
                str(entity.status),
                entity.recorded_at.isoformat(),
            ),
        )
        self._conn.commit()

    def _ingest_aircraft(self, entity: Entity) -> None:
        p = entity.metadata.properties
        pos = entity.position
        if pos is None:
            return
        eid = str(entity.id)
        ts = entity.recorded_at.isoformat()
        alt_ft = float(p.get("altitude_ft", 0.0))

        self._conn.execute(
            """
            INSERT OR REPLACE INTO aircraft (
                entity_id, hex, callsign, registration, aircraft_type, description,
                is_helicopter, on_ground, lat, lon, altitude_ft, ground_speed_kts,
                heading_deg, vertical_rate_fpm, squawk, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                eid,
                str(p.get("hex", "")),
                str(p.get("callsign", entity.name or "")),
                str(p.get("registration", "")),
                str(p.get("aircraft_type", "")),
                str(p.get("description", "")),
                1 if p.get("is_helicopter") else 0,
                1 if p.get("on_ground") else 0,
                pos.latitude,
                pos.longitude,
                alt_ft,
                float(p.get("ground_speed_kts", 0.0)),
                float(p.get("heading_deg", pos.bearing or 0.0)),
                float(p.get("vertical_rate_fpm", 0.0)),
                str(p.get("squawk", "")),
                ts,
            ),
        )
        self._conn.execute(
            "INSERT INTO aircraft_trail (entity_id, lat, lon, altitude_ft, recorded_at) VALUES (?, ?, ?, ?, ?)",
            (eid, pos.latitude, pos.longitude, alt_ft, ts),
        )
        # Keep trail bounded to latest 50 points per aircraft
        self._conn.execute(
            """
            DELETE FROM aircraft_trail
            WHERE entity_id = ?
              AND id NOT IN (
                  SELECT id FROM aircraft_trail WHERE entity_id = ? ORDER BY id DESC LIMIT 50
              )
            """,
            (eid, eid),
        )
        self._conn.commit()

    def _ingest_alert(self, entity: Entity) -> None:
        p = entity.metadata.properties
        pos = entity.position
        self._conn.execute(
            """
            INSERT OR REPLACE INTO alerts (
                entity_id, integration, name, route, work_type, lanes_closed,
                distance_km, lat, lon, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(entity.id),
                entity.integration,
                entity.name or "Roadway Alert",
                str(p.get("route", "")),
                str(p.get("work_type", "")),
                str(p.get("lanes_closed", "")),
                float(p.get("distance_km", 0.0)),
                pos.latitude if pos else 0.0,
                pos.longitude if pos else 0.0,
                entity.recorded_at.isoformat(),
            ),
        )
        self._conn.commit()

    def _ingest_capture(self, entity: Entity) -> None:
        p = entity.metadata.properties
        pos = entity.position
        self._conn.execute(
            """
            INSERT OR REPLACE INTO captures (
                entity_id, camera_id, camera_name, route, capture_id, reason,
                lat, lon, captured_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(entity.id),
                str(p.get("camera_id", "")),
                str(p.get("camera_name", entity.name or "")),
                str(p.get("route", "")),
                str(p.get("capture_id", "")),
                str(p.get("reason", "")),
                pos.latitude if pos else 0.0,
                pos.longitude if pos else 0.0,
                entity.recorded_at.isoformat(),
            ),
        )
        self._conn.commit()

    def get_cameras(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM sensors WHERE hls_live = 1 ORDER BY distance_km ASC"
        ).fetchall()
        if not rows:
            rows = self._conn.execute(
                "SELECT * FROM sensors ORDER BY hls_live DESC, distance_km ASC"
            ).fetchall()
        return [self._camera_row(r) for r in rows]

    def get_camera(self, camera_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM sensors WHERE camera_id = ?", (camera_id,)
        ).fetchone()
        return self._camera_row(row) if row else None

    @staticmethod
    def _camera_row(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "entity_id": r["entity_id"],
            "camera_id": r["camera_id"],
            "name": r["name"],
            "short_name": r["short_name"],
            "route": r["route"],
            "direction": r["direction"],
            "bearing_deg": r["bearing_deg"],
            "fov_deg": r["fov_deg"],
            "calibrated": bool(r["calibrated"]),
            "calibration_confidence": r["calibration_confidence"],
            "calibration_notes": r["calibration_notes"],
            "distance_km": r["distance_km"],
            "lat": r["lat"],
            "lon": r["lon"],
            "hls_url": to_proxy_hls_url(r["hls_url"]),
            "hls_live": bool(r["hls_live"]),
            "resolution": r["resolution"],
            "snapshot_url": f"/api/camera/{r['camera_id']}/snapshot",
            "is_surface_street": bool(r["is_surface_street"]),
            "online": r["status"] == str(EntityStatus.ACTIVE),
        }

    def get_live_aircraft(self, max_age_s: float = 45.0) -> list[dict[str, Any]]:
        cutoff = (datetime.now(UTC) - timedelta(seconds=max_age_s)).isoformat()
        rows = self._conn.execute(
            """
            SELECT * FROM aircraft
            WHERE updated_at >= ?
            ORDER BY is_helicopter DESC, on_ground ASC, altitude_ft ASC
            """,
            (cutoff,),
        ).fetchall()

        out: list[dict[str, Any]] = []
        for r in rows:
            pts = self._conn.execute(
                "SELECT lat, lon FROM aircraft_trail WHERE entity_id = ? ORDER BY id ASC",
                (r["entity_id"],),
            ).fetchall()
            out.append(
                {
                    "entity_id": r["entity_id"],
                    "hex": r["hex"],
                    "callsign": r["callsign"],
                    "registration": r["registration"],
                    "aircraft_type": r["aircraft_type"],
                    "description": r["description"],
                    "is_helicopter": bool(r["is_helicopter"]),
                    "on_ground": bool(r["on_ground"]),
                    "lat": r["lat"],
                    "lon": r["lon"],
                    "altitude_ft": r["altitude_ft"],
                    "ground_speed_kts": r["ground_speed_kts"],
                    "heading_deg": r["heading_deg"],
                    "vertical_rate_fpm": r["vertical_rate_fpm"],
                    "squawk": r["squawk"],
                    "updated_at": r["updated_at"],
                    "trail": [[p["lon"], p["lat"]] for p in pts],
                }
            )
        return out

    def get_alerts(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM alerts ORDER BY distance_km ASC").fetchall()
        return [dict(r) for r in rows]

    def get_captures(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM captures ORDER BY captured_at DESC LIMIT 20"
        ).fetchall()
        return [
            {
                **dict(r),
                "image_url": f"/api/captures/{r['capture_id']}.jpg",
            }
            for r in rows
        ]
