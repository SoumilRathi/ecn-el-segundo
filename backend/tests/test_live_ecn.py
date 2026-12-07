"""End-to-end verification of real live El Segundo Caltrans + ADS-B Picogrid ECN feeds."""

from __future__ import annotations

import asyncio

import pytest

from ecn_el_segundo.server import LiveECNRuntime


@pytest.mark.asyncio
async def test_live_el_segundo_ecn_feeds_and_camera_task() -> None:
    """Verify real Caltrans cameras, live LAX/El Segundo aircraft, and typed camera tasking."""

    rt = LiveECNRuntime(enable_calibration=False)
    await rt.start()
    try:
        await asyncio.sleep(0.25)
        snap = rt.snapshot()

        assert snap["ecn"]["active_connections"] >= 5
        assert snap["ecn"]["messages_ingested"] > 0

        cameras = snap["cameras"]
        assert len(cameras) >= 4
        assert all("bearing_deg" in c for c in cameras)
        assert "agent" in snap

        # Dispatch real typed Picogrid ECN `inspect_camera` task on the closest camera
        first_cam = cameras[0]
        res = await rt.inspect_camera(first_cam["camera_id"], "Integration test capture")
        assert res["ok"] is True
        assert res["camera_id"] == first_cam["camera_id"]

        snap_after = rt.snapshot()
        assert len(snap_after["captures"]) >= 1
    finally:
        await rt.stop()
