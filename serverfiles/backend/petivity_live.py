#!/usr/bin/env python3
"""On-demand live video for petivity-local.

The feeder has a built-in RTSP server (`rtsp_demo`, H.264 1280x720 ~24 fps,
path `/live/0` on port 554) that is normally triggered by the phone app over
BLE. The local preload shim (`feeder-tools/libfeeder_ctrl.so`) starts/stops it
on request from this backend over the feeder -> server HTTP path
(`GET /feeder/rtsp/poll`).

This module:
* keeps a desired RTSP state (run only while a live viewer or snapshot is
  active, plus a short idle grace period),
* exposes `shim_poll()` for the preload shim,
* pulls RTSP with PyAV when an MJPEG viewer or snapshot is active, re-encodes
  frames to JPEG at a bounded rate and fans them out to any number of MJPEG
  HTTP clients,
* serves one-shot JPEG snapshots,
* tracks native H.264 MPEG-TS passthrough viewers (`/api/live/native.ts`) so
  Home Assistant (generic camera -> built-in go2rtc WebRTC/HLS) gets the
  untouched H.264 stream at the source frame rate with almost no server CPU.

While RTSP is active the feeder camera is held by the stream, so stock
PIR/event recording resumes automatically once viewers disconnect and the
idle grace period expires.
"""
from __future__ import annotations

import io
import logging
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

LOG = logging.getLogger("petivity-local.live")


class LiveVideoManager:
    def __init__(
        self,
        rtsp_url: str,
        *,
        enabled: bool = True,
        idle_stop: float = 8.0,
        target_fps: float = 24.0,
        jpeg_quality: int = 76,
        max_width: int = 0,
        open_timeout: float = 4.0,
        shim_timeout: float = 5.0,
        cache_path: str | Path | None = None,
    ) -> None:
        self.rtsp_url = rtsp_url
        self.enabled = bool(enabled)
        self.idle_stop = max(1.0, float(idle_stop))
        self.target_fps = max(1.0, min(30.0, float(target_fps)))
        self.jpeg_quality = max(30, min(95, int(jpeg_quality)))
        self.max_width = max(0, int(max_width))
        self.open_timeout = max(1.0, float(open_timeout))
        self.shim_timeout = max(2.0, float(shim_timeout))

        self._cond = threading.Condition(threading.Lock())
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        # viewer / demand accounting
        self._viewers = 0           # MJPEG clients
        self._native_viewers = 0    # native MPEG-TS passthrough clients
        self._snapshot_waiters = 0  # active snapshot() calls needing JPEG decode
        self._recorder_holds = 0    # recorder watch/record sessions keeping RTSP up
        self._demand_until = 0.0    # monotonic; RTSP idle/grace/snapshot demand

        # shim reporting (feeder side RTSP state)
        self._shim_last_poll_wall = 0.0
        self._shim_last_poll_mono = 0.0
        self._shim_reported: int | None = None
        self._shim_last_ret = 0
        self._shim_prev: int | None = None

        # MJPEG decode stream state
        self._stream_open = False
        self._stream_opened_wall = 0.0
        self._container: Any = None
        self._frame: bytes | None = None
        self._frame_ts = 0.0
        self._seq = 0
        self._encode_times: deque[float] = deque(maxlen=20)
        self._last_error = ""
        self._last_warn_msg = ""
        self._last_warn_ts = 0.0
        self._frames_published = 0
        self._streams_opened = 0
        self._cache_path = Path(cache_path) if cache_path else None
        self._last_cache_write = 0.0
        if self._cache_path is not None:
            try:
                if self._cache_path.is_file():
                    cached = self._cache_path.read_bytes()
                    if cached.startswith(b"\xff\xd8\xff"):
                        self._frame = cached
                        self._frame_ts = self._cache_path.stat().st_mtime
            except OSError:
                pass

        # native passthrough state
        self._native_streams = 0
        self._native_streams_opened = 0

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._thread is not None or not self.enabled:
            return
        self._thread = threading.Thread(target=self._run, name="live-video", daemon=True)
        self._thread.start()
        LOG.info(
            "live video manager started (url=%s fps=%.1f idle=%.1fs native=%s)",
            self.rtsp_url, self.target_fps, self.idle_stop, self.enabled,
        )

    def close(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
            container = self._container
        if container is not None:
            try:
                container.close()
            except Exception:  # noqa: BLE001
                pass

    # --------------------------------------------------------------- public state
    def _desired_locked(self, now_mono: float | None = None) -> bool:
        """True while the feeder RTSP server should be running."""
        now = time.monotonic() if now_mono is None else now_mono
        return self.enabled and (
            self._viewers > 0
            or self._native_viewers > 0
            or self._snapshot_waiters > 0
            or self._recorder_holds > 0
            or now < self._demand_until
        )

    def _decode_desired_locked(self, now_mono: float | None = None) -> bool:
        """True while the MJPEG decode/re-encode worker should pull RTSP."""
        del now_mono
        return self.enabled and (self._viewers > 0 or self._snapshot_waiters > 0)

    def _shim_online_locked(self, now_mono: float | None = None) -> bool:
        now = time.monotonic() if now_mono is None else now_mono
        return self._shim_last_poll_mono > 0 and (now - self._shim_last_poll_mono) <= self.shim_timeout

    def status(self) -> dict[str, Any]:
        now_wall = time.time()
        now_mono = time.monotonic()
        with self._cond:
            desired = self._desired_locked(now_mono)
            shim_online = self._shim_online_locked(now_mono)
            stream_open = self._stream_open
            native_streams = self._native_streams
            frame_age = (now_wall - self._frame_ts) if self._frame_ts else None
            fps = 0.0
            if len(self._encode_times) >= 2:
                span = self._encode_times[-1] - self._encode_times[0]
                if span > 0:
                    fps = (len(self._encode_times) - 1) / span
            if not self.enabled:
                state = "disabled"
            elif (stream_open and frame_age is not None and frame_age < 3.0) or native_streams > 0:
                state = "streaming"
            elif not desired:
                state = "idle"
            elif not (shim_online and self._shim_reported == 1):
                state = "starting"  # waiting for the feeder shim to start RTSP
            else:
                state = "connecting"
            out = {
                "enabled": self.enabled,
                "state": state,
                "desired": desired,
                "viewers": self._viewers,
                "native_viewers": self._native_viewers,
                "native_streams": native_streams,
                "native_streams_opened": self._native_streams_opened,
                "recorder_holds": self._recorder_holds,
                "stream_open": stream_open,
                "fps": round(fps, 2),
                "frame_age": round(frame_age, 2) if frame_age is not None else None,
                "frames_published": self._frames_published,
                "streams_opened": self._streams_opened,
                "last_error": self._last_error,
                "shim_online": shim_online,
                "shim_reported_running": self._shim_reported,
                "shim_last_poll": self._shim_last_poll_wall or None,
                "shim_last_ret": self._shim_last_ret,
                "idle_stop": self.idle_stop,
                "target_fps": self.target_fps,
                "mjpeg_url": "/api/live/stream.mjpg",
                "native_url": "/api/live/native.ts",
                "snapshot_url": "/api/live/snapshot.jpg",
                "rtsp_url": self.rtsp_url,
            }
            return out

    # ------------------------------------------------------------------ shim poll
    def shim_poll(self, cur: int, ret: int = 0) -> int:
        """Called by GET /feeder/rtsp/poll. Returns 1 to run RTSP, 0 to stop."""
        now_mono = time.monotonic()
        now_wall = time.time()
        with self._cond:
            self._shim_last_poll_mono = now_mono
            self._shim_last_poll_wall = now_wall
            self._shim_last_ret = int(ret)
            cur_i = 1 if int(cur) else 0
            prev = self._shim_prev
            self._shim_prev = cur_i
            self._shim_reported = cur_i
            want = 1 if self._desired_locked(now_mono) else 0
            self._cond.notify_all()
        if prev != cur_i:
            LOG.info("live: feeder RTSP reported %s (ret=%s)", "running" if cur_i else "stopped", ret)
        return want

    # ------------------------------------------------------------- viewer demand
    def register_viewer(self) -> None:
        with self._cond:
            self._viewers += 1
            n = self._viewers
            self._cond.notify_all()
        LOG.info("live: viewer connected (active=%d)", n)

    def unregister_viewer(self) -> None:
        with self._cond:
            self._viewers = max(0, self._viewers - 1)
            n = self._viewers
            if n == 0:
                self._demand_until = max(self._demand_until, time.monotonic() + self.idle_stop)
            self._cond.notify_all()
        LOG.info("live: viewer disconnected (active=%d, RTSP stops in <=%.1fs if none return)", n, self.idle_stop)

    def register_native_viewer(self) -> None:
        with self._cond:
            self._native_viewers += 1
            n = self._native_viewers
            self._cond.notify_all()
        LOG.info("live: native viewer connected (active=%d)", n)

    def register_recorder_hold(self) -> None:
        with self._cond:
            self._recorder_holds += 1
            n = self._recorder_holds
            self._cond.notify_all()
        LOG.info("live: recorder hold acquired (active=%d)", n)

    def unregister_recorder_hold(self) -> None:
        with self._cond:
            self._recorder_holds = max(0, self._recorder_holds - 1)
            n = self._recorder_holds
            self._cond.notify_all()
        LOG.info("live: recorder hold released (active=%d)", n)

    def unregister_native_viewer(self) -> None:
        with self._cond:
            self._native_viewers = max(0, self._native_viewers - 1)
            n = self._native_viewers
            if n == 0:
                self._demand_until = max(self._demand_until, time.monotonic() + self.idle_stop)
            self._cond.notify_all()
        LOG.info("live: native viewer disconnected (active=%d, RTSP stops in <=%.1fs if none return)", n, self.idle_stop)

    def native_viewer_active(self) -> bool:
        with self._cond:
            return self.enabled and self._native_viewers > 0 and not self._stop.is_set()

    def native_session_opened(self) -> None:
        with self._cond:
            self._native_streams += 1
            self._native_streams_opened += 1
            self._cond.notify_all()
        LOG.info("live: native H.264 MPEG-TS stream opened")

    def native_session_closed(self) -> None:
        with self._cond:
            self._native_streams = max(0, self._native_streams - 1)
            self._cond.notify_all()
        LOG.info("live: native H.264 MPEG-TS stream closed")

    def wait_rtsp_ready(self, timeout: float = 12.0) -> bool:
        """Wait until the shim reports the feeder RTSP server running."""
        deadline = time.monotonic() + max(0.1, timeout)
        with self._cond:
            while not self._stop.is_set():
                now = time.monotonic()
                if self.enabled and self._shim_online_locked(now) and self._shim_reported == 1:
                    return True
                rem = deadline - now
                if rem <= 0:
                    return False
                self._cond.wait(min(rem, 0.25))
            return False

    def current_seq(self) -> int:
        with self._cond:
            return self._seq

    def cached_snapshot(self, max_age: float) -> bytes | None:
        """Return the last JPEG if it is at most max_age seconds old (no camera wake)."""
        if max_age <= 0:
            return None
        with self._cond:
            if self._frame is not None and self._frame_ts and (time.time() - self._frame_ts) <= max_age:
                return self._frame
        return None

    def _write_cache(self, data: bytes, force: bool = False) -> None:
        if self._cache_path is None or not data:
            return
        now = time.monotonic()
        with self._cond:
            if not force and now - self._last_cache_write < 10.0:
                return
            self._last_cache_write = now
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._cache_path.with_name(self._cache_path.name + ".tmp")
            tmp.write_bytes(data)
            tmp.replace(self._cache_path)
        except OSError:
            pass

    def wait_frame(self, after_seq: int, timeout: float = 2.0) -> tuple[int, bytes | None]:
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._seq <= after_seq and not self._stop.is_set():
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cond.wait(rem)
            if self._seq > after_seq and self._frame is not None:
                return self._seq, self._frame
            return self._seq, None

    def snapshot(self, timeout: float = 15.0) -> bytes | None:
        if not self.enabled:
            return None
        deadline = time.monotonic() + max(1.0, timeout)
        with self._cond:
            self._snapshot_waiters += 1
            self._demand_until = max(self._demand_until, time.monotonic() + timeout + 0.5)
            start_seq = self._seq
            self._cond.notify_all()
            while self._seq == start_seq and not self._stop.is_set():
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cond.wait(min(rem, 0.5))
            got = self._seq != start_seq and self._frame is not None
            frame = self._frame if got else None
            self._snapshot_waiters = max(0, self._snapshot_waiters - 1)
            if self._viewers == 0:
                if got:
                    self._demand_until = time.monotonic() + self.idle_stop
                elif self._native_viewers == 0:
                    self._demand_until = 0.0
            self._cond.notify_all()
        if frame is not None:
            self._write_cache(frame, force=True)
        return frame

    # -------------------------------------------------------------------- errors
    def report_error(self, msg: str) -> None:
        self._set_error(msg)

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
            LOG.warning("live: %s", msg)

    def _sleep_locked(self, seconds: float) -> None:
        with self._cond:
            self._cond.wait(seconds)

    # -------------------------------------------------------------------- worker
    def _run(self) -> None:
        while not self._stop.is_set():
            with self._cond:
                now = time.monotonic()
                decode_desired = self._decode_desired_locked(now)
                if not decode_desired:
                    container = self._container
                    if container is None:
                        self._cond.wait(0.5)
                        continue
                else:
                    shim_online = self._shim_online_locked(now)
                    if not (shim_online and self._shim_reported == 1):
                        # RTSP is not reported running on the feeder yet; wait for the
                        # shim's next poll instead of hammering a closed port.
                        self._cond.wait(0.25 if shim_online else 0.5)
                        continue
                    container = None

            if not decode_desired:
                self._close_container()
                continue

            self._stream_once()
            # after a stream closes or fails, avoid a tight retry loop
            self._sleep_locked(0.25)

        self._close_container()

    def _close_container(self) -> None:
        with self._cond:
            container = self._container
            self._container = None
            was_open = self._stream_open
            self._stream_open = False
        if container is not None:
            try:
                container.close()
            except Exception:  # noqa: BLE001
                pass
        if was_open:
            LOG.info("live: RTSP stream closed")
            with self._cond:
                self._cond.notify_all()

    def _seek_rtsp(self) -> None:
        """Open one RTSP connection and publish JPEG frames until demand ends."""
        import av  # type: ignore

        container = None
        try:
            try:
                container = av.open(self.rtsp_url, options={"rtsp_transport": "tcp"}, timeout=self.open_timeout)
            except TypeError:
                container = av.open(self.rtsp_url, options={"rtsp_transport": "tcp"})
        except Exception as exc:  # noqa: BLE001
            self._set_error(f"RTSP connect failed: {exc}")
            self._sleep_locked(0.8)
            return

        try:
            vs = container.streams.video[0]
            vs.thread_type = "AUTO"
            with self._cond:
                self._container = container
                self._stream_open = True
                self._stream_opened_wall = time.time()
                self._streams_opened += 1
                self._encode_times.clear()
                self._last_error = ""
                self._last_warn_msg = ""
                self._last_warn_ts = 0.0
            LOG.info(
                "live: RTSP stream opened (%s %sx%s fps=%s)",
                getattr(vs.codec_context, "name", "?"),
                getattr(vs.codec_context, "width", "?"),
                getattr(vs.codec_context, "height", "?"),
                getattr(vs.average_rate, "numerator", "?") if vs.average_rate else "?",
            )
            # Pillow only needed for JPEG re-encoding
            from PIL import Image  # type: ignore

            frame_interval = 1.0 / self.target_fps
            next_emit = 0.0
            for frame in container.decode(vs):
                now = time.monotonic()
                if self._stop.is_set():
                    break
                with self._cond:
                    if not self._decode_desired_locked(now):
                        break
                if next_emit == 0.0:
                    next_emit = now
                if now + 0.001 < next_emit:
                    continue
                try:
                    img = frame.to_image()
                    if self.max_width and img.width > self.max_width:
                        h = max(1, int(round(img.height * self.max_width / img.width)))
                        img = img.resize((self.max_width, h), Image.Resampling.LANCZOS)
                    buf = io.BytesIO()
                    img.save(buf, format="JPEG", quality=self.jpeg_quality)
                    jpeg = buf.getvalue()
                except Exception as exc:  # noqa: BLE001
                    self._set_error(f"JPEG encode failed: {exc}")
                    continue
                if not jpeg:
                    continue
                with self._cond:
                    self._frame = jpeg
                    self._frame_ts = time.time()
                    self._seq += 1
                    self._encode_times.append(now)
                    self._frames_published += 1
                    self._cond.notify_all()
                self._write_cache(jpeg)
                next_emit += frame_interval
                if next_emit < now - frame_interval:
                    # Fell more than one interval behind (stall); resync instead of bursting.
                    next_emit = now + frame_interval
        except Exception as exc:  # noqa: BLE001
            if not self._stop.is_set():
                self._set_error(f"RTSP stream error: {exc}")
        finally:
            try:
                container.close()
            except Exception:  # noqa: BLE001
                pass
            with self._cond:
                if self._container is container:
                    self._container = None
                was_open = self._stream_open
                self._stream_open = False
                self._cond.notify_all()
            if was_open:
                LOG.info("live: RTSP stream closed")

    def _stream_once(self) -> None:
        self._seek_rtsp()
