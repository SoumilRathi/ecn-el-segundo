import { useEffect, useMemo, useRef, useState } from "react";
import maplibregl from "maplibre-gl";
import type { GeoJSONSource } from "maplibre-gl";
import type { FeatureCollection, LineString, Point, Polygon } from "geojson";
import CommandBar from "./CommandBar";
import LiveVideoPlayer from "./LiveVideoPlayer";
import type { LiveAircraft, LiveCamera, LiveECNState } from "./types";

const TACTICAL_MAP_STYLE: maplibregl.StyleSpecification = {
  version: 8,
  glyphs: "https://tiles.openfreemap.org/fonts/{fontstack}/{range}.pbf",
  sources: {
    "esri-sat": {
      type: "raster",
      tiles: [
        "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
      ],
      tileSize: 256,
      maxzoom: 19,
    },
    "esri-dark": {
      type: "raster",
      tiles: [
        "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}",
      ],
      tileSize: 256,
      maxzoom: 16,
    },
    "esri-roads": {
      type: "raster",
      tiles: [
        "https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Transportation/MapServer/tile/{z}/{y}/{x}",
      ],
      tileSize: 256,
      maxzoom: 19,
    },
  },
  layers: [
    {
      id: "basemap-sat",
      type: "raster",
      source: "esri-sat",
      paint: {
        "raster-saturation": -0.68,
        "raster-brightness-max": 0.5,
        "raster-contrast": 0.16,
      },
    },
    {
      id: "basemap-dark",
      type: "raster",
      source: "esri-dark",
      layout: { visibility: "none" },
      paint: {
        "raster-brightness-max": 0.82,
        "raster-contrast": 0.15,
      },
    },
    {
      id: "basemap-roads",
      type: "raster",
      source: "esri-roads",
      paint: {
        "raster-opacity": 0.52,
      },
    },
  ],
};

function cameraConeCoordinates(
  lat: number,
  lon: number,
  bearingDeg: number,
  rangeM = 480,
  fovDeg = 52,
): [number, number][][] {
  const latRad = (lat * Math.PI) / 180;
  const mPerDegLat = 111320;
  const mPerDegLon = 111320 * Math.cos(latRad);
  const start = bearingDeg - fovDeg / 2;
  const steps = 14;
  const ring: [number, number][] = [[lon, lat]];
  for (let i = 0; i <= steps; i++) {
    const az = ((start + (fovDeg * i) / steps) * Math.PI) / 180;
    const dLat = (rangeM * Math.cos(az)) / mPerDegLat;
    const dLon = (rangeM * Math.sin(az)) / mPerDegLon;
    ring.push([lon + dLon, lat + dLat]);
  }
  ring.push([lon, lat]);
  return [ring];
}

function forwardHeadingSegment(ac: LiveAircraft): [number, number][] {
  const latRad = (ac.lat * Math.PI) / 180;
  const mPerDegLat = 111320;
  const mPerDegLon = 111320 * Math.cos(latRad);
  const speedMps = ac.ground_speed_kts * 0.514444;
  const distM = Math.min(7500, Math.max(1600, speedMps * 75));
  const az = (ac.heading_deg * Math.PI) / 180;
  const endLat = ac.lat + (distM * Math.cos(az)) / mPerDegLat;
  const endLon = ac.lon + (distM * Math.sin(az)) / mPerDegLon;
  return [
    [ac.lon, ac.lat],
    [endLon, endLat],
  ];
}

function compassLabel(deg: number): string {
  const dirs = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"];
  return dirs[Math.round(((deg % 360) / 45)) % 8];
}

function formatPacificTime(): string {
  return new Intl.DateTimeFormat("en-US", {
    timeZone: "America/Los_Angeles",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(new Date());
}

export default function App() {
  const mapDivRef = useRef<HTMLDivElement | null>(null);
  const mapRef = useRef<maplibregl.Map | null>(null);
  const acMarkersRef = useRef<Map<string, maplibregl.Marker>>(new Map());
  const camerasByIdRef = useRef<Map<string, LiveCamera>>(new Map());
  const prefetchTimerRef = useRef<number | null>(null);

  const [mapReady, setMapReady] = useState(false);
  const [basemap, setBasemap] = useState<"sat" | "dark">("sat");
  const [state, setState] = useState<LiveECNState | null>(null);
  const [pacificTime, setPacificTime] = useState(() => formatPacificTime());
  const [showAbout, setShowAbout] = useState(false);
  const aboutClusterRef = useRef<HTMLDivElement | null>(null);
  const [activeTab, setActiveTab] = useState<"cameras" | "airspace">("cameras");
  const [selectedCameraId, setSelectedCameraId] = useState<string | null>(null);
  const [hoveredCameraId, setHoveredCameraId] = useState<string | null>(null);
  const [selectedAircraftHex, setSelectedAircraftHex] = useState<string | null>(null);
  const [capturing, setCapturing] = useState(false);
  const [captureNote, setCaptureNote] = useState<string | null>(null);
  const [thumbTick, setThumbTick] = useState(() => Date.now());

  // Live Pacific clock + periodic grid thumbnail refresh (every 20s)
  useEffect(() => {
    const t1 = window.setInterval(() => setPacificTime(formatPacificTime()), 1000);
    const t2 = window.setInterval(() => setThumbTick(Date.now()), 20000);
    return () => {
      window.clearInterval(t1);
      window.clearInterval(t2);
    };
  }, []);

  // Close the About card on any click outside it, or on Escape
  useEffect(() => {
    if (!showAbout) return;
    const onPointerDown = (e: PointerEvent) => {
      if (!aboutClusterRef.current?.contains(e.target as Node)) setShowAbout(false);
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setShowAbout(false);
    };
    document.addEventListener("pointerdown", onPointerDown, true);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown, true);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [showAbout]);

  // Connect to live Picogrid ECN backend
  useEffect(() => {
    let alive = true;
    fetch("/api/state")
      .then((r) => r.json())
      .then((data: LiveECNState) => {
        if (!alive) return;
        setState(data);
      })
      .catch(() => {});

    const proto = window.location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${proto}://${window.location.host}/ws`);
    ws.onmessage = (ev) => {
      if (!alive) return;
      try {
        const data = JSON.parse(ev.data) as LiveECNState;
        setState(data);
      } catch {
        // ignore malformed frame
      }
    };
    return () => {
      alive = false;
      ws.close();
    };
  }, []);

  // Initialize full-bleed MapLibre map centered on El Segundo / LAX / South Bay
  useEffect(() => {
    if (!mapDivRef.current || mapRef.current) return;
    const map = new maplibregl.Map({
      container: mapDivRef.current,
      style: TACTICAL_MAP_STYLE,
      center: [-118.378, 33.924],
      zoom: 12.8,
      attributionControl: false,
    });

    map.on("load", () => {
      const emptyFC = { type: "FeatureCollection" as const, features: [] };
      map.addSource("camera-cones-outer", { type: "geojson", data: emptyFC });
      map.addSource("camera-cones-inner", { type: "geojson", data: emptyFC });
      map.addSource("camera-points", { type: "geojson", data: emptyFC });
      map.addSource("aircraft-vector", { type: "geojson", data: emptyFC });
      map.addSource("road-alerts", { type: "geojson", data: emptyFC });

      // Two-step borderless ice-blue optical beam cones (only shown for calibrated cameras)
      map.addLayer({
        id: "camera-cones-outer-fill",
        type: "fill",
        source: "camera-cones-outer",
        paint: {
          "fill-color": "#7dd3fc",
          "fill-opacity": [
            "case",
            ["get", "selected"],
            0.28,
            ["get", "hovered"],
            0.23,
            0.17,
          ],
        },
      });

      map.addLayer({
        id: "camera-cones-inner-fill",
        type: "fill",
        source: "camera-cones-inner",
        paint: {
          "fill-color": "#bae6fd",
          "fill-opacity": [
            "case",
            ["get", "selected"],
            0.2,
            ["get", "hovered"],
            0.16,
            0.12,
          ],
        },
      });

      // Clean uniform dashed forward heading vector for selected airborne aircraft
      map.addLayer({
        id: "aircraft-vector-line",
        type: "line",
        source: "aircraft-vector",
        paint: {
          "line-color": ["case", ["get", "is_helicopter"], "#fbbf24", "#f4f4f5"],
          "line-width": 1.6,
          "line-opacity": 0.72,
          "line-dasharray": [2.5, 3],
        },
      });

      // Soft dark backdrop so ice-blue dots separate cleanly from tan freeways without a hard border
      map.addLayer({
        id: "camera-shadow",
        type: "circle",
        source: "camera-points",
        paint: {
          "circle-radius": [
            "case",
            ["get", "selected"],
            14,
            ["get", "hovered"],
            12,
            10,
          ],
          "circle-color": "#09090b",
          "circle-opacity": 0.6,
          "circle-blur": 0.65,
        },
      });

      // Option 2 selection: pure luminous ice-blue bloom (no white fill / blue outline)
      map.addLayer({
        id: "camera-halo",
        type: "circle",
        source: "camera-points",
        paint: {
          "circle-radius": [
            "case",
            ["get", "selected"],
            22,
            ["get", "hovered"],
            15,
            11,
          ],
          "circle-color": ["case", ["get", "selected"], "#38bdf8", "#7dd3fc"],
          "circle-opacity": [
            "case",
            ["get", "selected"],
            0.46,
            ["get", "hovered"],
            0.24,
            0.13,
          ],
          "circle-blur": ["case", ["get", "selected"], 0.85, 0.65],
        },
      });

      map.addLayer({
        id: "camera-dot",
        type: "circle",
        source: "camera-points",
        paint: {
          "circle-radius": [
            "case",
            ["get", "selected"],
            6.5,
            ["get", "hovered"],
            5.7,
            5.0,
          ],
          "circle-color": [
            "case",
            ["get", "selected"],
            "#38bdf8",
            ["get", "hovered"],
            "#bae6fd",
            "#7dd3fc",
          ],
        },
      });

      // Collision-aware concise map labels (never overlap when zoomed out)
      map.addLayer({
        id: "camera-labels",
        type: "symbol",
        source: "camera-points",
        layout: {
          "text-field": ["get", "short_name"],
          "text-font": ["Noto Sans Regular"],
          "text-size": 11,
          "text-offset": [0, 1.2],
          "text-anchor": "top",
          "text-allow-overlap": false,
          "text-padding": 6,
          "symbol-sort-key": ["case", ["get", "selected"], 0, 1],
        },
        paint: {
          "text-color": [
            "case",
            ["any", ["get", "selected"], ["get", "hovered"]],
            "#ffffff",
            "rgba(244, 244, 245, 0.8)",
          ],
          "text-halo-color": "rgba(9, 9, 11, 0.9)",
          "text-halo-width": 1.6,
          "text-halo-blur": 0.5,
        },
      });

      // Invisible generous hit target for effortless click & hover
      map.addLayer({
        id: "camera-hit",
        type: "circle",
        source: "camera-points",
        paint: {
          "circle-radius": 16,
          "circle-opacity": 0,
        },
      });

      map.addLayer({
        id: "road-alerts-dot",
        type: "circle",
        source: "road-alerts",
        paint: {
          "circle-radius": ["case", ["get", "is_agent"], 6.5, 4],
          "circle-color": ["case", ["get", "is_agent"], "#f87171", "#fbbf24"],
          "circle-opacity": ["case", ["get", "is_agent"], 0.92, 0.65],
          "circle-stroke-width": ["case", ["get", "is_agent"], 2, 0],
          "circle-stroke-color": "rgba(248, 113, 113, 0.35)",
        },
      });

      map.on("mouseenter", "camera-hit", (ev) => {
        map.getCanvas().style.cursor = "pointer";
        const id = ev.features?.[0]?.properties?.camera_id;
        if (typeof id === "string") setHoveredCameraId(id);
      });
      map.on("mousemove", "camera-hit", (ev) => {
        const id = ev.features?.[0]?.properties?.camera_id;
        if (typeof id === "string") setHoveredCameraId(id);
      });
      map.on("mouseleave", "camera-hit", () => {
        map.getCanvas().style.cursor = "";
        setHoveredCameraId(null);
      });
      map.on("click", "camera-hit", (ev) => {
        const id = ev.features?.[0]?.properties?.camera_id;
        if (typeof id !== "string") return;
        const cam = camerasByIdRef.current.get(id);
        setSelectedCameraId(id);
        setActiveTab("cameras");
        setCaptureNote(null);
        if (cam) {
          map.flyTo({
            center: [cam.lon + 0.006, cam.lat],
            zoom: Math.max(map.getZoom(), 13.6),
            duration: 450,
          });
        }
      });

      setMapReady(true);
    });

    mapRef.current = map;
    return () => {
      acMarkersRef.current.forEach((m) => m.remove());
      acMarkersRef.current.clear();
      map.remove();
      mapRef.current = null;
      setMapReady(false);
    };
  }, []);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !mapReady) return;
    map.setLayoutProperty("basemap-sat", "visibility", basemap === "sat" ? "visible" : "none");
    map.setLayoutProperty("basemap-dark", "visibility", basemap === "dark" ? "visible" : "none");
  }, [basemap, mapReady]);

  const selectedAircraft: LiveAircraft | null = useMemo(() => {
    if (!state || !selectedAircraftHex) return null;
    return state.aircraft.find((a) => a.hex === selectedAircraftHex) ?? null;
  }, [state, selectedAircraftHex]);

  function schedulePrefetch(cameraId: string) {
    if (cameraId === selectedCameraId) return;
    if (prefetchTimerRef.current !== null) {
      window.clearTimeout(prefetchTimerRef.current);
    }
    prefetchTimerRef.current = window.setTimeout(() => {
      void fetch(`/api/hls/prefetch/${encodeURIComponent(cameraId)}`, { method: "POST" }).catch(
        () => {},
      );
    }, 120);
  }

  // Hover-prefetch when cursor rests on a camera dot on the map
  useEffect(() => {
    if (!hoveredCameraId) return;
    schedulePrefetch(hoveredCameraId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hoveredCameraId]);

  // Sync real live cameras, cones, selected aircraft heading vector, and road closures
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !mapReady || !state) return;

    camerasByIdRef.current = new Map(state.cameras.map((c) => [c.camera_id, c]));

    // 1. Calibrated optical beam camera FOV cones (gated to verified high/medium confidence)
    const calibratedCams = state.cameras.filter(
      (cam) =>
        cam.calibrated &&
        cam.bearing_deg !== null &&
        cam.calibration_confidence !== "low",
    );
    const outerConesFC: FeatureCollection<Polygon> = {
      type: "FeatureCollection",
      features: calibratedCams.map((cam) => ({
        type: "Feature",
        properties: {
          camera_id: cam.camera_id,
          selected: cam.camera_id === selectedCameraId,
          hovered: cam.camera_id === hoveredCameraId,
        },
        geometry: {
          type: "Polygon",
          coordinates: cameraConeCoordinates(
            cam.lat,
            cam.lon,
            cam.bearing_deg as number,
            720,
            cam.fov_deg || 50,
          ),
        },
      })),
    };
    const innerConesFC: FeatureCollection<Polygon> = {
      type: "FeatureCollection",
      features: calibratedCams.map((cam) => ({
        type: "Feature",
        properties: {
          camera_id: cam.camera_id,
          selected: cam.camera_id === selectedCameraId,
          hovered: cam.camera_id === hoveredCameraId,
        },
        geometry: {
          type: "Polygon",
          coordinates: cameraConeCoordinates(
            cam.lat,
            cam.lon,
            cam.bearing_deg as number,
            340,
            cam.fov_deg || 50,
          ),
        },
      })),
    };
    (map.getSource("camera-cones-outer") as GeoJSONSource | undefined)?.setData(outerConesFC);
    (map.getSource("camera-cones-inner") as GeoJSONSource | undefined)?.setData(innerConesFC);

    // 2. Pixel-locked WebGL camera dots + collision-aware short labels
    const camPointsFC: FeatureCollection<Point> = {
      type: "FeatureCollection",
      features: state.cameras.map((cam) => ({
        type: "Feature",
        properties: {
          camera_id: cam.camera_id,
          short_name: cam.short_name || cam.name,
          selected: cam.camera_id === selectedCameraId,
          hovered: cam.camera_id === hoveredCameraId,
        },
        geometry: {
          type: "Point",
          coordinates: [cam.lon, cam.lat],
        },
      })),
    };
    (map.getSource("camera-points") as GeoJSONSource | undefined)?.setData(camPointsFC);

    // 3. Clean uniform dashed forward heading vector for selected airborne aircraft
    const selAc = selectedAircraftHex
      ? state.aircraft.find((a) => a.hex === selectedAircraftHex) ?? null
      : null;
    const vectorFC: FeatureCollection<LineString> = {
      type: "FeatureCollection",
      features:
        selAc && !selAc.on_ground && selAc.ground_speed_kts >= 25
          ? [
              {
                type: "Feature",
                properties: { hex: selAc.hex, is_helicopter: selAc.is_helicopter },
                geometry: {
                  type: "LineString",
                  coordinates: forwardHeadingSegment(selAc),
                },
              },
            ]
          : [],
    };
    (map.getSource("aircraft-vector") as GeoJSONSource | undefined)?.setData(vectorFC);

    // 4. Live Caltrans roadway closures + agent watch alerts
    const alertsFC: FeatureCollection<Point> = {
      type: "FeatureCollection",
      features: state.alerts.map((al) => ({
        type: "Feature",
        properties: {
          name: al.name,
          is_agent: al.integration === "ecn-agent",
        },
        geometry: { type: "Point", coordinates: [al.lon, al.lat] },
      })),
    };
    (map.getSource("road-alerts") as GeoJSONSource | undefined)?.setData(alertsFC);

    // 5. Live aircraft & helicopter markers
    const activeHexes = new Set(state.aircraft.map((a) => a.hex));
    for (const [hex, marker] of acMarkersRef.current.entries()) {
      if (!activeHexes.has(hex)) {
        marker.remove();
        acMarkersRef.current.delete(hex);
      }
    }
    for (const ac of state.aircraft) {
      let marker = acMarkersRef.current.get(ac.hex);
      if (!marker) {
        const outer = document.createElement("div");
        outer.className = "gt-marker-outer";
        const wrap = document.createElement("div");
        wrap.className = "gt-ac-marker";
        const arrow = document.createElement("div");
        arrow.className = "gt-ac-arrow";
        arrow.innerHTML = `<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><path d="M12 2L19 21L12 17L5 21L12 2Z"/></svg>`;
        const lbl = document.createElement("span");
        lbl.className = "gt-ac-label";
        wrap.appendChild(arrow);
        wrap.appendChild(lbl);
        outer.appendChild(wrap);
        outer.addEventListener("click", (ev) => {
          ev.stopPropagation();
          setSelectedAircraftHex(ac.hex);
          setActiveTab("airspace");
        });
        marker = new maplibregl.Marker({ element: outer, anchor: "left" })
          .setLngLat([ac.lon, ac.lat])
          .addTo(map);
        acMarkersRef.current.set(ac.hex, marker);
      } else {
        marker.setLngLat([ac.lon, ac.lat]);
      }

      const wrap = marker.getElement().firstElementChild as HTMLElement | null;
      if (wrap) {
        const cls = ["gt-ac-marker"];
        if (ac.is_helicopter) cls.push("heli");
        if (ac.hex === selectedAircraftHex) cls.push("selected");
        wrap.className = cls.join(" ");
        const arrow = wrap.firstElementChild as HTMLElement | null;
        if (arrow) {
          arrow.style.transform = `rotate(${Math.round(ac.heading_deg)}deg)`;
          arrow.style.color = ac.is_helicopter ? "#fbbf24" : "#f4f4f5";
        }
        const lbl = wrap.lastElementChild as HTMLElement | null;
        if (lbl) {
          lbl.textContent = ac.callsign;
        }
      }
    }
  }, [state, mapReady, selectedCameraId, hoveredCameraId, selectedAircraftHex]);

  const selectedCamera: LiveCamera | null = useMemo(() => {
    if (!state || !selectedCameraId) return null;
    return state.cameras.find((c) => c.camera_id === selectedCameraId) ?? null;
  }, [state, selectedCameraId]);

  function focusCameraById(cameraId: string) {
    setSelectedCameraId(cameraId);
    setActiveTab("cameras");
    setCaptureNote(null);
    const cam = state?.cameras.find((c) => c.camera_id === cameraId);
    if (cam) {
      mapRef.current?.flyTo({
        center: [cam.lon + 0.006, cam.lat],
        zoom: Math.max(mapRef.current?.getZoom() ?? 13.8, 13.8),
        duration: 500,
      });
    }
  }

  function focusAircraftByHex(hex: string) {
    setSelectedAircraftHex(hex);
    setActiveTab("airspace");
    const ac = state?.aircraft.find((a) => a.hex === hex);
    if (ac) {
      mapRef.current?.flyTo({
        center: [ac.lon + 0.015, ac.lat],
        zoom: 13.4,
        duration: 500,
      });
    }
  }

  async function captureCurrentCamera() {
    if (!selectedCamera) return;
    setCapturing(true);
    setCaptureNote(null);
    try {
      const res = await fetch(`/api/camera/${selectedCamera.camera_id}/inspect`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          reason: `Operator live capture on ${selectedCamera.name}`,
        }),
      });
      if (res.ok) {
        const body = await res.json();
        setState(body.state as LiveECNState);
        setCaptureNote(body.task_result?.message ?? "Captured via Picogrid ECN task.");
      }
    } finally {
      setCapturing(false);
    }
  }

  const hlsLiveCount = (state?.cameras ?? []).filter((c) => c.hls_live).length;
  const closureCount = (state?.alerts ?? []).filter(
    (a) => a.integration === "caltrans-d7-incidents",
  ).length;

  return (
    <div className="canvas-root">
      <div ref={mapDivRef} className="map-container" />
      <div className="map-vignette" />

      {/* Top-left: place, clock, and the About card */}
      <div className="identity-cluster" ref={aboutClusterRef}>
        <div className="identity-pill glass">
          <span className="identity-title">El Segundo</span>
          <span className="identity-time">{pacificTime} PT</span>
          <span className="hairline-v" />
          <button
            className={`about-trigger ${showAbout ? "active" : ""}`}
            onClick={() => setShowAbout((v) => !v)}
            aria-expanded={showAbout}
          >
            About
          </button>
        </div>

        {showAbout && (
          <div className="about-card glass">
            <p className="about-lede">
              A live map of El Segundo on Picogrid&rsquo;s ECN SDK. I built it to learn the SDK
              on real data.
            </p>

            <div className="about-section">
              <div className="about-label">
                <span>Running on a local MockECN broker</span>
                <span className="about-sdk">picogrid-ecn-client 0.2.0</span>
              </div>
              <ul className="about-clients">
                <li>
                  <code>caltrans-d7-cctv</code>
                  <span>{state ? `${state.cameras.length} cameras` : "cameras"}</span>
                </li>
                <li>
                  <code>adsb-el-segundo</code>
                  <span>{state ? `${state.aircraft.length} aircraft` : "aircraft"}</span>
                </li>
                <li>
                  <code>caltrans-d7-incidents</code>
                  <span>
                    {state
                      ? `${closureCount} road ${closureCount === 1 ? "closure" : "closures"}`
                      : "road closures"}
                  </span>
                </li>
                <li>
                  <code>ecn-agent</code>
                  <span>pulls camera frames for &#8984;K</span>
                </li>
              </ul>
            </div>

            <div className="about-footer">
              <span>Built by Soumil Rathi</span>
              <span className="about-links">
                <a href="https://github.com/SoumilRathi/ecn-el-segundo" target="_blank" rel="noreferrer">
                  Code
                </a>
                <a href="https://soumilrathi.com" target="_blank" rel="noreferrer">
                  Site
                </a>
                <a href="mailto:soumilrathi@gmail.com">Email</a>
              </span>
            </div>
          </div>
        )}
      </div>

      {/* Bottom-left: clean Satellite / Map toggle */}
      <div className="bottom-left-stack">
        <div className="map-tools-pill glass">
          <button
            className={`tool-tab ${basemap === "sat" ? "active" : ""}`}
            onClick={() => setBasemap("sat")}
          >
            Satellite
          </button>
          <button
            className={`tool-tab ${basemap === "dark" ? "active" : ""}`}
            onClick={() => setBasemap("dark")}
          >
            Map
          </button>
        </div>
      </div>

      {/* Bottom-center: quiet Spotlight Ask bar */}
      <CommandBar
        enabled={Boolean(state?.agent?.enabled)}
        onStateUpdate={setState}
        onSelectCamera={focusCameraById}
        onSelectAircraft={focusAircraftByHex}
      />

      {/* Right floating console card — tabs cleanly at the top */}
      <aside className="console-card glass">
        <div className="console-tabs">
          <div className="tab-pills">
            <button
              className={`tool-tab ${activeTab === "cameras" ? "active" : ""}`}
              onClick={() => setActiveTab("cameras")}
            >
              Cameras ({state?.cameras.length ?? 0})
            </button>
            <button
              className={`tool-tab ${activeTab === "airspace" ? "active" : ""}`}
              onClick={() => setActiveTab("airspace")}
            >
              Airspace ({state?.aircraft.length ?? 0})
            </button>
          </div>
          <span className="tab-count">
            {activeTab === "cameras" ? `${hlsLiveCount} HD live` : "12 nm radius"}
          </span>
        </div>

        {activeTab === "cameras" && selectedCamera && (
          <div className="video-block">
            <LiveVideoPlayer camera={selectedCamera} />

            <div className="video-meta-row">
              <div style={{ minWidth: 0 }}>
                <div className="video-cam-name">{selectedCamera.name}</div>
                <div className="video-cam-sub">
                  {selectedCamera.is_surface_street ? "Surface street" : selectedCamera.route}
                  {selectedCamera.calibrated && selectedCamera.bearing_deg !== null
                    ? ` · ${Math.round(selectedCamera.bearing_deg)}° ${compassLabel(selectedCamera.bearing_deg)}`
                    : ""}
                  {" · "}
                  {selectedCamera.distance_km.toFixed(1)} km from El Segundo
                </div>
              </div>
              <div className="video-meta-actions">
                <button
                  className="capture-btn"
                  disabled={capturing}
                  onClick={captureCurrentCamera}
                >
                  {capturing ? "Capturing…" : "Capture"}
                </button>
                <button
                  className="icon-close"
                  onClick={() => {
                    setSelectedCameraId(null);
                    setCaptureNote(null);
                  }}
                  title="Close video"
                >
                  ×
                </button>
              </div>
            </div>

            {captureNote && <div className="capture-toast">{captureNote}</div>}
          </div>
        )}

        {activeTab === "airspace" && selectedAircraft && (
          <div className="airspace-detail-block">
            <div className="inspector-head">
              <div>
                <div className="inspector-title">
                  {selectedAircraft.callsign}
                  {selectedAircraft.is_helicopter ? " · Helicopter" : ""}
                </div>
                <div className="inspector-sub">
                  {selectedAircraft.description ||
                    selectedAircraft.aircraft_type ||
                    selectedAircraft.registration ||
                    `ICAO ${selectedAircraft.hex.toUpperCase()}`}
                </div>
              </div>
              <button
                className="icon-close"
                onClick={() => setSelectedAircraftHex(null)}
                title="Close flight details"
              >
                ×
              </button>
            </div>

            <div className="telemetry-grid">
              <div className="telemetry-cell">
                <span className="telemetry-label">Altitude</span>
                <span className="telemetry-val">
                  {selectedAircraft.on_ground
                    ? "On ground"
                    : `${selectedAircraft.altitude_ft.toLocaleString()} ft`}
                </span>
              </div>
              <div className="telemetry-cell">
                <span className="telemetry-label">Speed</span>
                <span className="telemetry-val">
                  {selectedAircraft.ground_speed_kts} kt
                </span>
              </div>
              <div className="telemetry-cell">
                <span className="telemetry-label">Heading</span>
                <span className="telemetry-val">
                  {Math.round(selectedAircraft.heading_deg)}°
                </span>
              </div>
            </div>

            <a
              className="aircraft-ext-link"
              href={`https://globe.adsbexchange.com/?icao=${selectedAircraft.hex}`}
              target="_blank"
              rel="noreferrer"
            >
              View on ADS-B Exchange ↗
            </a>
          </div>
        )}

        <div className="console-scroll">
          {activeTab === "cameras" ? (
            <div className="cam-grid">
              {(state?.cameras ?? []).map((cam) => (
                <button
                  key={cam.camera_id}
                  className={`cam-tile ${cam.camera_id === selectedCamera?.camera_id ? "active" : ""}`}
                  onMouseEnter={() => schedulePrefetch(cam.camera_id)}
                  onClick={() => focusCameraById(cam.camera_id)}
                >
                  <div className="cam-tile-thumb">
                    <img
                      src={`${cam.snapshot_url}?t=${thumbTick}`}
                      alt={cam.name}
                      loading="lazy"
                    />
                    {cam.hls_live && <span className="hd-chip">LIVE</span>}
                  </div>
                  <div className="cam-tile-body">
                    <div className="cam-tile-name">{cam.name}</div>
                    <div className="cam-tile-sub">
                      {cam.distance_km.toFixed(1)} km ·{" "}
                      {cam.is_surface_street ? "Street" : cam.route}
                    </div>
                  </div>
                </button>
              ))}
            </div>
          ) : (
            <div className="aircraft-list">
              {(state?.aircraft ?? []).map((ac) => (
                <button
                  key={ac.hex}
                  className={`ac-row ${ac.hex === selectedAircraftHex ? "active" : ""}`}
                  onClick={() => focusAircraftByHex(ac.hex)}
                >
                  <div className="ac-left">
                    <span className="ac-callsign">
                      {ac.callsign}
                      {ac.is_helicopter && <span className="heli-pill">Heli</span>}
                    </span>
                    <span className="ac-type">
                      {ac.description || ac.aircraft_type || ac.registration || ac.hex.toUpperCase()}
                    </span>
                  </div>
                  <div className="ac-right">
                    <div>
                      {ac.on_ground ? "On ground" : `${ac.altitude_ft.toLocaleString()} ft`}
                    </div>
                    <div style={{ color: "#71717a" }}>{ac.ground_speed_kts} kt</div>
                  </div>
                </button>
              ))}
            </div>
          )}
        </div>
      </aside>
    </div>
  );
}
