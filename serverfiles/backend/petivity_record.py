#!/usr/bin/env python3
"""Event-based local video recorder for the Petivity Smart Feeder.

Watches the feeder's on-demand RTSP stream during activity windows triggered by
PIR motion, dispense events or stock cat-detect image uploads. A small YOLOX
ONNX ensemble (Apache-2.0, fetched separately) scores frames for the COCO "cat"
class at a low sample rate while the H.264 packets are decoded once for state
and muxed unmodified into MP4 while a cat is considered present.

Recording starts when a cat is detected in frame and stops after a grace period
without a detection. Files land in <data>/recordings/<timestamp>.mp4 with a
small JSON sidecar. Retention is a dashcam-style rolling window: clips older
than RECORD_RETENTION_DAYS or beyond RECORD_MAX_CLIPS are deleted oldest-first.

The RTSP source is held open only while a watch/recording session is active via
LiveVideoManager.register_recorder_hold(); when a recording ends after the cat
leaves, the watch ends too and the feeder camera is released for stock PIR /
cat-visit monitoring.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

LOG = logging.getLogger("petivity-local.recorder")

# COCO class index used by YOLOX (80-class COCO ordering).
_COCO_CAT_INDEX = 15
_DEFAULT_MODELS = "/data/models/yolox_nano.onnx@416,/data/models/yolox_tiny.onnx@416,/data/models/yolox_s.onnx@640"
# Bowl area inside the 1280x720 camera frame (normalized x0,y0,x1,y1) and the
# minimum fraction of a cat detection box that must overlap it for a hit.
# Tuned on real clips: cat eating at the bowl (box ~0.30-0.53, 0.0-0.65) passes;
# a cat sitting further right (0.68-0.85) is ignored.
DEFAULT_BOWL_ROI = (0.18, 0.32, 0.62, 1.0)
_ROI_MIN_OVERLAP = 0.25


def parse_roi(spec: Any) -> tuple[float, float, float, float] | None:
    """Parse a normalized ROI 'x0,y0,x1,y1' (0..1). Invalid/empty -> None."""
    if isinstance(spec, (tuple, list)) and len(spec) == 4:
        raw = list(spec)
    elif isinstance(spec, str) and spec.strip():
        parts = [p.strip() for p in spec.split(",")]
        if len(parts) != 4:
            return None
        raw = parts
    else:
        return None
    try:
        x0, y0, x1, y1 = (float(v) for v in raw)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
        return None
    if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
        return None
    return (x0, y0, x1, y1)


class CatDetector:
    """YOLOX ONNX cat-presence scorer (ensemble; early-exit on first hit)."""

    def __init__(self, model_specs: str, confidence: float = 0.06) -> None:
        self.confidence = max(0.001, min(0.95, float(confidence)))
        self.ready = False
        self.error = ""
        self.models: list[dict[str, Any]] = []
        self._np = None
        self._cv2 = None
        self._grid_cache: dict[int, tuple[Any, Any, Any]] = {}
        errors: list[str] = []

        try:
            import cv2  # type: ignore
            import numpy as np  # type: ignore
        except Exception as exc:  # noqa: BLE001
            self.error = f"opencv/numpy unavailable: {exc}"
            return
        self._cv2 = cv2
        self._np = np

        specs = self._parse_specs(model_specs)
        if not specs:
            errors.append("no detector model specs configured")
        for path, size in specs:
            p = Path(path)
            if not p.is_file():
                errors.append(f"missing model {p}")
                continue
            try:
                net = cv2.dnn.readNetFromONNX(str(p))
                self.models.append({"path": str(p), "size": int(size), "net": net})
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{p.name}: {exc}")
        self.ready = bool(self.models)
        if errors:
            self.error = "; ".join(errors)
        if self.ready:
            LOG.info(
                "recorder: cat detector ready (%d model(s): %s, threshold %.3f)",
                len(self.models), ", ".join(Path(m["path"]).name for m in self.models), self.confidence,
            )

    @staticmethod
    def _parse_specs(specs: str) -> list[tuple[str, int]]:
        out: list[tuple[str, int]] = []
        for item in (specs or "").split(","):
            item = item.strip()
            if not item:
                continue
            path, size = item, 416
            if "@" in item:
                path, raw_size = item.rsplit("@", 1)
                try:
                    size = int(raw_size)
                except ValueError:
                    size = 416
            if "yolox_s" in Path(path).name:
                size = size if "@" in item else 640
            out.append((path, size))
        return out

    def _blob(self, bgr: Any, size: int) -> Any:
        cv2 = self._cv2
        np = self._np
        h, w = bgr.shape[:2]
        r = min(size / float(w), size / float(h))
        nw, nh = max(1, int(w * r)), max(1, int(h * r))
        resized = cv2.resize(bgr, (nw, nh), interpolation=cv2.INTER_LINEAR)
        padded = cv2.copyMakeBorder(
            resized, 0, size - nh, 0, size - nw, cv2.BORDER_CONSTANT, value=(114, 114, 114)
        )
        return padded.transpose(2, 0, 1)[None].astype(np.float32)

    def _grid_arrays(self, size: int) -> tuple[Any, Any, Any]:
        """Cached YOLOX anchor grids (x, y, stride) for an ONNX input size."""
        cached = self._grid_cache.get(size)
        if cached is not None:
            return cached
        np = self._np
        xs: list[Any] = []
        ys: list[Any] = []
        strides: list[Any] = []
        for s in (8, 16, 32):
            hs = size // s
            yv, xv = np.meshgrid(
                np.arange(hs, dtype=np.float32), np.arange(hs, dtype=np.float32), indexing="ij"
            )
            xs.append(xv.reshape(-1))
            ys.append(yv.reshape(-1))
            strides.append(np.full(hs * hs, float(s), dtype=np.float32))
        out = (np.concatenate(xs), np.concatenate(ys), np.concatenate(strides)[:, None])
        self._grid_cache[size] = out
        return out

    def _decode_boxes(self, arr: Any, size: int, w: int, h: int) -> tuple[Any, Any, Any, Any]:
        """Decode raw YOLOX output rows to normalized x0,y0,x1,y1 (clipped 0..1)."""
        np = self._np
        gx, gy, stride = self._grid_arrays(size)
        if gx.shape[0] != arr.shape[0]:
            raise ValueError(f"model anchors {arr.shape[0]} != grid {gx.shape[0]}")
        ratio = min(size / float(w), size / float(h))
        cx = (arr[:, 0] + gx) * stride[:, 0]
        cy = (arr[:, 1] + gy) * stride[:, 0]
        bw = np.exp(np.clip(arr[:, 2], -12.0, 12.0)) * stride[:, 0]
        bh = np.exp(np.clip(arr[:, 3], -12.0, 12.0)) * stride[:, 0]
        sx = max(1e-6, ratio * float(w))
        sy = max(1e-6, ratio * float(h))
        x0 = np.clip((cx - bw * 0.5) / sx, 0.0, 1.0)
        x1 = np.clip((cx + bw * 0.5) / sx, 0.0, 1.0)
        y0 = np.clip((cy - bh * 0.5) / sy, 0.0, 1.0)
        y1 = np.clip((cy + bh * 0.5) / sy, 0.0, 1.0)
        return x0, y0, x1, y1

    def score(self, bgr: Any, roi: tuple[float, float, float, float] | None = None) -> float:
        """Return the highest 'cat' score (0..1) across the model ensemble.

        With ``roi`` (normalized x0,y0,x1,y1) only detections whose box overlaps
        that area count (bowl-area detection); without it the full frame is used.
        """
        if not self.ready:
            return 0.0
        best = 0.0
        h, w = bgr.shape[:2]
        use_roi = parse_roi(roi) is not None
        rx0 = ry0 = rx1 = ry1 = 0.0
        if use_roi:
            rx0, ry0, rx1, ry1 = parse_roi(roi)  # type: ignore[misc]
        for m in self.models:
            try:
                size = int(m["size"])
                blob = self._blob(bgr, size)
                m["net"].setInput(blob)
                out = m["net"].forward()
                arr = out[0] if out.ndim == 3 else out
                # YOLOX raw output: [cx, cy, w, h, objectness, cls0..cls79]
                cat_scores = arr[:, 4] * arr[:, 5 + _COCO_CAT_INDEX]
                if not cat_scores.size:
                    continue
                if use_roi:
                    np = self._np
                    x0, y0, x1, y1 = self._decode_boxes(arr, size, int(w), int(h))
                    ix0 = np.maximum(x0, rx0)
                    iy0 = np.maximum(y0, ry0)
                    ix1 = np.minimum(x1, rx1)
                    iy1 = np.minimum(y1, ry1)
                    inter = np.maximum(0.0, ix1 - ix0) * np.maximum(0.0, iy1 - iy0)
                    area = np.maximum((x1 - x0) * (y1 - y0), 1e-9)
                    eligible = cat_scores[(inter / area) >= _ROI_MIN_OVERLAP]
                    s = float(eligible.max()) if eligible.size else 0.0
                else:
                    s = float(cat_scores.max())
                if s > best:
                    best = s
                if best >= self.confidence:
                    break
            except Exception:  # noqa: BLE001
                continue
        return max(0.0, min(1.0, best))


class PetivityRecorder:
    def __init__(
        self,
        live: Any,
        recordings_dir: Path,
        *,
        enabled: bool = True,
        model_specs: str = _DEFAULT_MODELS,
        confidence: float = 0.06,
        detect_fps: float = 2.0,
        stop_grace: float = 6.0,
        pir_watch: float = 45.0,
        dispense_watch: float = 90.0,
        image_watch: float = 30.0,
        min_clip_seconds: float = 2.0,
        max_clip_seconds: float = 300.0,
        retention_days: float = 7.0,
        max_clips: int = 100,
        rtsp_open_timeout: float = 4.0,
        on_finished: Callable[[dict[str, Any]], None] | None = None,
        use_roi: bool = True,
        roi: tuple[float, float, float, float] | None = DEFAULT_BOWL_ROI,
    ) -> None:
        self.live = live
        self.recordings_dir = Path(recordings_dir)
        self.enabled = bool(enabled)
        self.model_specs = model_specs or _DEFAULT_MODELS
        self._roi: tuple[float, float, float, float] | None = parse_roi(roi)
        self._use_roi = bool(use_roi) and self._roi is not None
        self.confidence = max(0.001, min(0.95, float(confidence)))
        self.detect_fps = max(0.25, min(10.0, float(detect_fps)))
        self.stop_grace = max(0.5, float(stop_grace))
        self.pir_watch = max(1.0, float(pir_watch))
        self.dispense_watch = max(1.0, float(dispense_watch))
        self.image_watch = max(1.0, float(image_watch))
        self.min_clip_seconds = max(0.0, float(min_clip_seconds))
        self.max_clip_seconds = max(5.0, float(max_clip_seconds))
        self.retention_days = max(0.0, float(retention_days))
        self.max_clips = max(1, int(max_clips))
        self.rtsp_open_timeout = max(1.0, float(rtsp_open_timeout))
        self.on_finished = on_finished

        self._cond = threading.Condition(threading.Lock())
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._detector: CatDetector | None = None
        self._ready = False
        self._last_error = ""
        self._last_warn_msg = ""
        self._last_warn_ts = 0.0

        # watch / recording state
        self._watch_until = 0.0  # monotonic
        self._watch_reasons: set[str] = set()
        self._recording = False
        self._rec_start_mono = 0.0
        self._rec_start_wall = 0.0
        self._rec_filename: str | None = None
        self._rec_tmp: Path | None = None
        self._rec_out: Any = None
        self._rec_stream: Any = None
        self._rec_waiting_keyframe = False
        self._rec_packets = 0
        self._rec_triggers: set[str] = set()
        self._rec_max_score = 0.0
        self._rec_first_cat_wall = 0.0
        self._last_cat_mono = 0.0
        self._last_score = 0.0
        self._last_detect_wall = 0.0
        self._last_trigger: dict[str, Any] | None = None
        self._in_session = False
        self._segments_total = 0
        self._last_recording: dict[str, Any] | None = None
        self._session_vs: Any = None

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if not self.enabled or self._thread is not None:
            return
        self.recordings_dir.mkdir(parents=True, exist_ok=True)
        self._cleanup_partials()
        self.purge()
        self._detector = CatDetector(self.model_specs, self.confidence)
        if not self._detector.ready:
            self._ready = False
            self._last_error = self._detector.error or "cat detector not available"
            LOG.error("recorder: disabled (%s)", self._last_error)
            return
        self._ready = True
        self._thread = threading.Thread(target=self._run, name="petivity-recorder", daemon=True)
        self._thread.start()
        LOG.info(
            "recorder started (dir=%s detect_fps=%.1f conf=%.3f stop_grace=%.1fs retention=%.1fd max_clips=%d)",
            self.recordings_dir, self.detect_fps, self.confidence, self.stop_grace, self.retention_days, self.max_clips,
        )

    def close(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        t = self._thread
        if t is not None:
            t.join(timeout=8.0)

    # ------------------------------------------------------------------ bowl ROI
    def set_use_roi(self, enabled: bool) -> bool:
        """Enable/disable bowl-area detection gating (off = default full-frame)."""
        with self._cond:
            self._use_roi = bool(enabled) and self._roi is not None
            return self._use_roi

    def set_roi(self, roi: Any) -> list[float]:
        """Replace the bowl ROI box (normalized x0,y0,x1,y1)."""
        parsed = parse_roi(roi)
        if parsed is None:
            raise ValueError("roi must be x0,y0,x1,y1 within 0..1")
        with self._cond:
            self._roi = parsed
            return [float(v) for v in parsed]

    def roi_status(self) -> dict[str, Any]:
        with self._cond:
            return {
                "bowl_roi_enabled": bool(self._use_roi),
                "detection_mode": "bowl_roi" if self._use_roi else "default",
                "bowl_roi": list(self._roi) if self._roi is not None else None,
            }

    # ------------------------------------------------------------------ triggers
    def notify(self, reason: str, window: float | None = None) -> None:
        """Trigger/watch request from feeder events (PIR, dispense, image)."""
        if not self.enabled:
            return
        window_d = {
            "pir": self.pir_watch,
            "dispense": self.dispense_watch,
            "image_upload": self.image_watch,
        }.get(reason, self.pir_watch if window is None else window)
        if window is not None:
            window_d = window
        with self._cond:
            if not self._ready or self._stop.is_set():
                return
            self._last_trigger = {"reason": reason, "ts": time.time()}
            if self._recording:
                self._rec_triggers.add(reason)
                return
            now = time.monotonic()
            self._watch_until = max(self._watch_until, now + max(1.0, window_d))
            self._watch_reasons.add(reason)
            self._cond.notify_all()
        LOG.info("recorder: trigger %s -> watch %.0fs", reason, window_d)

    def _has_demand_locked(self, now: float | None = None) -> bool:
        now_m = time.monotonic() if now is None else now
        return bool(self._ready and (self._recording or now_m < self._watch_until))

    # ------------------------------------------------------------------ errors
    def _set_error(self, msg: str) -> None:
        msg = (msg or "").replace("\n", " ")[:300]
        now = time.monotonic()
        with self._cond:
            self._last_error = msg
            should_log = (msg != self._last_warn_msg) or ((now - self._last_warn_ts) > 30.0)
            if should_log:
                self._last_warn_msg = msg
                self._last_warn_ts = now
        if should_log:
            LOG.warning("recorder: %s", msg)

    # ------------------------------------------------------------------ status
    def list_recordings(self, limit: int = 100) -> list[dict[str, Any]]:
        recs = self._scan()
        recs.sort(key=lambda r: float(r.get("start_ts") or 0), reverse=True)
        if limit > 0:
            recs = recs[:limit]
        return recs

    def _scan(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        try:
            if not self.recordings_dir.is_dir():
                return out
            for jf in self.recordings_dir.glob("*.json"):
                try:
                    meta = json.loads(jf.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    continue
                if not isinstance(meta, dict):
                    continue
                name = str(meta.get("filename") or "")
                if not name or Path(name).name != name or not name.endswith(".mp4"):
                    continue
                mp4 = self.recordings_dir / name
                if not mp4.is_file():
                    continue
                meta["bytes"] = int(meta.get("bytes") or mp4.stat().st_size)
                meta["url"] = f"/recordings/{name}"
                out.append(meta)
        except Exception:  # noqa: BLE001
            LOG.exception("recorder: scan recordings failed")
        return out

    def recording_now(self) -> bool:
        """Cheap check used by the feeder poll (no filesystem scan)."""
        with self._cond:
            return bool(self._recording)

    def status(self) -> dict[str, Any]:
        now_m = time.monotonic()
        now_w = time.time()
        with self._cond:
            rec = self._recording
            watch_left = max(0.0, self._watch_until - now_m)
            if not self.enabled:
                state = "disabled"
            elif not self._ready:
                state = "error" if self._last_error else "idle"
            elif rec:
                state = "recording"
            elif self._in_session or watch_left > 0:
                state = "watching"
            else:
                state = "idle"
            rec_elapsed = round(max(0.0, now_m - self._rec_start_mono), 1) if rec else 0.0
            out = {
                "enabled": self.enabled,
                "ready": self._ready,
                "state": state,
                "recording": rec,
                "bowl_roi_enabled": bool(self._use_roi),
                "detection_mode": "bowl_roi" if self._use_roi else "default",
                "bowl_roi": list(self._roi) if self._roi is not None else None,
                "recording_elapsed": rec_elapsed,
                "current_file": self._rec_filename if rec else None,
                "watch_remaining": round(watch_left, 1),
                "watch_reasons": sorted(self._watch_reasons),
                "last_trigger": self._last_trigger,
                "last_score": round(self._last_score, 3),
                "last_detect_ts": self._last_detect_wall or None,
                "confidence": self.confidence,
                "total_recorded": self._segments_total,
                "last_recording": self._last_recording,
                "last_error": self._last_error,
                "detect_fps": self.detect_fps,
                "stop_grace": self.stop_grace,
                "retention_days": self.retention_days,
                "max_clips": self.max_clips,
                "models": [Path(p.strip().split("@")[0]).name for p in self.model_specs.split(",") if p.strip()],
            }
        recs = self._scan()
        out["recordings_count"] = len(recs)
        out["recordings_bytes"] = sum(int(r.get("bytes") or 0) for r in recs)
        return out

    # ------------------------------------------------------------------ retention
    def _cleanup_partials(self) -> None:
        try:
            if not self.recordings_dir.is_dir():
                return
            for p in self.recordings_dir.iterdir():
                if p.name.endswith(".part") or p.name.endswith(".tmp"):
                    try:
                        p.unlink()
                    except OSError:
                        pass
        except Exception:  # noqa: BLE001
            LOG.exception("recorder: cleanup partials failed")

    def _delete(self, filename: str) -> None:
        base = Path(filename).name
        for name in (base, Path(base).with_suffix(".json").name):
            try:
                (self.recordings_dir / name).unlink(missing_ok=True)
            except OSError:
                pass

    def purge(self) -> list[str]:
        """Delete oldest recordings beyond retention days / max clips."""
        deleted: list[str] = []
        try:
            if not self.recordings_dir.is_dir():
                return deleted
            now = time.time()
            recs = self._scan()
            recs.sort(key=lambda r: float(r.get("end_ts") or r.get("start_ts") or 0))
            if self.retention_days > 0:
                cutoff = now - self.retention_days * 86400.0
                keep: list[dict[str, Any]] = []
                for r in recs:
                    ts = float(r.get("end_ts") or r.get("start_ts") or 0)
                    if ts and ts < cutoff:
                        self._delete(str(r.get("filename")))
                        deleted.append(str(r.get("filename")))
                    else:
                        keep.append(r)
                recs = keep
            if len(recs) > self.max_clips:
                excess = len(recs) - self.max_clips
                for r in recs[:excess]:
                    self._delete(str(r.get("filename")))
                    deleted.append(str(r.get("filename")))
            if deleted:
                LOG.info("recorder: retention removed %d clip(s): %s", len(deleted), ", ".join(deleted[:8]))
        except Exception:  # noqa: BLE001
            LOG.exception("recorder: purge failed")
        return deleted

    # ------------------------------------------------------------------ recording files
    def _choose_filename(self, start_wall: float) -> str:
        base = time.strftime("%Y%m%d-%H%M%S", time.localtime(start_wall))
        name = f"{base}.mp4"
        n = 1
        while (self.recordings_dir / name).exists() or (self.recordings_dir / name).with_suffix(".json").exists():
            name = f"{base}-{n}.mp4"
            n += 1
        return name

    def _start_recording(self, now: float, vs: Any) -> None:
        with self._cond:
            if self._recording:
                return
            self._recording = True
            self._rec_start_mono = now
            self._rec_start_wall = time.time()
            self._rec_triggers = set(self._watch_reasons) | {"cat_detected"}
            self._rec_max_score = 0.0
            self._rec_packets = 0
            self._rec_waiting_keyframe = True
            self._rec_tmp = None
            self._rec_out = None
            self._rec_stream = None
            start_wall = self._rec_start_wall
        filename = self._choose_filename(start_wall)
        tmp = self.recordings_dir / (filename + ".part")
        try:
            import av  # type: ignore

            out = av.open(str(tmp), mode="w", format="mp4")
            stream = out.add_stream_from_template(vs)
        except Exception as exc:  # noqa: BLE001
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            with self._cond:
                self._recording = False
                self._rec_tmp = None
                self._rec_out = None
                self._rec_stream = None
            self._set_error(f"MP4 muxer open failed: {exc}")
            return
        with self._cond:
            self._rec_filename = filename
            self._rec_tmp = tmp
            self._rec_out = out
            self._rec_stream = stream
            self._rec_first_cat_wall = self._rec_start_wall
        LOG.info("recorder: recording started -> %s (triggers=%s)", filename, ", ".join(sorted(self._rec_triggers)))

    def _finish_recording(self, reason: str, end_watch: bool) -> None:
        with self._cond:
            if not self._recording:
                return
            out = self._rec_out
            tmp = self._rec_tmp
            filename = self._rec_filename or ""
            start_wall = self._rec_start_wall
            packets = self._rec_packets
            triggers = sorted(self._rec_triggers)
            max_score = max(self._rec_max_score, self._last_score)
            self._recording = False
            self._rec_out = None
            self._rec_stream = None
            self._rec_waiting_keyframe = False
            self._rec_tmp = None
        end_wall = time.time()
        if out is not None:
            try:
                out.close()
            except Exception as exc:  # noqa: BLE001
                self._set_error(f"MP4 close failed: {exc}")
        meta: dict[str, Any] | None = None
        try:
            size = tmp.stat().st_size if tmp is not None and tmp.exists() else 0
        except OSError:
            size = 0
        if tmp is not None and size > 1024 and packets > 0:
            try:
                final = self.recordings_dir / filename
                tmp.replace(final)
                meta = {
                    "filename": filename,
                    "start_ts": round(start_wall, 3),
                    "end_ts": round(end_wall, 3),
                    "duration": round(max(0.0, end_wall - start_wall), 2),
                    "bytes": int(size),
                    "packets": int(packets),
                    "triggers": triggers,
                    "max_cat_score": round(float(max_score), 3),
                    "stop_reason": reason,
                    "url": f"/recordings/{filename}",
                }
                sidecar = self.recordings_dir / Path(filename).with_suffix(".json").name
                side_tmp = sidecar.with_name(sidecar.name + ".tmp")
                side_tmp.write_text(json.dumps(meta, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
                side_tmp.replace(sidecar)
                with self._cond:
                    self._segments_total += 1
                    self._last_recording = meta
                LOG.info(
                    "recorder: saved %s (%.1fs, %d bytes, %d packets, triggers=%s, max_cat=%.2f, reason=%s)",
                    filename, meta["duration"], size, packets, ",".join(triggers), max_score, reason,
                )
            except Exception as exc:  # noqa: BLE001
                self._set_error(f"finalize recording failed: {exc}")
                meta = None
        else:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            LOG.info(
                "recorder: discarded empty/short clip %s (%d packets, %d bytes, reason=%s)",
                filename, packets, size, reason,
            )
        with self._cond:
            self._rec_filename = None
            self._rec_tmp = None
            if end_watch:
                self._watch_until = 0.0
                self._watch_reasons.clear()
            self._cond.notify_all()
        if meta is not None:
            try:
                self.purge()
            except Exception:  # noqa: BLE001
                pass
            if self.on_finished is not None:
                try:
                    self.on_finished(meta)
                except Exception:  # noqa: BLE001
                    LOG.exception("recorder: on_finished callback failed")

    # ------------------------------------------------------------------ worker
    def _run(self) -> None:
        while not self._stop.is_set():
            with self._cond:
                while not self._stop.is_set() and not self._has_demand_locked():
                    self._cond.wait(0.5)
                if self._stop.is_set():
                    break
            try:
                self._run_session()
            except Exception:  # noqa: BLE001
                LOG.exception("recorder: session error")
                with self._cond:
                    if self._recording:
                        pass
                self._stop.wait(0.5)
            self._stop.wait(0.15)

    def _run_session(self) -> None:
        import av  # type: ignore

        self.live.register_recorder_hold()
        container = None
        self._session_vs = None
        try:
            if not self.live.wait_rtsp_ready(15.0):
                self._set_error("waiting for feeder RTSP (shim offline or start failed)")
                self._stop.wait(0.8)
                return
            deadline = time.monotonic() + 8.0
            last_exc: Exception | None = None
            while not self._stop.is_set():
                with self._cond:
                    if not self._has_demand_locked():
                        return
                try:
                    try:
                        container = av.open(
                            self.live.rtsp_url,
                            options={"rtsp_transport": "tcp"},
                            timeout=self.rtsp_open_timeout,
                        )
                    except TypeError:
                        container = av.open(self.live.rtsp_url, options={"rtsp_transport": "tcp"})
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    if time.monotonic() >= deadline:
                        break
                    self._stop.wait(0.25)
            if container is None:
                self._set_error(f"RTSP connect failed (recorder): {last_exc}")
                self._stop.wait(0.5)
                return

            vs = container.streams.video[0]
            self._session_vs = vs
            decoder = av.CodecContext.create(vs.codec_context.name, "r")
            decoder.extradata = vs.codec_context.extradata
            try:
                decoder.pix_fmt = "yuv420p"
            except Exception:  # noqa: BLE001
                pass
            with self._cond:
                self._in_session = True
                self._last_error = ""
                self._last_warn_msg = ""
                self._last_warn_ts = 0.0
            LOG.info(
                "recorder: watch session opened (%s %sx%s)",
                getattr(vs.codec_context, "name", "?"),
                getattr(vs.codec_context, "width", "?"),
                getattr(vs.codec_context, "height", "?"),
            )
            detect_interval = 1.0 / self.detect_fps
            next_detect = 0.0
            try:
                for pkt in container.demux(vs):
                    now = time.monotonic()
                    if self._stop.is_set():
                        break
                    with self._cond:
                        active = self._recording or now < self._watch_until
                    if not active:
                        break
                    if pkt.dts is None:
                        continue
                    frames = []
                    try:
                        frames = decoder.decode(pkt)
                    except Exception as exc:  # noqa: BLE001
                        if self._stop.is_set():
                            break
                        # A decode hiccup should not lose a recording in progress.
                        if self._recording:
                            self._set_error(f"cat detector decode error: {exc}")
                        frames = []
                    if frames and now >= next_detect and self._detector is not None:
                        next_detect = now + detect_interval
                        try:
                            with self._cond:
                                roi = self._roi if self._use_roi else None
                            score = self._detector.score(
                                frames[-1].to_ndarray(format="bgr24"), roi=roi
                            )
                        except Exception as exc:  # noqa: BLE001
                            score = 0.0
                            self._set_error(f"cat detection failed: {exc}")
                        cat = score >= self.confidence
                        with self._cond:
                            self._last_score = score
                            self._last_detect_wall = time.time()
                            if cat:
                                self._last_cat_mono = now
                                if self._recording and score > self._rec_max_score:
                                    self._rec_max_score = score
                            recording = self._recording
                        if cat and not recording:
                            self._start_recording(now, vs)
                        elif recording and not cat:
                            with self._cond:
                                last_cat = self._last_cat_mono
                                rec_started = self._rec_start_mono
                            if (
                                now - last_cat >= self.stop_grace
                                and now - rec_started >= self.min_clip_seconds
                            ):
                                self._finish_recording("cat_absent", end_watch=True)
                        if self._recording:
                            with self._cond:
                                elapsed = now - self._rec_start_mono
                            if elapsed >= self.max_clip_seconds:
                                self._finish_recording("max_duration", end_watch=False)
                                with self._cond:
                                    self._watch_until = max(self._watch_until, time.monotonic() + 10.0)
                                    self._watch_reasons.add("continue")
                    # Mux packet copy if recording (start at keyframe so the MP4 is valid).
                    if self._recording and self._rec_out is not None:
                        if self._rec_waiting_keyframe:
                            if not pkt.is_keyframe:
                                continue
                            self._rec_waiting_keyframe = False
                        try:
                            pkt.stream = self._rec_stream
                            self._rec_out.mux(pkt)
                            self._rec_packets += 1
                        except Exception as exc:  # noqa: BLE001
                            self._set_error(f"MP4 mux failed: {exc}")
                            self._finish_recording("mux_error", end_watch=True)
            finally:
                if self._recording:
                    self._finish_recording("session_end", end_watch=True)
                try:
                    container.close()
                except Exception:  # noqa: BLE001
                    pass
                with self._cond:
                    self._in_session = False
                    self._session_vs = None
                    self._cond.notify_all()
                LOG.info("recorder: watch session closed")
        finally:
            try:
                self.live.unregister_recorder_hold()
            except Exception:  # noqa: BLE001
                pass
