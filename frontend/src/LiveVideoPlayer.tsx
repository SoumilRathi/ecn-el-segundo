import { useEffect, useRef, useState } from "react";
import Hls from "hls.js";
import type { LiveCamera } from "./types";

interface Props {
  camera: LiveCamera;
}

export default function LiveVideoPlayer({ camera }: Props) {
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const [hlsFailed, setHlsFailed] = useState(false);
  const [isPlaying, setIsPlaying] = useState(false);
  const [snapTick, setSnapTick] = useState(() => Date.now());

  const useHls = camera.hls_live && Boolean(camera.hls_url) && !hlsFailed;

  // Reset playback state when switching cameras
  useEffect(() => {
    setHlsFailed(false);
    setIsPlaying(false);
    setSnapTick(Date.now());
  }, [camera.camera_id]);

  // Attach hls.js for real live 720p/1080p video streams
  useEffect(() => {
    const video = videoRef.current;
    if (!useHls || !video) return;

    let hls: Hls | null = null;
    let recovered = false;
    if (Hls.isSupported()) {
      hls = new Hls({
        enableWorker: true,
        lowLatencyMode: false,
        liveSyncDurationCount: 1,
        startFragPrefetch: true,
        maxBufferLength: 10,
        manifestLoadingTimeOut: 10000,
        levelLoadingTimeOut: 10000,
        fragLoadingTimeOut: 15000,
      });
      hls.loadSource(camera.hls_url);
      hls.attachMedia(video);
      hls.on(Hls.Events.MANIFEST_PARSED, () => {
        void video.play().catch(() => {});
      });
      hls.on(Hls.Events.ERROR, (_ev, data) => {
        if (!data.fatal) return;
        if (!recovered && hls) {
          recovered = true;
          if (data.type === Hls.ErrorTypes.NETWORK_ERROR) {
            hls.startLoad();
            return;
          }
          if (data.type === Hls.ErrorTypes.MEDIA_ERROR) {
            hls.recoverMediaError();
            return;
          }
        }
        setHlsFailed(true);
      });
    } else if (video.canPlayType("application/vnd.apple.mpegurl")) {
      video.src = camera.hls_url;
      void video.play().catch(() => {});
    } else {
      setHlsFailed(true);
    }

    return () => {
      hls?.destroy();
    };
  }, [useHls, camera.hls_url]);

  // Auto-refresh snapshot every 6s only if HLS fails
  useEffect(() => {
    if (useHls) return;
    const id = window.setInterval(() => setSnapTick(Date.now()), 6000);
    return () => window.clearInterval(id);
  }, [useHls, camera.camera_id]);

  const resLabel = camera.resolution
    ? `${camera.resolution.split("x")[1]}p`
    : "HD";
  const showConnecting = useHls && !isPlaying;

  return (
    <div className="video-stage">
      {useHls ? (
        <>
          <video
            key={camera.camera_id}
            ref={videoRef}
            className={`video-el ${isPlaying ? "ready" : "buffering"}`}
            muted
            autoPlay
            playsInline
            onPlaying={() => setIsPlaying(true)}
            onWaiting={() => setIsPlaying(false)}
          />
          {showConnecting && (
            <>
              <img
                className="video-poster-blur"
                src={`${camera.snapshot_url}?t=${snapTick}`}
                alt=""
                aria-hidden="true"
              />
              <div className="video-loading-overlay">
                <span className="video-spinner" />
                <span>Connecting live stream…</span>
              </div>
            </>
          )}
        </>
      ) : (
        <img
          className="video-el ready"
          src={`${camera.snapshot_url}?t=${snapTick}`}
          alt={camera.name}
        />
      )}

      <div className="video-overlay-top">
        <span className={`stream-badge ${useHls ? (isPlaying ? "live" : "connecting") : "snap"}`}>
          <span className="stream-dot" />
          {useHls ? (isPlaying ? `Live · ${resLabel}` : "Connecting") : "Snapshot"}
        </span>
      </div>
    </div>
  );
}
