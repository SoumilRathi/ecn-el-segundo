export interface LiveCamera {
  entity_id: string;
  camera_id: string;
  name: string;
  short_name: string;
  route: string;
  direction: string;
  bearing_deg: number | null;
  fov_deg: number;
  calibrated: boolean;
  calibration_confidence: string;
  calibration_notes: string;
  distance_km: number;
  lat: number;
  lon: number;
  hls_url: string;
  hls_live: boolean;
  resolution: string;
  snapshot_url: string;
  is_surface_street: boolean;
  online: boolean;
}

export interface LiveAircraft {
  entity_id: string;
  hex: string;
  callsign: string;
  registration: string;
  aircraft_type: string;
  description: string;
  is_helicopter: boolean;
  on_ground: boolean;
  lat: number;
  lon: number;
  altitude_ft: number;
  ground_speed_kts: number;
  heading_deg: number;
  vertical_rate_fpm: number;
  squawk: string;
  updated_at: string;
  trail: [number, number][];
}

export interface LiveAlert {
  entity_id: string;
  integration: string;
  name: string;
  route: string;
  work_type: string;
  lanes_closed: string;
  distance_km: number;
  lat: number;
  lon: number;
  updated_at: string;
}

export interface LiveCapture {
  entity_id: string;
  camera_id: string;
  camera_name: string;
  route: string;
  capture_id: string;
  reason: string;
  lat: number;
  lon: number;
  captured_at: string;
  image_url: string;
}

export interface CitedCamera {
  camera_id: string;
  name: string;
  capture_id: string;
  image_url: string;
}

export interface CitedAircraft {
  hex: string;
  callsign: string;
  is_helicopter?: boolean;
}

export interface AgentToolCall {
  tool: string;
  kind: "ecn_read" | "ecn_task";
  summary: string;
}

export interface AgentAskResult {
  answer: string;
  tool_calls: AgentToolCall[];
  cited_cameras: CitedCamera[];
  cited_aircraft: CitedAircraft[];
  latency_s: number;
}

export interface LiveECNState {
  server_time_utc: string;
  center: { lat: number; lon: number };
  ecn: {
    mock_port: number | null;
    active_connections: number;
    messages_ingested: number;
    integrations: string[];
  };
  agent?: {
    enabled: boolean;
    model: string;
    total_queries: number;
  };
  cameras: LiveCamera[];
  aircraft: LiveAircraft[];
  alerts: LiveAlert[];
  captures: LiveCapture[];
}
