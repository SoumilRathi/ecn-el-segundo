"""Shared constants, UUID helpers, and typed Picogrid ECN task contracts."""

from __future__ import annotations

import math
from datetime import datetime
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field

# El Segundo center (right by 737 Lairport St, El Segundo, CA 90245)
EL_SEGUNDO_LAT = 33.925756
EL_SEGUNDO_LON = -118.393183

ENTITY_NAMESPACE = UUID("6f3c8e2a-4c77-4b5a-9e21-8d0a34c91b70")

CCTV_INTEGRATION = "caltrans-d7-cctv"
INCIDENTS_INTEGRATION = "caltrans-d7-incidents"
ADSB_INTEGRATION = "adsb-el-segundo"
MEMORY_INTEGRATION = "ecn-memory"
AGENT_INTEGRATION = "ecn-agent"

INSPECT_CAMERA_COMMAND = "inspect_camera"
# Largest JPEG returned inside a task result. Base64 adds a third, which keeps the result
# under the SDK's default 1 MiB `maximum_payload_size`.
MAX_TASK_IMAGE_BYTES = 700_000


def canonical_uuid(kind: str, key: str) -> UUID:
    """Return a deterministic canonical UUIDv5 for a real-world sensor or track."""

    return uuid5(ENTITY_NAMESPACE, f"ecn-el-segundo:{kind}:{key}")


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in kilometres between two WGS84 points."""

    r_km = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r_km * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


class InspectCameraRequest(BaseModel):
    """Typed Picogrid ECN task payload requesting a fresh live frame capture."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(
        default="Live operator frame capture",
        min_length=1,
        max_length=240,
    )


class InspectCameraResult(BaseModel):
    """Typed Picogrid ECN task response returned by the Caltrans camera integration."""

    model_config = ConfigDict(extra="forbid")

    camera_id: str = Field(min_length=1, max_length=64)
    camera_name: str = Field(min_length=1, max_length=160)
    capture_id: str = Field(min_length=1, max_length=64)
    captured_at: datetime
    image_bytes: int = Field(ge=0)
    hls_live: bool
    message: str = Field(min_length=1, max_length=240)
    image_jpeg_b64: str = Field(
        default="",
        description="The captured frame as base64 JPEG, empty if capture failed or was too large.",
    )
