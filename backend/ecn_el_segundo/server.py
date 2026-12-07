"""FastAPI + WebSocket server for the live El Segundo Picogrid ECN console.

Everything shown in the browser is real live physical-world telemetry flowing
strictly through `picogrid-ecn-client` v0.2.0 over a local `MockECN` broker:
- `caltrans-d7-cctv`: real El Segundo PCH / I-105 / I-405 HD video & street cameras
- `caltrans-d7-incidents`: real LA County roadway closures near El Segundo
- `adsb-el-segundo`: real aircraft & helicopters over El Segundo / LAX (`opendata.adsb.fi`)
- `ecn-memory`: SQLite subscriber that records every ECN entity and aircraft trail
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from picogrid_ecn_client import DeliveryPolicy, ECNClient, EntityCategory, TaskMode
from picogrid_ecn_client.exceptions import ECNClientError
from picogrid_ecn_client.testing import MockECN
from pydantic import BaseModel, Field

from .agent import OperatorAgent
from .calibration import CameraCalibrator, load_dotenv_file
from .contracts import (
    ADSB_INTEGRATION,
    AGENT_INTEGRATION,
    CCTV_INTEGRATION,
    EL_SEGUNDO_LAT,
    EL_SEGUNDO_LON,
    INCIDENTS_INTEGRATION,
    INSPECT_CAMERA_COMMAND,
    MEMORY_INTEGRATION,
    InspectCameraRequest,
    InspectCameraResult,
)
from .feeds.adsb import LiveAirspaceECNFeed
from .feeds.caltrans import CaltransECNFeed
from .hls_proxy import HealthyOriginHLSClient
from .memory import LiveWorldMemory

BACKEND_DIR = Path(__file__).resolve().parents[1]
FRONTEND_DIST_DIR = BACKEND_DIR.parent / "frontend" / "dist"
CALIBRATION_DB_PATH = BACKEND_DIR / "console.db"


class InspectRequestBody(BaseModel):
    reason: str = Field(default="Operator live frame capture", min_length=1, max_length=240)


class AgentAskBody(BaseModel):
    question: str = Field(..., min_length=2, max_length=500)


class LiveECNRuntime:
    """Owns the local Picogrid MockECN broker, live feeds, SQLite memory, and WS broadcast."""

    def __init__(self, *, enable_calibration: bool = True) -> None:
        self._enable_calibration = enable_calibration
        self._mock: MockECN | None = None
        self._caltrans: CaltransECNFeed | None = None
        self._adsb: LiveAirspaceECNFeed | None = None
        self._agent: OperatorAgent | None = None
        self._calibrator: CameraCalibrator | None = None
        self._hls_client: HealthyOriginHLSClient | None = None
        self._subscriber: ECNClient | None = None
        self._operator: ECNClient | None = None
        self._stream = None
        self.memory = LiveWorldMemory(":memory:")

        self._consume_task: asyncio.Task[None] | None = None
        self._broadcast_task: asyncio.Task[None] | None = None
        self._websockets: set[WebSocket] = set()

    async def start(self) -> None:
        load_dotenv_file(BACKEND_DIR / ".env")
        if self._enable_calibration:
            self._calibrator = CameraCalibrator(CALIBRATION_DB_PATH)

        self._mock = MockECN()
        await self._mock.start()

        # Subscribe before starting feeds so initial camera & incident publishes are captured
        self._subscriber = ECNClient(self._mock.client_config(MEMORY_INTEGRATION))
        await self._subscriber.start()
        self._stream = await self._subscriber.entities.watch(
            categories={
                EntityCategory.SENSOR,
                EntityCategory.TRACK,
                EntityCategory.ALERT,
                EntityCategory.DETECTION,
            },
            integrations={
                CCTV_INTEGRATION,
                INCIDENTS_INTEGRATION,
                ADSB_INTEGRATION,
                AGENT_INTEGRATION,
            },
            buffer_size=256,
            delivery=DeliveryPolicy.FIFO,
        )
        self._consume_task = asyncio.create_task(self._consume_loop())

        self._operator = ECNClient(self._mock.client_config("ecn-operator"))
        await self._operator.start()

        self._hls_client = HealthyOriginHLSClient()
        await self._hls_client.start()

        self._caltrans = CaltransECNFeed(
            self._mock.client_config,
            calibrator=self._calibrator,
            http_client=self._hls_client.client,
        )
        self._adsb = LiveAirspaceECNFeed(self._mock.client_config, poll_interval_s=4.0)
        await asyncio.gather(self._caltrans.start(), self._adsb.start())

        self._agent = OperatorAgent(
            self._mock.client_config,
            self.memory,
            self._caltrans,
        )
        await self._agent.start()

        self._broadcast_task = asyncio.create_task(self._broadcast_loop())

    async def stop(self) -> None:
        for task in (self._broadcast_task, self._consume_task):
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        self._broadcast_task = None
        self._consume_task = None

        if self._stream is not None:
            with suppress(ECNClientError, RuntimeError):
                await self._stream.aclose()
            self._stream = None

        if self._agent is not None:
            await self._agent.close()
            self._agent = None

        for feed in (self._caltrans, self._adsb):
            if feed is not None:
                await feed.close()
        self._caltrans = None
        self._adsb = None

        for client in (self._operator, self._subscriber):
            if client is not None:
                with suppress(ECNClientError):
                    await client.close()
        self._operator = None
        self._subscriber = None

        if self._mock is not None:
            await self._mock.close()
            self._mock = None

        if self._calibrator is not None:
            self._calibrator.close()
            self._calibrator = None

        if self._hls_client is not None:
            await self._hls_client.close()
            self._hls_client = None

        self.memory.close()

    async def _consume_loop(self) -> None:
        assert self._stream is not None
        async for ev in self._stream:
            self.memory.ingest_event(ev)

    async def _broadcast_loop(self) -> None:
        while True:
            await asyncio.sleep(2.0)
            await self.broadcast()

    async def inspect_camera(self, camera_id: str, reason: str) -> dict[str, Any]:
        if self._caltrans is None or self._operator is None:
            raise HTTPException(status_code=503, detail="ECN runtime not ready")
        cam = self._caltrans.cameras.get(camera_id)
        if cam is None:
            raise HTTPException(status_code=404, detail=f"Unknown camera: {camera_id}")

        req = InspectCameraRequest(reason=reason)
        try:
            res = await self._operator.tasks.send(
                target_integration=CCTV_INTEGRATION,
                target_entity_id=cam.entity_id,
                command=INSPECT_CAMERA_COMMAND,
                request=req,
                result_model=InspectCameraResult,
                mode=TaskMode.COMPLETE,
                timeout=8.0,
            )
            assert isinstance(res.data, InspectCameraResult)
            await asyncio.sleep(0.05)
            await self.broadcast()
            return {
                "ok": True,
                "task_id": res.task_id,
                "camera_id": res.data.camera_id,
                "camera_name": res.data.camera_name,
                "capture_id": res.data.capture_id,
                "image_url": f"/api/captures/{res.data.capture_id}.jpg",
                "message": res.data.message,
            }
        except ECNClientError as exc:
            return {"ok": False, "error_code": exc.code, "message": exc.message}

    async def recalibrate_camera(self, camera_id: str) -> dict[str, Any]:
        if self._caltrans is None:
            raise HTTPException(status_code=503, detail="ECN runtime not ready")
        if self._calibrator is None or not self._calibrator.enabled:
            raise HTTPException(status_code=503, detail="Calibration disabled (no GEMINI_API_KEY)")
        if camera_id not in self._caltrans.cameras:
            raise HTTPException(status_code=404, detail=f"Unknown camera: {camera_id}")
        cal = await self._caltrans.recalibrate_camera(camera_id, force=True)
        if cal is None:
            raise HTTPException(status_code=502, detail="Unable to calibrate camera")
        await asyncio.sleep(0.05)
        await self.broadcast()
        return {"ok": True, "calibration": cal.to_dict(), "state": self.snapshot()}

    def snapshot(self) -> dict[str, Any]:
        return {
            "server_time_utc": datetime.now(UTC).isoformat(),
            "center": {"lat": EL_SEGUNDO_LAT, "lon": EL_SEGUNDO_LON},
            "ecn": {
                "mock_port": self._mock.mqtt_port if self._mock else None,
                "active_connections": self._mock.active_connection_count if self._mock else 0,
                "messages_ingested": self.memory.message_count,
                "integrations": [
                    CCTV_INTEGRATION,
                    INCIDENTS_INTEGRATION,
                    ADSB_INTEGRATION,
                    MEMORY_INTEGRATION,
                    AGENT_INTEGRATION,
                ],
            },
            "calibration": self._calibrator.stats() if self._calibrator else {"enabled": False},
            "agent": {
                "enabled": self._agent.enabled if self._agent else False,
                "model": self._agent.model if self._agent else "",
                "total_queries": self._agent.total_queries if self._agent else 0,
            },
            "cameras": self.memory.get_cameras(),
            "aircraft": self.memory.get_live_aircraft(),
            "alerts": self.memory.get_alerts(),
            "captures": self.memory.get_captures(),
        }

    async def broadcast(self) -> None:
        if not self._websockets:
            return
        payload = self.snapshot()
        dead: list[WebSocket] = []
        for ws in list(self._websockets):
            try:
                await ws.send_json(payload)
            except (WebSocketDisconnect, RuntimeError):
                dead.append(ws)
        for ws in dead:
            self._websockets.discard(ws)


runtime = LiveECNRuntime()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await runtime.start()
    try:
        yield
    finally:
        await runtime.stop()


app = FastAPI(title="El Segundo · Picogrid ECN", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def no_cache_index_html(request: Request, call_next):
    resp = await call_next(request)
    if request.url.path in ("/", "/index.html"):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


@app.get("/api/state")
async def get_state() -> dict[str, Any]:
    return runtime.snapshot()


@app.post("/api/hls/prefetch/{camera_id}", status_code=202)
async def prefetch_camera_hls(camera_id: str) -> dict[str, bool]:
    if runtime._hls_client is None or runtime._caltrans is None:
        return {"ok": False}
    cam = runtime._caltrans.cameras.get(camera_id)
    if cam is None or not cam.hls_url:
        return {"ok": False}
    runtime._hls_client.schedule_prefetch(cam.hls_url)
    return {"ok": True}


@app.get("/api/hls/{hls_path:path}")
async def proxy_caltrans_hls(hls_path: str) -> Response:
    if runtime._hls_client is None:
        raise HTTPException(status_code=503, detail="HLS proxy not ready")
    if not hls_path.startswith("D7/") or ".." in hls_path:
        raise HTTPException(status_code=400, detail="Invalid HLS path")

    res = await runtime._hls_client.fetch_hls(hls_path)
    if res is None:
        raise HTTPException(status_code=502, detail="Unable to reach Caltrans HLS")
    content, media_type = res
    cache_hdr = "no-store, max-age=0" if hls_path.endswith(".m3u8") else "public, max-age=30"
    return Response(content=content, media_type=media_type, headers={"Cache-Control": cache_hdr})


@app.get("/api/camera/{camera_id}/snapshot")
async def get_camera_snapshot(camera_id: str) -> Response:
    if runtime._caltrans is None:
        raise HTTPException(status_code=503, detail="Feed not ready")
    data = await runtime._caltrans.fetch_live_snapshot(camera_id)
    if not data:
        raise HTTPException(status_code=502, detail="Unable to fetch live camera frame")
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@app.get("/api/captures/{capture_id}.jpg")
async def get_capture_image(capture_id: str) -> Response:
    if runtime._caltrans is None:
        raise HTTPException(status_code=503, detail="Feed not ready")
    data = runtime._caltrans.captures.get(capture_id)
    if not data:
        raise HTTPException(status_code=404, detail="Capture not found")
    return Response(content=data, media_type="image/jpeg")


@app.get("/api/calibrations")
async def get_calibrations() -> dict[str, Any]:
    if runtime._calibrator is None:
        return {"stats": {"enabled": False}, "items": []}
    return {
        "stats": runtime._calibrator.stats(),
        "items": [c.to_dict() for c in runtime._calibrator.list_all()],
    }


@app.post("/api/camera/{camera_id}/recalibrate")
async def recalibrate_camera(camera_id: str) -> dict[str, Any]:
    return await runtime.recalibrate_camera(camera_id)


@app.post("/api/agent/ask")
async def agent_ask(body: AgentAskBody) -> dict[str, Any]:
    if runtime._agent is None or not runtime._agent.enabled:
        raise HTTPException(status_code=503, detail="Agent unavailable (no GEMINI_API_KEY)")
    result = await runtime._agent.ask(body.question)
    return {"result": result, "state": runtime.snapshot()}


@app.post("/api/camera/{camera_id}/inspect")
async def inspect_camera(camera_id: str, body: InspectRequestBody) -> dict[str, Any]:
    result = await runtime.inspect_camera(camera_id, body.reason)
    return {"task_result": result, "state": runtime.snapshot()}


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    runtime._websockets.add(ws)
    try:
        await ws.send_json(runtime.snapshot())
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        runtime._websockets.discard(ws)


if FRONTEND_DIST_DIR.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIST_DIR), html=True), name="frontend")
