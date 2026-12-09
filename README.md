# ECN El Segundo (built on Picogrid)

[![Live map of El Segundo with freeway camera view cones, aircraft around LAX, and a live camera feed](docs/screenshot.jpg)](https://ecn-el-segundo.fly.dev)

A live map of El Segundo and the LA basin that pulls public highway cameras, aircraft, and road closures through [Picogrid's ECN Python SDK](https://github.com/picogrid/ecn-sdk-python) (`picogrid-ecn-client` 0.2.0).

**Live:** https://ecn-el-segundo.fly.dev

I built this to learn the SDK by using it on real data instead of toy examples.

## What's real and what isn't

- **Real:** every feed. About 40 Caltrans District 7 cameras with live video, aircraft near LAX from ADS-B, and Caltrans road closures.
- **Not real:** the network. Everything runs on `MockECN`, the test broker that ships with the SDK, because I don't have access to a real ECN deployment. Each feed is a separate `ECNClient`, so pointing them at a real broker is a config change.

## How it works

Each source is its own ECN client. Cameras publish `SENSOR` entities, aircraft publish `TRACK` entities, and road closures publish `ALERT` entities. A separate client watches the bus with `entities.watch()`, stores the current state in SQLite, and the web UI reads from that.

```text
caltrans-d7-cctv       -- SENSOR, handles inspect_camera tasks --+
caltrans-d7-incidents  -- ALERT ----------------------------------+--> MockECN --> ecn-memory --> FastAPI + map UI
adsb-el-segundo        -- TRACK ----------------------------------+
ecn-agent              -- sends inspect_camera tasks -------------+
```

## The two problems worth reading about

**Public cameras don't say which way they point.** Caltrans gives each camera a location and a direction like "South", but that direction belongs to the highway, not the lens. To fix this, the calibration step ([`calibration.py`](backend/ecn_el_segundo/calibration.py)) shows a vision model one live frame next to a north-up satellite image of the same spot with a compass overlay, and asks which way the camera faces. Of the 39 calibrated cameras that have a direction label, 24 point more than 45° away from it, and 15 face roughly the opposite way. The result goes back onto each camera's ECN entity as `Location.bearing`, which is what draws the view cones on the map. Calibrations are saved, so this runs once per camera.

**The Caltrans video server is flaky.** `wzmedia.dot.ca.gov` resolves to several IP addresses, and some of them silently drop connections, so a browser can hang for 30 to 60 seconds before video starts. The proxy ([`hls_proxy.py`](backend/ecn_el_segundo/hls_proxy.py)) tests each address, uses the fastest one that answers, and keeps TLS verification against the real hostname. It also starts loading a camera's video when you hover over it.

## The ask bar

Press `⌘K` and ask something like "how's traffic on I-105 right now?" An agent reads the current state, sends `inspect_camera` tasks over ECN to the relevant cameras, looks at the frames that come back, and answers with links to the cameras it used. This needs a `GEMINI_API_KEY`.

## Run it locally

You need Python 3.12+, [`uv`](https://docs.astral.sh/uv/), and Node 20+. `ffmpeg` is optional; the server uses it to grab frames when a camera's still image times out.

```bash
cd frontend && npm ci && npm run build && cd ..
cd backend
export GEMINI_API_KEY="..."   # optional, only for the ask bar and new calibrations
uv sync
uv run uvicorn ecn_el_segundo.server:app --port 8000
```

Then open http://127.0.0.1:8000. Without an API key, the map, video, aircraft, and the saved camera calibrations all still work.

Tests: `cd backend && uv run pytest && uv run ruff check .`
