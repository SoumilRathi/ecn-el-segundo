"""Multimodal Picogrid ECN Operator Agent (`gemini-4-hydrogen`).

Runs as its own decoupled `ECNClient` (`ecn-agent`) over Picogrid's ECN:
- Reads live world state from `LiveWorldMemory` (populated strictly via `entities.watch`)
- Dispatches real typed `inspect_camera` ECN tasks (`tasks.send`) and inspects the live JPEG frames
- Returns concise plain-English briefs with structured ECN tool-call traces & clickable citations
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
import os
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any
from uuid import UUID

from google import genai
from google.genai import types
from picogrid_ecn_client import ECNClient, ECNConfig, TaskMode
from picogrid_ecn_client.exceptions import ECNClientError
from PIL import Image

from .calibration import DEFAULT_MODEL
from .contracts import (
    AGENT_INTEGRATION,
    CCTV_INTEGRATION,
    INSPECT_CAMERA_COMMAND,
    InspectCameraRequest,
    InspectCameraResult,
)
from .memory import LiveWorldMemory

ConfigFactory = Callable[[str], ECNConfig]


def _resize_frame_jpeg(raw: bytes, max_width: int = 768) -> bytes:
    im = Image.open(io.BytesIO(raw)).convert("RGB")
    if im.width > max_width:
        h = max(1, int(max_width * im.height / max(1, im.width)))
        im = im.resize((max_width, h), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


_TOOL_DECLARATIONS = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="list_cameras",
            description=(
                "List live HD traffic cameras currently registered on Picogrid ECN. "
                "Optionally filter by route substring (e.g. 'I-105', 'I-405', 'I-110', 'I-10') "
                "or max distance from El Segundo in km."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "route": {
                        "type": "string",
                        "description": "Optional route filter like 'I-105' or 'I-405'.",
                    },
                    "max_distance_km": {
                        "type": "number",
                        "description": "Optional max distance from El Segundo in km.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max cameras to return (default 15, max 40).",
                    },
                },
            },
        ),
        types.FunctionDeclaration(
            name="list_airspace",
            description=(
                "List live ADS-B aircraft and helicopters tracked on Picogrid ECN around El Segundo / LAX."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "helicopters_only": {
                        "type": "boolean",
                        "description": "If true, return only helicopters / rotorcraft.",
                    },
                    "airborne_only": {
                        "type": "boolean",
                        "description": "If true, exclude aircraft on the ground.",
                    },
                    "max_altitude_ft": {
                        "type": "integer",
                        "description": "Optional max altitude filter in feet.",
                    },
                },
            },
        ),
        types.FunctionDeclaration(
            name="list_alerts",
            description="List active roadway closure alerts currently on Picogrid ECN.",
            parameters_json_schema={"type": "object", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="inspect_cameras",
            description=(
                "Dispatch real typed Picogrid ECN `inspect_camera` tasks to 1 to 4 camera_ids in parallel. "
                "Captures fresh live JPEG frames and returns them so you can visually inspect traffic, "
                "weather, incidents, emergency vehicles, or ground conditions directly."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "camera_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "maxItems": 4,
                        "description": "Up to 4 camera_id values from list_cameras.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Short reason logged in the Picogrid ECN task request.",
                    },
                },
                "required": ["camera_ids", "reason"],
            },
        ),
    ]
)

_SYSTEM_PROMPT = (
    "You are a live multi-sensor operator running on Picogrid's Edge Control Network (ECN) "
    "around El Segundo, LAX, and Los Angeles.\n"
    "Rules:\n"
    "- Never invent or guess visual observations. Always call `inspect_cameras` to actually look at live frames "
    "before making any claim about traffic, congestion, vehicles, weather, or roadway conditions.\n"
    "- Keep responses concise, plain English, and factual (typically 2-5 short sentences or clean bullet points). "
    "No corporate jargon, no filler.\n"
    "- Only inspect the 2-4 most relevant cameras for a query so latency stays snappy.\n"
    "- Reference exact camera names and aircraft callsigns from the live ECN tools."
)


class OperatorAgent:
    """Decoupled Picogrid ECN multimodal query agent."""

    def __init__(
        self,
        config_factory: ConfigFactory,
        memory: LiveWorldMemory,
        *,
        model: str = DEFAULT_MODEL,
    ) -> None:
        self._config_factory = config_factory
        self._memory = memory
        self.model = model

        self._client: ECNClient | None = None
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        self._genai = genai.Client(api_key=api_key) if api_key else None
        self.total_queries: int = 0

    @property
    def enabled(self) -> bool:
        return self._genai is not None

    async def start(self) -> None:
        self._client = ECNClient(self._config_factory(AGENT_INTEGRATION))
        await self._client.start()

    async def close(self) -> None:
        if self._client is not None:
            with suppress(ECNClientError):
                await self._client.close()
            self._client = None

    async def _dispatch_inspect_camera(
        self, camera_id: str, reason: str
    ) -> tuple[dict[str, Any], bytes | None]:
        """Dispatch a real typed Picogrid ECN `inspect_camera` task and return result + JPEG."""

        assert self._client is not None
        cam = self._memory.get_camera(camera_id)
        if cam is None:
            return {"camera_id": camera_id, "ok": False, "error": "Unknown camera_id"}, None

        req = InspectCameraRequest(reason=reason[:200])
        try:
            res = await self._client.tasks.send(
                target_integration=CCTV_INTEGRATION,
                target_entity_id=UUID(cam["entity_id"]),
                command=INSPECT_CAMERA_COMMAND,
                request=req,
                result_model=InspectCameraResult,
                mode=TaskMode.COMPLETE,
                timeout=12.0,
            )
            assert isinstance(res.data, InspectCameraResult)
            # The frame arrives inside the ECN task result, not from the camera feed's memory.
            try:
                raw = base64.b64decode(res.data.image_jpeg_b64, validate=True) or None
            except (binascii.Error, ValueError):
                raw = None
            return (
                {
                    "ok": bool(raw),
                    "camera_id": cam["camera_id"],
                    "name": cam["name"],
                    "route": cam["route"],
                    "bearing_deg": cam["bearing_deg"],
                    "distance_km": cam["distance_km"],
                    "lat": cam["lat"],
                    "lon": cam["lon"],
                    "capture_id": res.data.capture_id,
                    "image_url": f"/api/captures/{res.data.capture_id}.jpg",
                    "captured_at": res.data.captured_at.isoformat(),
                    "message": res.data.message,
                },
                raw,
            )
        except ECNClientError as exc:
            return {"camera_id": camera_id, "ok": False, "error": exc.message}, None

    async def ask(self, question: str) -> dict[str, Any]:
        if self._genai is None or self._client is None:
            raise RuntimeError("Agent unavailable (GEMINI_API_KEY not configured)")

        t0 = time.perf_counter()
        contents: list[types.Content] = [
            types.Content(role="user", parts=[types.Part.from_text(text=question.strip())])
        ]
        tool_calls: list[dict[str, str]] = []
        cited_cameras: dict[str, dict[str, Any]] = {}
        cited_aircraft: dict[str, dict[str, Any]] = {}
        final_text = ""

        config = types.GenerateContentConfig(
            system_instruction=_SYSTEM_PROMPT,
            tools=[_TOOL_DECLARATIONS],
            temperature=0.2,
            thinking_config=types.ThinkingConfig(thinking_level="LOW"),
        )

        for _step in range(5):
            resp = await asyncio.to_thread(
                self._genai.models.generate_content,
                model=self.model,
                contents=contents,
                config=config,
            )

            cand = resp.candidates[0] if resp.candidates else None
            if cand is None or cand.content is None:
                break
            contents.append(cand.content)

            fn_calls = [p.function_call for p in (cand.content.parts or []) if p.function_call]
            if not fn_calls:
                final_text = (resp.text or "").strip()
                break

            fn_response_parts: list[types.Part] = []
            captured_frames: list[tuple[str, bytes]] = []

            for fc in fn_calls:
                fname = fc.name or ""
                args = dict(fc.args or {})

                if fname == "list_cameras":
                    route_q = str(args.get("route") or "").strip().lower()
                    max_dist = args.get("max_distance_km")
                    limit = min(40, max(1, int(args.get("limit") or 15)))
                    cams = self._memory.get_cameras()
                    if route_q:
                        cams = [
                            c
                            for c in cams
                            if route_q in c["route"].lower() or route_q in c["name"].lower()
                        ]
                    if max_dist is not None:
                        cams = [c for c in cams if c["distance_km"] <= float(max_dist)]
                    trimmed = [
                        {
                            "camera_id": c["camera_id"],
                            "name": c["name"],
                            "route": c["route"],
                            "distance_km": c["distance_km"],
                            "bearing_deg": c["bearing_deg"],
                            "calibrated": c["calibrated"],
                            "lat": c["lat"],
                            "lon": c["lon"],
                        }
                        for c in cams[:limit]
                    ]
                    scope = f" on {args['route']}" if route_q else ""
                    tool_calls.append(
                        {
                            "tool": "list_cameras",
                            "kind": "ecn_read",
                            "summary": f"ECN sensors{scope} ({len(trimmed)})",
                        }
                    )
                    fn_response_parts.append(
                        types.Part.from_function_response(
                            name=fname, response={"cameras": trimmed, "total_available": len(cams)}
                        )
                    )

                elif fname == "list_airspace":
                    ac = self._memory.get_live_aircraft()
                    if args.get("helicopters_only"):
                        ac = [a for a in ac if a["is_helicopter"]]
                    if args.get("airborne_only"):
                        ac = [a for a in ac if not a["on_ground"]]
                    if args.get("max_altitude_ft") is not None:
                        lim_alt = float(args["max_altitude_ft"])
                        ac = [a for a in ac if a["altitude_ft"] <= lim_alt]
                    trimmed = [
                        {
                            "hex": a["hex"],
                            "callsign": a["callsign"],
                            "description": a["description"] or a["aircraft_type"],
                            "is_helicopter": a["is_helicopter"],
                            "on_ground": a["on_ground"],
                            "altitude_ft": a["altitude_ft"],
                            "ground_speed_kts": a["ground_speed_kts"],
                            "heading_deg": a["heading_deg"],
                            "lat": a["lat"],
                            "lon": a["lon"],
                        }
                        for a in ac[:25]
                    ]
                    for a in trimmed:
                        if a["is_helicopter"] or len(trimmed) <= 6:
                            cited_aircraft[a["hex"]] = {
                                "hex": a["hex"],
                                "callsign": a["callsign"],
                                "is_helicopter": a["is_helicopter"],
                            }
                    kind_lbl = "helicopters" if args.get("helicopters_only") else "tracks"
                    tool_calls.append(
                        {
                            "tool": "list_airspace",
                            "kind": "ecn_read",
                            "summary": f"ECN airspace ({len(trimmed)} {kind_lbl})",
                        }
                    )
                    fn_response_parts.append(
                        types.Part.from_function_response(
                            name=fname, response={"aircraft": trimmed, "total_tracked": len(ac)}
                        )
                    )

                elif fname == "list_alerts":
                    alerts = self._memory.get_alerts()
                    tool_calls.append(
                        {
                            "tool": "list_alerts",
                            "kind": "ecn_read",
                            "summary": f"ECN alerts ({len(alerts)})",
                        }
                    )
                    fn_response_parts.append(
                        types.Part.from_function_response(name=fname, response={"alerts": alerts})
                    )

                elif fname == "inspect_cameras":
                    cam_ids = [str(cid) for cid in (args.get("camera_ids") or [])][:4]
                    reason = str(args.get("reason") or "Operator visual inspection")
                    results = await asyncio.gather(
                        *(self._dispatch_inspect_camera(cid, reason) for cid in cam_ids)
                    )
                    meta_list: list[dict[str, Any]] = []
                    for meta, raw in results:
                        meta_list.append(meta)
                        if meta.get("ok") and raw:
                            cited_cameras[meta["camera_id"]] = {
                                "camera_id": meta["camera_id"],
                                "name": meta["name"],
                                "capture_id": meta["capture_id"],
                                "image_url": meta["image_url"],
                            }
                            captured_frames.append((f"{meta['name']} ({meta['camera_id']})", raw))
                            tool_calls.append(
                                {
                                    "tool": "inspect_camera",
                                    "kind": "ecn_task",
                                    "summary": f"ECN task · {meta['name']}",
                                }
                            )
                    fn_response_parts.append(
                        types.Part.from_function_response(
                            name=fname,
                            response={
                                "captures": meta_list,
                                "note": "Live captured JPEG frames are attached below for visual inspection.",
                            },
                        )
                    )

                else:
                    fn_response_parts.append(
                        types.Part.from_function_response(
                            name=fname, response={"error": f"Unknown tool: {fname}"}
                        )
                    )

            user_parts = list(fn_response_parts)
            if captured_frames:
                user_parts.append(
                    types.Part.from_text(
                        text=(
                            "Here are the live JPEG frames captured from the Picogrid ECN "
                            "`inspect_camera` tasks above. Inspect them carefully to answer."
                        )
                    )
                )
                for label, raw in captured_frames:
                    user_parts.append(types.Part.from_text(text=f"Camera frame — {label}:"))
                    user_parts.append(
                        types.Part.from_bytes(
                            data=_resize_frame_jpeg(raw), mime_type="image/jpeg"
                        )
                    )
            contents.append(types.Content(role="user", parts=user_parts))

        mentioned_aircraft = [
            ac
            for ac in cited_aircraft.values()
            if ac["callsign"].upper() in final_text.upper()
        ][:4]

        self.total_queries += 1
        return {
            "answer": final_text or "No actionable result returned.",
            "tool_calls": tool_calls,
            "cited_cameras": list(cited_cameras.values()),
            "cited_aircraft": mentioned_aircraft,
            "latency_s": round(time.perf_counter() - t0, 2),
        }
