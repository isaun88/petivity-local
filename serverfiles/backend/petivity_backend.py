#!/usr/bin/env python3
"""petivity-local: local bridge for the Petivity Smart Feeder.

What it does
------------
* Connects to the local Mosquitto (1883) and subscribes to '#'.
* Logs every MQTT message to /data/logs/messages-YYYYMMDD.jsonl.
* Answers the feeder's T=24 object-ingestion requests with local HTTP upload
  URLs and stores the uploaded files under /data/uploads/<OT>/.
* Maintains a persisted state (/data/state.json): status, schedule shadow,
  next feeding time, dispense/activity events, uploads.
* Publishes Home Assistant MQTT Discovery entities + state topics
  (prefix defaults to 'homeassistant'; state topics under petivity/<MID>/...).
* Accepts commands from HA / the web UI: Feed now, Priming, Refresh schedule,
  schedule update.
* Serves a local web dashboard + JSON API + /healthz on :8099.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import ipaddress
import json
import logging
import math
import mimetypes
import os
import re
import secrets
import signal
import sys
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import paho.mqtt.client as mqtt

from petivity_ha import (
    availability_topic,
    base_topic,
    build_discovery_messages,
    build_state_payloads,
    cmd_topic as dev_cmd_topic,
    state_topic as dev_state_topic,
)
from petivity_proto import (
    PORTION_GRAMS_PER_UNIT,
    SHADOW_VERSION,
    T_OBJECT_INGESTION,
    T_SCHEDULE_SHADOW,
    T_SECURE_REMOTE_FUNC,
    build_schedule_wrapper,
    cups_to_portion_units,
    extract_ot_from_url,
    make_upload_link,
    portion_label,
    portion_options,
    portion_units_to_cups,
    topic_c2d,
    upload_link_token,
    validate_portion_units,
    wrap_dispense_now,
    wrap_ping,
    wrap_priming,
    wrap_shadow_request,
    wrap_upload_response,
)
from petivity_state import StateStore, WEEKDAYS, decode_jwt_payload
from petivity_live import LiveVideoManager
from petivity_record import DEFAULT_BOWL_ROI, PetivityRecorder, parse_roi
from petivity_notify import AlertEngine, DiscordNotifier
from petivity_auth import AuthManager

LOG = logging.getLogger("petivity-local")
TOPIC_RE = re.compile(r"^messages/([^/]+)/(\d+)/([^/]+)/(c2d|d2c)$")
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
MAX_STATE_KEY_SIZE = 4096


def _norm_schedule_time(raw: Any) -> str | None:
    """Normalize a schedule HHMM value the same way protocol validation does."""
    if isinstance(raw, int) and not isinstance(raw, bool):
        raw = f"{raw:04d}"
    if not isinstance(raw, str):
        return None
    t = raw.strip()
    if len(t) == 3 and t.isdigit():
        t = "0" + t
    if len(t) != 4 or not t.isdigit() or t[:2] > "23" or t[2:] > "59":
        return None
    return t


def next_skip_expiry(day: str, hhmm: str, tz_name: str, now: float) -> float:
    """Epoch after which a one-shot skipped meal can be restored.

    Finds the next occurrence of ``day`` at ``hhmm`` in the schedule timezone
    strictly after ``now`` and adds 60 s so the whole scheduled minute has
    passed before the meal is put back into the feeder schedule.
    """
    try:
        tz = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001
        tz = timezone.utc
    now_dt = datetime.fromtimestamp(float(now), tz)
    try:
        day_index = WEEKDAYS.index(day)
    except ValueError:
        day_index = 0
    hh, mm = int(hhmm[:2]), int(hhmm[2:])
    cand = None
    for offset in range(0, 15):
        d = now_dt.date() + timedelta(days=offset)
        trial = datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz)
        if trial > now_dt and (trial.weekday() + 1) % 7 == day_index:
            cand = trial
            break
    if cand is None:
        cand = now_dt + timedelta(days=7)
    return cand.timestamp() + 60.0


@dataclass
class Settings:
    mqtt_host: str
    mqtt_port: int
    mqtt_username: str | None
    mqtt_password: str | None
    mqtt_client_id: str
    account_id: str
    device_mid: str
    device_topic_id: str
    device_mk: str
    public_base_url: str
    http_port: int
    data_dir: Path
    enable_upload_responder: bool
    max_upload_bytes: int
    log_level: str
    ha_discovery_prefix: str = "homeassistant"
    enable_ha_discovery: bool = True
    availability_timeout: float = 180.0
    heartbeat_interval: float = 90.0
    enable_live: bool = True
    feeder_rtsp_url: str = "rtsp://192.0.2.20:554/live/0"
    live_idle_stop: float = 8.0
    live_fps: float = 24.0
    live_jpeg_quality: int = 76
    live_max_width: int = 0
    live_shim_timeout: float = 5.0
    live_snapshot_cache_seconds: float = 300.0
    enable_recording: bool = True
    record_model_specs: str = (
        "/data/models/yolox_nano.onnx@416,"
        "/data/models/yolox_tiny.onnx@416,"
        "/data/models/yolox_s.onnx@640"
    )
    record_cat_confidence: float = 0.06
    record_detect_fps: float = 2.0
    record_stop_grace: float = 6.0
    record_pir_watch: float = 30.0
    record_dispense_watch: float = 90.0
    record_min_clip_seconds: float = 2.0
    record_max_clip_seconds: float = 300.0
    record_retention_days: float = 7.0
    record_max_clips: int = 100
    record_roi: str = "0.18,0.32,0.62,1.0"
    discord_webhook_url: str = ""
    discord_recordings_webhook_url: str = ""
    discord_battery_low_pct: int = 20
    discord_alert_cooldown: float = 300.0
    discord_max_upload_mb: float = 9.0
    auth_enabled: bool = True
    auth_idle_hours: float = 24.0
    auth_session_hours: float = 168.0
    feeder_allowed_ips: str = ""
    upload_token_secret: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        account = os.environ.get("ACCOUNT_ID", "ACCOUNT_ID")
        device_mid = os.environ.get("DEVICE_MID", "YOUR_DEVICE_ID")

        def env_bool(name: str, default: bool) -> bool:
            v = os.environ.get(name)
            if v is None:
                return default
            return v.strip().lower() in ("1", "true", "yes", "on")

        return cls(
            mqtt_host=os.environ.get("MQTT_HOST", "mosquitto"),
            mqtt_port=int(os.environ.get("MQTT_PORT", "1883")),
            mqtt_username=os.environ.get("MQTT_USERNAME") or None,
            mqtt_password=os.environ.get("MQTT_PASSWORD") or None,
            mqtt_client_id=os.environ.get("MQTT_CLIENT_ID", "petivity-local"),
            account_id=account,
            device_mid=device_mid,
            device_topic_id=os.environ.get("DEVICE_TOPIC_ID", f"{account}_{device_mid}"),
            device_mk=os.environ.get("DEVICE_MK", "US"),
            public_base_url=os.environ.get("PUBLIC_BASE_URL", "").rstrip("/"),
            http_port=int(os.environ.get("HTTP_PORT", "8099")),
            data_dir=Path(os.environ.get("DATA_DIR", "/data")),
            enable_upload_responder=env_bool("ENABLE_UPLOAD_RESPONDER", True),
            max_upload_bytes=int(os.environ.get("MAX_UPLOAD_MB", "64")) * 1024 * 1024,
            log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
            ha_discovery_prefix=os.environ.get("HA_DISCOVERY_PREFIX", "homeassistant"),
            enable_ha_discovery=env_bool("ENABLE_HA_DISCOVERY", True),
            availability_timeout=float(os.environ.get("AVAILABILITY_TIMEOUT", "180")),
            heartbeat_interval=float(os.environ.get("HEARTBEAT_INTERVAL", "90")),
            enable_live=env_bool("ENABLE_LIVE_VIDEO", True),
            feeder_rtsp_url=os.environ.get("FEEDER_RTSP_URL", "rtsp://192.0.2.20:554/live/0"),
            live_idle_stop=float(os.environ.get("LIVE_IDLE_STOP", "8")),
            live_fps=float(os.environ.get("LIVE_FPS", "24")),
            live_jpeg_quality=int(os.environ.get("LIVE_JPEG_QUALITY", "76")),
            live_max_width=int(os.environ.get("LIVE_MAX_WIDTH", "0")),
            live_shim_timeout=float(os.environ.get("LIVE_SHIM_TIMEOUT", "5")),
            live_snapshot_cache_seconds=float(os.environ.get("LIVE_SNAPSHOT_CACHE_SECONDS", "300")),
            enable_recording=env_bool("ENABLE_RECORDING", True),
            record_model_specs=os.environ.get(
                "RECORD_MODEL_SPECS",
                "/data/models/yolox_nano.onnx@416,/data/models/yolox_tiny.onnx@416,/data/models/yolox_s.onnx@640",
            ),
            record_cat_confidence=float(os.environ.get("RECORD_CAT_CONFIDENCE", "0.06")),
            record_detect_fps=float(os.environ.get("RECORD_DETECT_FPS", "2")),
            record_stop_grace=float(os.environ.get("RECORD_STOP_GRACE", "6")),
            record_pir_watch=float(os.environ.get("RECORD_PIR_WATCH", "30")),
            record_dispense_watch=float(os.environ.get("RECORD_DISPENSE_WATCH", "90")),
            record_min_clip_seconds=float(os.environ.get("RECORD_MIN_CLIP_SECONDS", "2")),
            record_max_clip_seconds=float(os.environ.get("RECORD_MAX_CLIP_SECONDS", "300")),
            record_retention_days=float(os.environ.get("RECORD_RETENTION_DAYS", "7")),
            record_max_clips=int(os.environ.get("RECORD_MAX_CLIPS", "100")),
            record_roi=os.environ.get("RECORD_ROI") or "0.18,0.32,0.62,1.0",
            discord_webhook_url=os.environ.get("DISCORD_WEBHOOK_URL", "").strip(),
            discord_recordings_webhook_url=os.environ.get("DISCORD_RECORDINGS_WEBHOOK_URL", "").strip(),
            discord_battery_low_pct=int(os.environ.get("DISCORD_BATTERY_LOW_PCT", "20")),
            discord_alert_cooldown=float(os.environ.get("DISCORD_ALERT_COOLDOWN", "300")),
            discord_max_upload_mb=float(os.environ.get("DISCORD_MAX_UPLOAD_MB", "9")),
            auth_enabled=env_bool("AUTH_ENABLED", True),
            auth_idle_hours=float(os.environ.get("AUTH_IDLE_HOURS", "24")),
            auth_session_hours=float(os.environ.get("AUTH_SESSION_HOURS", "168")),
            feeder_allowed_ips=os.environ.get("FEEDER_ALLOWED_IPS", "").strip(),
            upload_token_secret=os.environ.get("UPLOAD_TOKEN_SECRET", "").strip(),
        )


class DailyJsonlLog:
    """Thread-safe JSONL file, one file per local calendar day."""

    def __init__(self, directory: Path, prefix: str):
        self.directory = directory
        self.prefix = prefix
        self._lock = threading.Lock()
        self._day: str | None = None
        self._fh = None

    def write(self, obj: dict[str, Any]) -> None:
        now = time.time()
        day = time.strftime("%Y%m%d", time.localtime(now))
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            if self._day != day or self._fh is None:
                if self._fh is not None:
                    self._fh.close()
                self.directory.mkdir(parents=True, exist_ok=True)
                self._fh = open(self.directory / f"{self.prefix}-{day}.jsonl", "a", encoding="utf-8")
                self._day = day
            self._fh.write(line + "\n")
            self._fh.flush()

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                self._fh.close()
                self._fh = None


def safe_component(value: str, fallback: str = "x") -> str:
    v = SAFE_NAME_RE.sub("_", (value or "").strip()).strip("._")
    return v[:120] or fallback


# --------------------------------------------------------------------------- HTTP
class UploadHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    backend: "PetivityBackend"


class RequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "petivity-local/0.2"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        line = fmt % args
        # These endpoints are polled frequently; don't flood the container log.
        for quiet in ("/feeder/rtsp/poll", "/api/state", "/api/live/status", "/healthz"):
            if quiet in line:
                return
        LOG.info("http %s %s", self.client_address[0], line)

    @property
    def app(self) -> "PetivityBackend":
        return self.server.backend  # type: ignore[attr-defined]

    # -- helpers
    def _reply(self, code: int, body: bytes = b"", ctype: str = "text/plain; charset=utf-8", extra: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            if body:
                self.wfile.write(body)
        except OSError:
            pass

    def _reply_json(self, code: int, obj: Any) -> None:
        self._reply(code, json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), "application/json; charset=utf-8")

    def _read_body(self, limit: int = 1024 * 1024) -> bytes | None:
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            return None
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            return b""
        try:
            length = int(length_header)
        except ValueError:
            return None
        if length < 0 or length > limit:
            return None
        data = b""
        while len(data) < length:
            chunk = self.rfile.read(length - len(data))
            if not chunk:
                break
            data += chunk
        return data if len(data) == length else None

    def end_headers(self) -> None:  # noqa: N802
        if not getattr(self, "_base_headers_sent", False):
            self._base_headers_sent = True
            try:
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
            except Exception:  # noqa: BLE001
                pass
        super().end_headers()

    # -- auth / request helpers
    def _client_ip(self) -> str:
        ip = str((self.client_address or ("",))[0] or "")
        if ip.startswith("::ffff:"):
            ip = ip[7:]
        return ip

    def _is_https(self) -> bool:
        try:
            if getattr(self.connection, "cipher", None) is not None:
                return True
        except Exception:  # noqa: BLE001
            pass
        return (self.headers.get("X-Forwarded-Proto") or "").strip().lower() == "https"

    def _cookie(self, name: str) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        try:
            jar = SimpleCookie()
            jar.load(raw)
            morsel = jar.get(name)
            return morsel.value if morsel is not None else None
        except Exception:  # noqa: BLE001
            return None

    def _basic_credentials(self) -> tuple[str, str] | None:
        header = self.headers.get("Authorization") or ""
        if not header.lower().startswith("basic "):
            return None
        try:
            raw = base64.b64decode(header.split(None, 1)[1].strip(), validate=True).decode("utf-8")
        except Exception:  # noqa: BLE001
            return None
        if ":" not in raw:
            return None
        user, password = raw.split(":", 1)
        return user, password

    def _auth_state(self, allow_basic: bool = True) -> tuple[str | None, dict[str, Any] | None]:
        """Return ('session', info), ('basic', info), ('open', info) or (None, None)."""
        if not self.app.cfg.auth_enabled:
            return "open", {"username": "*", "csrf": ""}
        auth = self.app.auth
        token = self._cookie("petivity_session")
        if token:
            sess = auth.authenticate(token)
            if sess:
                return "session", sess
        if allow_basic and self.command in ("GET", "HEAD"):
            creds = self._basic_credentials()
            if creds and auth.verify_basic(creds[0], creds[1], self._client_ip()):
                return "basic", {"username": creds[0], "csrf": ""}
        return None, None

    def _cookie_attr(self) -> str:
        attrs = "Path=/; SameSite=Lax"
        if self._is_https():
            attrs += "; Secure"
        return attrs

    def _send_session_headers(self, token: str, csrf: str, max_age: int) -> None:
        self.send_header(
            "Set-Cookie",
            f"petivity_session={token}; {self._cookie_attr()}; HttpOnly; Max-Age={int(max_age)}",
        )
        self.send_header(
            "Set-Cookie",
            f"petivity_csrf={csrf}; {self._cookie_attr()}; Max-Age={int(max_age)}",
        )

    def _redirect(self, location: str, status: int = 303) -> None:
        self._reply(status, b"", "text/plain; charset=utf-8", {"Location": location})

    def _unauthorized(self, path: str) -> None:
        accept = self.headers.get("Accept") or ""
        wants_html = (
            self.command == "GET"
            and "text/html" in accept
            and not path.startswith(("/api/", "/recordings/", "/uploads/"))
        )
        if wants_html:
            nxt = urllib.parse.quote(self.path if self.path.startswith("/") else "/", safe="/?=&%")
            self._redirect(f"/login?next={nxt}")
            return
        if path.startswith("/api/"):
            self._reply_json(401, {"ok": False, "error": "authentication required"})
        else:
            self._reply(401, b"authentication required\n", "text/plain; charset=utf-8")

    @staticmethod
    def _safe_next(value: str | None) -> str:
        nxt = (value or "/").strip()
        if not nxt.startswith("/") or nxt.startswith("//") or "\\" in nxt or any(ord(c) < 32 for c in nxt):
            return "/"
        if nxt.startswith(("/login", "/logout")):
            return "/"
        return nxt[:512]

    # -- login page
    def _login_html(
        self,
        next_path: str = "/",
        error: str = "",
        status: int = 200,
        username: str = "",
        notice: str = "",
    ) -> None:
        configured = self.app.auth.configured() if self.app.cfg.auth_enabled else True
        if not self.app.cfg.auth_enabled:
            notice = "Authentication is disabled (AUTH_ENABLED=false)."
        elif not configured:
            notice = (
                "No account is configured yet. On the server run: "
                "docker compose exec petivity-local python petivity_auth.py set-password"
            )
        error_html = f'<div class="msg error" role="alert">{html.escape(error)}</div>' if error else ""
        notice_html = f'<div class="msg notice">{html.escape(notice)}</div>' if notice else ""
        disabled = "" if configured else " disabled"
        page = (
            self.app.login_html.replace("{{ERROR_HTML}}", error_html)
            .replace("{{NOTICE_HTML}}", notice_html)
            .replace("{{USERNAME}}", html.escape(username))
            .replace("{{NEXT}}", html.escape(next_path))
            .replace("{{DISABLED}}", disabled)
        )
        csp = (
            "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
            "frame-ancestors 'none'; base-uri 'none'"
        )
        self._reply(status, page.encode("utf-8"), "text/html; charset=utf-8", {"Content-Security-Policy": csp})

    def _handle_login_get(self, parsed: urllib.parse.SplitResult) -> None:
        qs = urllib.parse.parse_qs(parsed.query)
        nxt = self._safe_next((qs.get("next") or ["/"])[0])
        if self.app.cfg.auth_enabled:
            token = self._cookie("petivity_session")
            if token and self.app.auth.authenticate(token):
                self._redirect(nxt)
                return
        self._login_html(next_path=nxt)

    def _handle_login_post(self) -> None:
        if not self.app.cfg.auth_enabled:
            self._redirect("/")
            return
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        wants_json = ctype == "application/json"
        raw = self._read_body(limit=8192)
        if raw is None:
            if wants_json:
                self._reply_json(413, {"ok": False, "error": "request too large"})
            else:
                self._login_html(error="Request too large.", status=413)
            return
        username = password = ""
        nxt = "/"
        if wants_json:
            try:
                data = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:  # noqa: BLE001
                data = None
            if not isinstance(data, dict):
                self._reply_json(400, {"ok": False, "error": "invalid JSON body"})
                return
            username = str(data.get("username") or "")
            password = str(data.get("password") or "")
            nxt = self._safe_next(str(data.get("next") or "/"))
        else:
            try:
                qs = urllib.parse.parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
            except Exception:  # noqa: BLE001
                qs = {}
            username = (qs.get("username") or [""])[0]
            password = (qs.get("password") or [""])[0]
            nxt = self._safe_next((qs.get("next") or ["/"])[0])
        if len(username) > 256 or len(password) > 1024:
            username, password = "", ""
        res = self.app.auth.login(username, password, self._client_ip())
        if res.get("ok"):
            token = str(res["token"])
            csrf = str(res["csrf"])
            max_age = int(res.get("max_age") or 604800)
            LOG.info("auth: login ok for user %r from %s", res.get("username"), self._client_ip())
            if wants_json:
                body = json.dumps({"ok": True, "username": res.get("username"), "csrf": csrf}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self._send_session_headers(token, csrf, max_age)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass
            else:
                self.send_response(303)
                self.send_header("Location", nxt)
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self._send_session_headers(token, csrf, max_age)
                self.end_headers()
            return
        err = str(res.get("error") or "invalid")
        LOG.warning("auth: login failed from %s (%s)", self._client_ip(), err)
        if wants_json:
            code = 429 if err == "rate_limited" else 401
            out: dict[str, Any] = {"ok": False, "error": err}
            if "retry_after" in res:
                out["retry_after"] = int(res["retry_after"])
            self._reply_json(code, out)
            return
        if err == "rate_limited":
            wait_s = int(res.get("retry_after") or 60)
            self._login_html(
                next_path=nxt,
                error=f"Too many failed attempts. Try again in {max(1, (wait_s + 59) // 60)} minute(s).",
                status=429,
                username=username,
            )
        else:
            self._login_html(next_path=nxt, error="Invalid username or password.", status=401, username=username)

    def _handle_healthz(self) -> None:
        out: dict[str, Any] = {"ok": True, "service": "petivity-local", "time": int(time.time())}
        method, _info = self._auth_state(allow_basic=True)
        if method:
            out.update(
                {
                    "uploads": self.app.stats.get("uploads", 0),
                    "messages": self.app.stats.get("messages", 0),
                    "feeder_online": self.app.is_feeder_online(),
                }
            )
        self._reply_json(200, out)

    # -- GET
    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path == "/login":
            self._handle_login_get(parsed)
            return
        if path == "/favicon.ico":
            self._reply(204, b"", "image/x-icon")
            return
        if path == "/healthz":
            self._handle_healthz()
            return
        if path == "/feeder/rtsp/poll":
            if not self.app.cfg.auth_enabled or self.app.feeder_ip_allowed(self._client_ip()):
                self._handle_rtsp_poll(parsed)
            else:
                self._reply_json(403, {"ok": False, "error": "forbidden"})
            return
        method, _info = self._auth_state(allow_basic=True)
        if not method:
            self._unauthorized(path)
            return
        if path in ("/", "/index.html"):
            self._reply(200, self.app.index_html, "text/html; charset=utf-8")
            return
        if path == "/schedule":
            self._reply(200, self.app.schedule_html, "text/html; charset=utf-8")
            return
        if path == "/api/state":
            self._reply_json(200, self.app.public_state())
            return
        if path == "/api/live/status":
            self._reply_json(
                200,
                {
                    "ok": True,
                    "feeder_online": self.app.is_feeder_online(),
                    "live": self.app.live.status(),
                },
            )
            return
        if path == "/api/live/stream.mjpg":
            self._serve_live_mjpeg()
            return
        if path == "/api/live/native.ts":
            self._serve_live_native()
            return
        if path == "/api/live/snapshot.jpg":
            self._serve_live_snapshot(parsed)
            return
        if path == "/api/recordings":
            self._reply_json(
                200,
                {
                    "ok": True,
                    "recorder": self.app.recorder.status(),
                    "recordings": self.app.recorder.list_recordings(limit=200),
                },
            )
            return
        if path.startswith("/recordings/"):
            self._serve_recording(path[len("/recordings/"):])
            return
        if path.startswith("/uploads/"):
            self._serve_upload(path[len("/uploads/"):])
            return
        self._reply(404, b"not found\n")

    def do_HEAD(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        method, _info = self._auth_state(allow_basic=True)
        if not method:
            self._unauthorized(path)
            return
        if path.startswith("/recordings/"):
            self._serve_recording(path[len("/recordings/"):], head_only=True)
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _serve_recording(self, rel: str, head_only: bool = False) -> None:
        filename = urllib.parse.unquote(rel.split("/", 1)[0])
        if not re.match(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,120}\.mp4$", filename) or ".." in filename:
            self._reply(404, b"not found\n")
            return
        base = (self.app.cfg.data_dir / "recordings").resolve()
        target = (base / filename).resolve()
        try:
            target.relative_to(base)
        except Exception:
            self._reply(404, b"not found\n")
            return
        if not target.is_file():
            self._reply(404, b"not found\n")
            return
        try:
            size = target.stat().st_size
        except OSError:
            self._reply(404, b"not found\n")
            return
        start, end = 0, size - 1
        status = 200
        range_header = (self.headers.get("Range") or "").strip()
        if range_header:
            m = re.match(r"^bytes=(\d*)-(\d*)$", range_header)
            if not m or (not m.group(1) and not m.group(2)):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                suffix = int(m.group(2))
                start = max(0, size - suffix)
                end = size - 1
            if start >= size or end < start:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            end = min(end, size - 1)
            status = 206
        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if head_only or length == 0:
            return
        try:
            with open(target, "rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def _handle_rtsp_poll(self, parsed: urllib.parse.SplitResult) -> None:
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            cur = int(qs.get("cur", ["0"])[0])
        except ValueError:
            cur = 0
        try:
            ret = int(qs.get("ret", ["0"])[0])
        except ValueError:
            ret = 0
        want = self.app.live.shim_poll(cur, ret)
        quiet = 1 if bool(self.app.state.data.get("quiet_ir", True)) else 0
        rec = 1 if self.app.recorder.recording_now() else 0
        night = {"auto": 0, "on": 1, "off": 2}.get(
            str(self.app.state.data.get("night_vision") or "auto").strip().lower(), 0
        )
        # First integer is the RTSP demand (old shim reads only the first char);
        # optional flags drive quiet IR-cut, camera-LED fade and night-vision
        # override in the shim (0 auto / 1 on-night / 2 off-day).
        self._reply(200, f"{want} {quiet} {rec} {night}\n".encode("ascii"), "text/plain; charset=utf-8")

    def _serve_live_snapshot(self, parsed: urllib.parse.SplitResult) -> None:
        live = self.app.live
        if not live.enabled:
            self._reply_json(503, {"ok": False, "error": "live video disabled"})
            return
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            timeout = float(qs.get("timeout", ["15"])[0])
        except ValueError:
            timeout = 15.0
        timeout = max(1.0, min(30.0, timeout))
        fresh = (qs.get("fresh", ["0"])[0] or "").strip().lower() in ("1", "true", "yes", "on")
        try:
            max_age = float(qs.get("max_age", [str(self.app.cfg.live_snapshot_cache_seconds)])[0])
        except ValueError:
            max_age = self.app.cfg.live_snapshot_cache_seconds
        if not fresh and max_age > 0:
            cached = live.cached_snapshot(max_age)
            if cached:
                self._reply(200, cached, "image/jpeg")
                return
        frame = live.snapshot(timeout=timeout)
        if not frame:
            status = live.status()
            self._reply_json(
                503,
                {
                    "ok": False,
                    "error": status.get("last_error") or "no frame available yet",
                    "live": status,
                },
            )
            return
        self._reply(200, frame, "image/jpeg")

    def _serve_live_native(self) -> None:
        """Native H.264 passthrough as HTTP MPEG-TS (no re-encode).

        Used as a camera stream_source in Home Assistant: HA's built-in go2rtc
        provider / stream worker reads this URL and relays WebRTC or HLS at the
        source frame rate. Opening the URL counts as demand for the feeder RTSP
        stream just like an MJPEG viewer or snapshot.
        """
        live = self.app.live
        if not live.enabled:
            self._reply_json(503, {"ok": False, "error": "live video disabled"})
            return
        live.register_native_viewer()
        native_opened = False
        container = None
        out_container = None
        try:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                self.wfile.flush()
            except OSError:
                return

            if not live.wait_rtsp_ready(15.0):
                live.report_error("native viewer timed out waiting for feeder RTSP")
                return

            import av  # type: ignore

            deadline = time.monotonic() + 8.0
            last_exc: Exception | None = None
            while not self.app.stop_event.is_set():
                if not live.native_viewer_active():
                    return
                try:
                    container = av.open(live.rtsp_url, options={"rtsp_transport": "tcp"}, timeout=live.open_timeout)
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.25)
            if container is None:
                live.report_error(f"native RTSP connect failed: {last_exc}")
                return

            vs = container.streams.video[0]

            class _HTTPWriter:
                def __init__(self, wfile: Any) -> None:
                    self.wfile = wfile
                    self.total = 0

                def write(self, data: Any) -> int:
                    b = bytes(data)
                    if not b:
                        return 0
                    self.wfile.write(b)
                    self.wfile.flush()
                    self.total += len(b)
                    return len(b)

            out_container = av.open(_HTTPWriter(self.wfile), mode="w", format="mpegts")
            try:
                out_stream = out_container.add_stream_from_template(vs)
            except Exception:  # noqa: BLE001
                out_stream = out_container.add_stream("h264")
                out_stream.codec_context.extradata = vs.codec_context.extradata

            live.native_session_opened()
            native_opened = True
            LOG.info(
                "live: native MPEG-TS relay started (%s %sx%s fps=%s)",
                getattr(vs.codec_context, "name", "?"),
                getattr(vs.codec_context, "width", "?"),
                getattr(vs.codec_context, "height", "?"),
                getattr(vs.average_rate, "numerator", "?") if vs.average_rate else "?",
            )
            first_keyframe = True
            for packet in container.demux(vs):
                if self.app.stop_event.is_set() or not live.native_viewer_active():
                    break
                if packet.dts is None:
                    continue
                if first_keyframe:
                    # Start on an IDR/SPS/PPS boundary so clients joining
                    # mid-GOP don't see "non-existing PPS" errors.
                    if not packet.is_keyframe:
                        continue
                    first_keyframe = False
                packet.stream = out_stream
                out_container.mux(packet)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        except Exception as exc:  # noqa: BLE001
            if not self.app.stop_event.is_set():
                live.report_error(f"native MPEG-TS error: {exc}")
        finally:
            if out_container is not None:
                try:
                    out_container.close()
                except Exception:  # noqa: BLE001
                    pass
            if container is not None:
                try:
                    container.close()
                except Exception:  # noqa: BLE001
                    pass
            if native_opened:
                live.native_session_closed()
            live.unregister_native_viewer()
            self.close_connection = True

    def _serve_live_mjpeg(self) -> None:
        live = self.app.live
        if not live.enabled:
            self._reply_json(503, {"ok": False, "error": "live video disabled"})
            return
        live.register_viewer()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            seq = live.current_seq()
            last_write = time.monotonic()
            while not self.app.stop_event.is_set():
                seq2, frame = live.wait_frame(seq, timeout=2.0)
                if frame is None:
                    # If RTSP never produces a frame (or the client is gone and
                    # we have not noticed yet), give up after 25 s of silence.
                    if time.monotonic() - last_write > 25.0:
                        break
                    continue
                if seq2 <= seq:
                    continue
                seq = seq2
                header = (
                    b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                    + str(len(frame)).encode("ascii")
                    + b"\r\n\r\n"
                )
                try:
                    self.wfile.write(header)
                    self.wfile.write(frame)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    break
                last_write = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            live.unregister_viewer()
            self.close_connection = True

    def _serve_upload(self, rel: str) -> None:
        parts = [urllib.parse.unquote(p) for p in rel.split("/") if p]
        if len(parts) < 2:
            self._reply(404, b"not found\n")
            return
        ot = safe_component(parts[-2])
        filename = safe_component(parts[-1])
        base = (self.app.cfg.data_dir / "uploads").resolve()
        target = (base / ot / filename).resolve()
        try:
            target.relative_to(base)
        except Exception:
            self._reply(404, b"not found\n")
            return
        if not target.is_file():
            self._reply(404, b"not found\n")
            return
        try:
            data = target.read_bytes()
        except OSError:
            self._reply(500, b"read error\n")
            return
        ctype = mimetypes.guess_type(filename)[0]
        if not ctype:
            ctype = "image/jpeg" if ot == "Image" else "application/octet-stream"
        self._reply(200, data, ctype, {"Content-Disposition": f'inline; filename="{filename}"'})

    # -- POST (web API)
    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlsplit(self.path).path
        if path == "/login":
            self._handle_login_post()
            return
        if path == "/logout":
            method, info = self._auth_state(allow_basic=True)
            if not method:
                self._reply_json(401, {"ok": False, "error": "authentication required"})
                return
            if method == "session":
                csrf = self.headers.get("X-CSRF-Token") or ""
                if not hmac.compare_digest(csrf, str((info or {}).get("csrf") or "")):
                    self._reply_json(403, {"ok": False, "error": "invalid CSRF token"})
                    return
                self.app.auth.logout(self._cookie("petivity_session") or "")
            self.send_response(200)
            body = b'{"ok":true}'
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.send_header("Set-Cookie", f"petivity_session=; {self._cookie_attr()}; HttpOnly; Max-Age=0")
            self.send_header("Set-Cookie", f"petivity_csrf=; {self._cookie_attr()}; Max-Age=0")
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass
            return
        method, info = self._auth_state(allow_basic=True)
        if not method:
            self._reply_json(401, {"ok": False, "error": "authentication required"})
            return
        if not path.startswith("/api/"):
            self._reply(404, b"not found\n")
            return
        if method == "session":
            csrf = self.headers.get("X-CSRF-Token") or ""
            if not hmac.compare_digest(csrf, str((info or {}).get("csrf") or "")):
                self._reply_json(403, {"ok": False, "error": "invalid CSRF token"})
                return
        body_raw = self._read_body()
        if body_raw is None:
            self._reply(400, b"bad request body\n")
            return
        try:
            body = json.loads(body_raw.decode("utf-8")) if body_raw else {}
        except Exception:  # noqa: BLE001
            self._reply_json(400, {"ok": False, "error": "invalid JSON body"})
            return
        if not isinstance(body, dict):
            self._reply_json(400, {"ok": False, "error": "JSON object expected"})
            return
        try:
            if path == "/api/feed":
                try:
                    if "cups" in body:
                        portion = cups_to_portion_units(body.get("cups"))
                    elif "portion" in body:
                        portion = validate_portion_units(body.get("portion"))
                    else:
                        portion = validate_portion_units(self.app.state.data.get("feed_portion", 1))
                except ValueError as exc:
                    raise ValueError(str(exc)) from exc
                payload = self.app.action_dispense(portion)
                self._reply_json(
                    200,
                    {
                        "ok": True,
                        "action": "dispense",
                        "portion": portion,
                        "cups": portion_units_to_cups(portion),
                        "grams": portion * PORTION_GRAMS_PER_UNIT,
                        "label": portion_label(portion),
                    },
                )
                return
            if path == "/api/prime":
                self.app.action_priming()
                self._reply_json(200, {"ok": True, "action": "priming"})
                return
            if path == "/api/request_shadow":
                self.app.action_request_shadow()
                self._reply_json(200, {"ok": True, "action": "request_shadow"})
                return
            if path == "/api/schedule":
                payload = self.app.action_schedule(body)
                self._reply_json(200, {"ok": True, "action": "schedule", "sent": payload})
                return
            if path == "/api/notifications/test":
                if not self.app.notifier.active:
                    self._reply_json(
                        400,
                        {
                            "ok": False,
                            "error": "Discord webhook is not configured (set DISCORD_WEBHOOK_URL in .env and restart)",
                        },
                    )
                    return
                ok = self.app.notifier.submit_test()
                self._reply_json(200 if ok else 503, {"ok": ok, "notifications": self.app.notifier.status()})
                return
            if path == "/api/quiet_ir":
                raw_val = body.get("enabled", body.get("value"))
                if isinstance(raw_val, bool):
                    enabled = raw_val
                elif isinstance(raw_val, str) and raw_val.strip().lower() in ("on", "1", "true", "yes", "enable", "enabled"):
                    enabled = True
                elif isinstance(raw_val, str) and raw_val.strip().lower() in ("off", "0", "false", "no", "disable", "disabled"):
                    enabled = False
                else:
                    raise ValueError("enabled must be true/false (or ON/OFF)")
                quiet = self.app.action_quiet_ir(enabled)
                self._reply_json(200, {"ok": True, "quiet_ir": quiet})
                return
            if path == "/api/night_vision":
                mode = self.app.action_night_vision(str(body.get("mode", "")), source="web")
                self._reply_json(200, {"ok": True, "night_vision": mode})
                return
            if path == "/api/bowl_roi":
                raw_val = body.get("enabled", body.get("value"))
                if isinstance(raw_val, bool):
                    enabled = raw_val
                elif isinstance(raw_val, str) and raw_val.strip().lower() in ("on", "1", "true", "yes", "enable", "enabled", "bowl", "bowl_roi"):
                    enabled = True
                elif isinstance(raw_val, str) and raw_val.strip().lower() in ("off", "0", "false", "no", "disable", "disabled", "default"):
                    enabled = False
                else:
                    raise ValueError("enabled must be true/false (or ON/OFF)")
                on = self.app.action_bowl_roi(enabled)
                self._reply_json(200, {"ok": True, "bowl_roi": on})
                return
            if path == "/api/roi":
                reset_val = body.get("reset")
                reset = reset_val is True or (
                    isinstance(reset_val, str) and reset_val.strip().lower() in ("1", "true", "yes")
                )
                if reset:
                    value = self.app.action_reset_roi()
                else:
                    raw_roi = body.get("roi", body.get("value"))
                    if isinstance(raw_roi, (list, str)):
                        value = self.app.action_set_roi(raw_roi)
                    else:
                        raise ValueError("roi must be [x0,y0,x1,y1] normalized 0..1 (or reset:true)")
                self._reply_json(200, {"ok": True, "bowl_roi": value})
                return
            self._reply_json(404, {"ok": False, "error": "unknown API endpoint"})
        except RuntimeError as exc:
            self._reply_json(503, {"ok": False, "error": str(exc)})
        except ValueError as exc:
            self._reply_json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            LOG.exception("API error for %s", path)
            self._reply_json(500, {"ok": False, "error": f"internal error: {exc}"})

    # -- PUT (device uploads)
    def do_PUT(self) -> None:  # noqa: N802
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith("/api/") or path in ("/", "/index.html"):
            self._reply(405, b"method not allowed\n")
            return
        self._receive_upload()

    def do_POST_fallback(self) -> None:  # pragma: no cover - not used
        self._reply(404, b"not found\n")

    def _receive_upload(self) -> None:
        app = self.app
        cfg = app.cfg
        parsed = urllib.parse.urlsplit(self.path)
        raw_parts = [urllib.parse.unquote(p) for p in parsed.path.split("/") if p]
        if len(raw_parts) == 7 and raw_parts[0] == "u":
            # Signed link: /u/<hmac>/<b>/d2c/<mid>/<ot>/<filename>
            token = raw_parts[1]
            rel_parts = raw_parts[2:]
            if not app.verify_upload_token(token, "/".join(rel_parts)):
                self._reply(403, b"forbidden upload link\n")
                return
            parts = rel_parts
        elif len(raw_parts) == 5 and raw_parts[1] == "d2c":
            # Legacy unsigned link (only accepted when auth is disabled).
            if cfg.auth_enabled:
                self._reply(403, b"signed upload link required\n")
                return
            parts = raw_parts
        else:
            self._reply(400, b"bad upload path\n")
            return
        ot = safe_component(parts[-2])
        filename = safe_component(parts[-1])
        if not ot or not filename:
            self._reply(400, b"bad upload path\n")
            return

        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            self._reply(411, b"Content-Length required\n")
            return
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            self._reply(411, b"Content-Length required\n")
            return
        try:
            length = int(length_header)
        except ValueError:
            self._reply(400, b"bad Content-Length\n")
            return
        if length < 0 or length > cfg.max_upload_bytes:
            self._reply(413, b"upload too large\n")
            return

        uploads_root = (cfg.data_dir / "uploads").resolve()
        dest_dir = (uploads_root / ot).resolve()
        try:
            dest_dir.relative_to(uploads_root)
        except Exception:
            self._reply(400, b"bad upload path\n")
            return
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / filename
        n = 1
        while dest.exists():
            stem, suffix = os.path.splitext(filename)
            dest = dest_dir / f"{stem}-{n}{suffix}"
            n += 1
        tmp = dest.with_name(dest.name + f".{uuid.uuid4().hex[:8]}.part")

        remaining = length
        try:
            with open(tmp, "wb") as fh:
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    remaining -= len(chunk)
        except Exception as exc:  # noqa: BLE001
            LOG.exception("upload write failed: %s", exc)
            tmp.unlink(missing_ok=True)
            self._reply(500, b"write failed\n")
            return
        if remaining != 0:
            tmp.unlink(missing_ok=True)
            self._reply(400, b"incomplete upload\n")
            return
        tmp.replace(dest)
        app.stats["uploads"] = app.stats.get("uploads", 0) + 1
        LOG.info("upload stored: %s (%d bytes) -> %s", ot, length, dest)
        app.upload_log.write(
            {
                "ts": round(time.time(), 3),
                "utc": datetime.now(timezone.utc).isoformat(),
                "remote": self.client_address[0],
                "method": self.command,
                "path": parsed.path,
                "ot": ot,
                "filename": filename,
                "stored": str(dest),
                "bytes": length,
            }
        )
        app.state.add_upload(ot, dest.name, length, f"/uploads/{ot}/{dest.name}")
        app.on_state_changed()
        if ot == "Image":
            app.recorder.notify("image_upload")
        self._reply(200, b"OK\n")


# --------------------------------------------------------------------------- backend
class PetivityBackend:
    def __init__(self, settings: Settings):
        self.cfg = settings
        self.stop_event = threading.Event()
        self.state = StateStore(settings.data_dir, settings.device_mid)
        self.message_log = DailyJsonlLog(settings.data_dir / "logs", "messages")
        self.upload_log = DailyJsonlLog(settings.data_dir / "logs", "uploads")
        self.stats: dict[str, int] = {"uploads": 0, "messages": 0}
        self.httpd: UploadHTTPServer | None = None
        self.client: mqtt.Client | None = None
        self._client_lock = threading.Lock()
        self._connected = False
        self._last_ping = 0.0
        self._last_shadow_req = 0.0
        self._started_at = time.time()
        self._schedule_lock = threading.Lock()
        self._last_state_pub: dict[str, str] = {}
        self._last_avail_pub: str | None = None
        self.web_dir = Path(__file__).resolve().parent / "web"
        index = self.web_dir / "index.html"
        self.index_html = index.read_bytes() if index.is_file() else b"<h1>petivity-local</h1>"
        schedule = self.web_dir / "schedule.html"
        self.schedule_html = schedule.read_bytes() if schedule.is_file() else b"<h1>Schedule</h1>"
        login = self.web_dir / "login.html"
        self.login_html = (
            login.read_text(encoding="utf-8")
            if login.is_file()
            else "<h1>Petivity Smart Feeder</h1>{{ERROR_HTML}}{{NOTICE_HTML}}"
        )
        self.auth = AuthManager(
            Path(settings.data_dir) / "auth.json",
            session_ttl=settings.auth_session_hours * 3600.0,
            idle_ttl=settings.auth_idle_hours * 3600.0,
        )
        self.feeder_ips = self._compute_feeder_ips(settings)
        self.upload_secret = self._load_upload_secret()
        self.live = LiveVideoManager(
            settings.feeder_rtsp_url,
            enabled=settings.enable_live,
            idle_stop=settings.live_idle_stop,
            target_fps=settings.live_fps,
            jpeg_quality=settings.live_jpeg_quality,
            max_width=settings.live_max_width,
            shim_timeout=settings.live_shim_timeout,
            cache_path=settings.data_dir / "live_last.jpg",
        )
        self.recorder = PetivityRecorder(
            self.live,
            settings.data_dir / "recordings",
            enabled=settings.enable_recording,
            model_specs=settings.record_model_specs,
            confidence=settings.record_cat_confidence,
            detect_fps=settings.record_detect_fps,
            stop_grace=settings.record_stop_grace,
            pir_watch=settings.record_pir_watch,
            dispense_watch=settings.record_dispense_watch,
            min_clip_seconds=settings.record_min_clip_seconds,
            max_clip_seconds=settings.record_max_clip_seconds,
            retention_days=settings.record_retention_days,
            max_clips=settings.record_max_clips,
            on_finished=self._on_recording_finished,
            use_roi=bool(self.state.data.get("bowl_roi", True)),
            roi=parse_roi(self.state.data.get("record_roi"))
            or parse_roi(settings.record_roi)
            or DEFAULT_BOWL_ROI,
        )
        self.default_record_roi = parse_roi(settings.record_roi) or DEFAULT_BOWL_ROI
        self.notifier = DiscordNotifier(
            alert_webhook=settings.discord_webhook_url,
            recording_webhook=settings.discord_recordings_webhook_url,
            data_dir=settings.data_dir,
            enabled=True,
            battery_low_pct=settings.discord_battery_low_pct,
            alert_cooldown=settings.discord_alert_cooldown,
            max_upload_bytes=max(1, int(settings.discord_max_upload_mb * 1024 * 1024)),
        )
        self.alerts = AlertEngine(
            battery_low_pct=settings.discord_battery_low_pct,
            cooldown=settings.discord_alert_cooldown,
        )
        self._heartbeat: threading.Thread | None = None

    def _on_recording_finished(self, meta: dict[str, Any]) -> None:
        try:
            size_mb = float(meta.get("bytes") or 0) / (1024.0 * 1024.0)
            self.state.add_event(
                "recording",
                f"Recording: {float(meta.get('duration') or 0):.1f}s, {size_mb:.1f} MB",
                dict(meta),
            )
        except Exception:  # noqa: BLE001
            LOG.exception("failed to record recording event")
        try:
            if self.notifier.active:
                self.notifier.submit_recording(meta, self.recorder.recordings_dir)
        except Exception:  # noqa: BLE001
            LOG.exception("failed to queue recording for Discord")

    # ---- auth / upload-link helpers
    @staticmethod
    def _compute_feeder_ips(settings: Settings) -> set[str]:
        ips: set[str] = {"127.0.0.1", "::1"}
        candidates = [p.strip() for p in (settings.feeder_allowed_ips or "").split(",") if p.strip()]
        if not candidates and settings.feeder_rtsp_url:
            try:
                host = urllib.parse.urlsplit(settings.feeder_rtsp_url).hostname or ""
                if host:
                    candidates.append(host)
            except Exception:  # noqa: BLE001
                pass
        for item in candidates:
            try:
                ips.add(str(ipaddress.ip_address(item)))
            except ValueError:
                continue
        return ips

    def feeder_ip_allowed(self, ip: str) -> bool:
        try:
            norm = str(ipaddress.ip_address(str(ip or "")))
        except ValueError:
            return False
        return norm in self.feeder_ips

    def _load_upload_secret(self) -> bytes:
        env = (self.cfg.upload_token_secret or "").strip()
        if env:
            return env.encode("utf-8")
        path = self.cfg.data_dir / "upload_secret"
        try:
            data = path.read_bytes().strip()
            if len(data) >= 16:
                return data
        except OSError:
            pass
        data = secrets.token_hex(32).encode("ascii")
        try:
            self.cfg.data_dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + f".{secrets.token_hex(4)}.tmp")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data + b"\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except OSError:
            LOG.warning("could not persist upload token secret at %s", path, exc_info=True)
        return data

    def verify_upload_token(self, token: str, rel: str) -> bool:
        expected = upload_link_token(self.upload_secret, rel)
        return hmac.compare_digest(str(token or ""), expected)

    # ---- state helpers
    def is_feeder_online(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        last = float(self.state.data.get("last_d2c_ts") or 0)
        return bool(self._connected and last > 0 and (now - last) <= self.cfg.availability_timeout)

    def public_state(self) -> dict[str, Any]:
        snap = self.state.snapshot()
        snap["feeder_online"] = self.is_feeder_online()
        snap["server_time"] = time.time()
        snap["device_mid"] = self.cfg.device_mid
        snap["account_id"] = self.cfg.account_id
        snap["ha_discovery_enabled"] = self.cfg.enable_ha_discovery
        snap["mqtt_connected"] = self._connected
        try:
            feed_units = validate_portion_units(snap.get("feed_portion", 1))
        except ValueError:
            feed_units = 1
        snap["feed_portion"] = feed_units
        snap["feed_cups"] = portion_units_to_cups(feed_units)
        snap["feed_label"] = portion_label(feed_units)
        snap["portion_options"] = portion_options()
        snap["live"] = self.live.status()
        snap["recorder"] = self.recorder.status()
        snap["recordings"] = self.recorder.list_recordings(limit=60)
        snap["quiet_ir"] = bool(snap.get("quiet_ir", True))
        snap["night_vision"] = str(snap.get("night_vision") or "auto").strip().lower()
        if snap["night_vision"] not in ("auto", "on", "off"):
            snap["night_vision"] = "auto"
        snap["bowl_roi"] = bool(snap.get("bowl_roi", True))
        snap["notifications"] = self.notifier.status()
        return snap

    def on_state_changed(self) -> None:
        self._sync_state()

    # ---- MQTT callbacks (paho-mqtt 2.x, CallbackAPIVersion.VERSION2)
    def _on_connect(self, client, userdata, flags, reason_code, properties=None):  # noqa: ANN001
        failed = getattr(reason_code, "is_failure", None)
        if failed is None:
            failed = reason_code != 0
        if failed:
            LOG.error("MQTT connect refused: %s", reason_code)
            return
        self._connected = True
        LOG.info("MQTT connected to %s:%d", self.cfg.mqtt_host, self.cfg.mqtt_port)
        res = client.subscribe("#", qos=1)
        LOG.info("MQTT subscribed '#' qos=1 (result=%s)", res)
        if self.cfg.enable_ha_discovery:
            self._publish_ha_discovery(client)
        self._last_state_pub = {}
        self._last_avail_pub = None
        self._sync_state(client, force=True)
        # Ask the feeder for its current schedule/timezone shadow on every (re)connect.
        # It is harmless if the feeder is offline at this moment; the heartbeat retries.
        try:
            self.action_request_shadow()
        except Exception:  # noqa: BLE001
            LOG.debug("initial shadow request failed", exc_info=True)

    def _on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties=None):  # noqa: ANN001
        self._connected = False
        if not self.stop_event.is_set():
            LOG.warning("MQTT disconnected: %s (client will reconnect)", reason_code)

    def _on_message(self, client, userdata, msg):  # noqa: ANN001
        try:
            self._handle_message(client, msg)
        except Exception:  # noqa: BLE001
            LOG.exception("error handling MQTT message on %s", getattr(msg, "topic", "?"))

    # ---- MQTT publishing
    def _publish(self, topic: str, payload: str, *, retain: bool = True, qos: int = 1) -> bool:
        with self._client_lock:
            client = self.client
        if client is None or not self._connected:
            return False
        info = client.publish(topic, payload, qos=qos, retain=retain)
        if info.rc != 0:
            LOG.warning("MQTT publish failed rc=%s topic=%s", info.rc, topic)
            return False
        return True

    def _publish_ha_discovery(self, client) -> None:
        try:
            msgs = build_discovery_messages(self.cfg)
        except Exception:  # noqa: BLE001
            LOG.exception("failed to build HA discovery messages")
            return
        for topic, config in msgs:
            payload = json.dumps(config, ensure_ascii=False, separators=(",", ":"))
            client.publish(topic, payload, qos=1, retain=True)
        LOG.info("published HA discovery for %d entities (prefix=%s)", len(msgs), self.cfg.ha_discovery_prefix)

    def _sync_state(self, client=None, force: bool = False) -> None:
        if not self._connected:
            return
        mid = self.cfg.device_mid
        desired = build_state_payloads(self.state.snapshot())
        keys = set(desired) | set(self._last_state_pub)
        for key in sorted(keys):
            val = desired.get(key)
            if val is None:
                continue
            if force or self._last_state_pub.get(key) != val:
                ok = self._publish(dev_state_topic(mid, key), val, retain=True)
                if ok:
                    self._last_state_pub[key] = val
        av = "online" if self.is_feeder_online() else "offline"
        if force or self._last_avail_pub != av:
            if self._publish(availability_topic(mid), av, retain=True):
                self._last_avail_pub = av

    def _send_c2d(self, t: int, payload: dict[str, Any]) -> dict[str, Any]:
        with self._client_lock:
            client = self.client
        if client is None or not self._connected:
            raise RuntimeError("MQTT broker is not connected")
        topic = topic_c2d(self.cfg.account_id, t, self.cfg.device_topic_id)
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        info = client.publish(topic, text, qos=1, retain=False)
        if info.rc != 0:
            raise RuntimeError(f"MQTT publish failed rc={info.rc}")
        LOG.info("sent c2d T=%d (%d bytes) topic=%s", t, len(text), topic)
        return payload

    # ---- actions (shared by HA commands and web API)
    def action_ping(self) -> dict[str, Any]:
        return self._send_c2d(T_SECURE_REMOTE_FUNC, wrap_ping(self.cfg.account_id, self.cfg.device_mid))

    def action_dispense(self, portion: int) -> dict[str, Any]:
        units = validate_portion_units(portion)  # 1/8-cup units, 1..6
        payload = wrap_dispense_now(self.cfg.account_id, self.cfg.device_mid, units)
        self._send_c2d(T_SECURE_REMOTE_FUNC, payload)
        self.state.set_feed_portion(units)
        self._sync_state()
        return payload

    def action_priming(self) -> dict[str, Any]:
        return self._send_c2d(T_SECURE_REMOTE_FUNC, wrap_priming(self.cfg.account_id, self.cfg.device_mid))

    def action_request_shadow(self) -> dict[str, Any]:
        self._last_shadow_req = time.time()
        return self._send_c2d(T_SCHEDULE_SHADOW, wrap_shadow_request(self.cfg.account_id, self.cfg.device_mid, self.cfg.device_mk))

    def action_quiet_ir(self, enabled: bool, source: str = "web") -> bool:
        """Persist the Quiet IR setting (HA switch / dashboard button)."""
        value = bool(enabled)
        self.state.set_quiet_ir(value)
        LOG.info("quiet IR mode %s (%s)", "enabled" if value else "disabled", source)
        self._sync_state()
        return value

    def action_night_vision(self, mode: str, source: str = "web") -> str:
        """Persist the night-vision override: auto / on (night) / off (day)."""
        value = self.state.set_night_vision(mode)
        LOG.info("night vision mode %s (%s)", value, source)
        self._sync_state()
        return value

    def action_bowl_roi(self, enabled: bool, source: str = "web") -> bool:
        """Persist bowl-ROI detection gating (off = default full-frame detection)."""
        value = self.state.set_bowl_roi(bool(enabled))
        self.recorder.set_use_roi(value)
        LOG.info(
            "bowl ROI detection %s (%s)",
            "enabled" if value else "disabled (default full-frame detection)",
            source,
        )
        self._sync_state()
        return value

    def action_set_roi(self, roi: Any, source: str = "web") -> list[float]:
        """Update and persist the recorder's bowl ROI box (normalized 0..1)."""
        parsed = parse_roi(roi)
        if parsed is None:
            raise ValueError("roi must be x0,y0,x1,y1 with 0<=x0<x1<=1 and 0<=y0<y1<=1")
        value = self.recorder.set_roi(parsed)
        self.state.set_record_roi(value)
        LOG.info("bowl ROI updated to %s (%s)", ",".join(f"{v:.3f}" for v in value), source)
        return value

    def action_reset_roi(self, source: str = "web") -> list[float]:
        """Reset the bowl ROI box to RECORD_ROI / the built-in default."""
        value = self.recorder.set_roi(self.default_record_roi)
        self.state.clear_record_roi()
        LOG.info("bowl ROI reset to %s (%s)", ",".join(f"{v:.3f}" for v in value), source)
        return value

    def action_schedule(self, schedule_obj: Any, source: str = "web") -> dict[str, Any]:
        """Apply a full-week schedule update.

        Entries may carry an optional ``skip: true`` flag (UI-only; stripped
        before sending to the feeder). Skipped meals are removed from the
        feeder's weekly schedule and tracked in state for one-shot restore
        after their scheduled time passes.
        """
        with self._schedule_lock:
            payload = build_schedule_wrapper(self.cfg.account_id, self.cfg.device_mid, self.cfg.device_mk, schedule_obj)
            m = payload.get("M") if isinstance(payload.get("M"), dict) else {}
            base_sch = m.get("SCH") if isinstance(m.get("SCH"), dict) else {}
            raw_sch: Any = None
            if isinstance(schedule_obj, dict):
                raw_sch = schedule_obj.get("SCH") if "SCH" in schedule_obj else schedule_obj
            skip_keys: set[tuple[str, str]] = set()
            if isinstance(raw_sch, dict):
                for day, entries in raw_sch.items():
                    if day not in WEEKDAYS or not isinstance(entries, list):
                        continue
                    for e in entries:
                        if isinstance(e, dict) and bool(e.get("skip")):
                            t = _norm_schedule_time(e.get("time"))
                            if t:
                                skip_keys.add((day, t))

            shadow = self.state.data.get("shadow") if isinstance(self.state.data.get("shadow"), dict) else {}
            tz = str(m.get("TZN") or shadow.get("TZN") or "UTC")
            prev_tz = str(shadow.get("TZN") or tz)
            now = time.time()
            old_skips: dict[tuple[str, str], dict[str, Any]] = {}
            for s in self.state.data.get("schedule_skips") or []:
                if isinstance(s, dict) and isinstance(s.get("day"), str) and isinstance(s.get("time"), str):
                    old_skips[(s["day"], s["time"])] = s

            new_skips: list[dict[str, Any]] = []
            for day in WEEKDAYS:
                for e in base_sch.get(day, []):
                    key = (day, e["time"])
                    if key not in skip_keys:
                        continue
                    expires = 0.0
                    old = old_skips.get(key)
                    if old and tz == prev_tz:
                        try:
                            old_exp = float(old.get("expires_ts") or 0)
                        except (TypeError, ValueError):
                            old_exp = 0.0
                        if old_exp > now:
                            expires = old_exp
                    if expires <= 0:
                        expires = next_skip_expiry(day, e["time"], tz, now)
                    new_skips.append(
                        {"day": day, "time": e["time"], "num": int(e["num"]), "expires_ts": float(expires)}
                    )

            filtered: dict[str, list[dict[str, Any]]] = {}
            for day, entries in base_sch.items():
                filtered[day] = [dict(e) for e in entries if (day, e["time"]) not in skip_keys]
            feed_body: dict[str, Any] = {"V": m.get("V"), "SCH": filtered}
            if "TZN" in m:
                feed_body["TZN"] = m["TZN"]
            feed_payload = build_schedule_wrapper(
                self.cfg.account_id, self.cfg.device_mid, self.cfg.device_mk, feed_body
            )
            self._send_c2d(T_SCHEDULE_SHADOW, feed_payload)
            self.state.set_schedule_tracking(new_skips, [])
            total = sum(len(v) for v in base_sch.values())
            LOG.info(
                "schedule sent (%s): %d meal(s), %d skipped active",
                source, total, len(new_skips),
            )
            for s in new_skips:
                LOG.info(
                    "  skipped meal: %s %s num=%d clears after %s",
                    s["day"], s["time"], s["num"],
                    datetime.fromtimestamp(s["expires_ts"], timezone.utc).isoformat(timespec="seconds"),
                )
            return feed_payload

    def _restore_schedule_payload(
        self,
        shadow: dict[str, Any],
        skips: list[dict[str, Any]],
        pending: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Build a T=15 payload that re-adds expired skips (leaving active skips out)."""
        sh_sch = shadow.get("SCH") if isinstance(shadow.get("SCH"), dict) else {}
        by_day: dict[str, dict[str, int]] = {day: {} for day in WEEKDAYS}
        for day in WEEKDAYS:
            entries = sh_sch.get(day)
            if not isinstance(entries, list):
                continue
            for e in entries:
                if not isinstance(e, dict):
                    continue
                t = _norm_schedule_time(e.get("time"))
                num = e.get("num")
                if t is None or isinstance(num, bool) or not isinstance(num, (int, float)):
                    continue
                if isinstance(num, float) and (not math.isfinite(num) or int(num) != num):
                    continue
                num_i = int(num)
                if 1 <= num_i <= 6:
                    by_day[day][t] = num_i
        for p in pending:
            day, t, num = p.get("day"), p.get("time"), p.get("num")
            if day in by_day and isinstance(t, str) and len(t) == 4 and t.isdigit():
                try:
                    num_i = int(num)
                except (TypeError, ValueError):
                    continue
                if 1 <= num_i <= 6:
                    by_day[day][t] = num_i
        for s in skips:
            day, t = s.get("day"), s.get("time")
            if day in by_day and isinstance(t, str):
                by_day[day].pop(t, None)
        sch = {day: [{"time": t, "num": by_day[day][t]} for t in sorted(by_day[day])] for day in WEEKDAYS}
        obj = {
            "V": shadow.get("V") or SHADOW_VERSION,
            "TZN": shadow.get("TZN") or "UTC",
            "SCH": sch,
        }
        try:
            return build_schedule_wrapper(self.cfg.account_id, self.cfg.device_mid, self.cfg.device_mk, obj)
        except Exception:  # noqa: BLE001
            LOG.exception("failed to build schedule restore payload")
            return None

    def _process_skipped_meals(self, now: float | None = None) -> None:
        """Expire one-shot meal skips and restore them in the feeder schedule."""
        with self._schedule_lock:
            now = time.time() if now is None else float(now)
            data = self.state.snapshot()
            skips = [dict(s) for s in (data.get("schedule_skips") or []) if isinstance(s, dict)]
            pending = [dict(p) for p in (data.get("schedule_pending_restore") or []) if isinstance(p, dict)]
            expired: list[dict[str, Any]] = []
            remaining: list[dict[str, Any]] = []
            for s in skips:
                try:
                    exp = float(s.get("expires_ts") or 0)
                except (TypeError, ValueError):
                    exp = 0.0
                if exp <= now:
                    expired.append(s)
                else:
                    remaining.append(s)
            if expired:
                pmap: dict[tuple[Any, Any], dict[str, Any]] = {}
                for p in pending:
                    try:
                        num_i = int(p.get("num") or 1)
                    except (TypeError, ValueError):
                        num_i = 1
                    pmap[(p.get("day"), p.get("time"))] = {"day": p.get("day"), "time": p.get("time"), "num": num_i}
                for s in expired:
                    try:
                        num_i = int(s.get("num") or 1)
                    except (TypeError, ValueError):
                        num_i = 1
                    pmap[(s.get("day"), s.get("time"))] = {"day": s.get("day"), "time": s.get("time"), "num": num_i}
                pending = list(pmap.values())
                self.state.set_schedule_tracking(remaining, pending)
                skips = remaining
                LOG.info("schedule skip expired for %d meal(s); restoring schedule", len(expired))
                for s in expired:
                    LOG.info("  skip cleared: %s %s", s.get("day"), s.get("time"))
            if not pending:
                return
            shadow = data.get("shadow") if isinstance(data.get("shadow"), dict) else {}
            sh_sch = shadow.get("SCH") if isinstance(shadow.get("SCH"), dict) else {}

            def present(p: dict[str, Any]) -> bool:
                entries = sh_sch.get(p.get("day"))
                if not isinstance(entries, list):
                    return False
                for e in entries:
                    if not isinstance(e, dict):
                        continue
                    if str(e.get("time")) == str(p.get("time")):
                        try:
                            if int(e.get("num") or 0) == int(p.get("num") or 0):
                                return True
                        except (TypeError, ValueError):
                            continue
                return False

            if all(present(p) for p in pending):
                self.state.set_schedule_tracking(skips, [])
                LOG.info("schedule restore confirmed for %d meal(s)", len(pending))
                return
            if not self._connected or not self.is_feeder_online():
                return
            restore = self._restore_schedule_payload(shadow, skips, pending)
            if restore is None:
                return
            try:
                self._send_c2d(T_SCHEDULE_SHADOW, restore)
                LOG.info("schedule restore sent to feeder (%d pending meal(s))", len(pending))
            except Exception as exc:  # noqa: BLE001
                LOG.warning("schedule restore send failed: %s", exc)

    # ---- incoming message handling
    def _handle_message(self, client, msg) -> None:  # noqa: ANN001
        topic = msg.topic or ""
        raw = msg.payload
        text = raw.decode("utf-8", "replace")
        # Commands from Home Assistant / other local clients (not from the device)
        if topic.startswith(base_topic(self.cfg.device_mid) + "/cmd/"):
            self._handle_command(topic, text)
            return

        parsed: Any = None
        try:
            parsed = json.loads(text)
        except Exception:  # noqa: BLE001
            parsed = None

        m = TOPIC_RE.match(topic)
        b = t = tid = None
        direction = "other"
        if m:
            b, t_str, tid, direction = m.groups()
            t = int(t_str)

        record: dict[str, Any] = {
            "ts": round(time.time(), 3),
            "utc": datetime.now(timezone.utc).isoformat(),
            "topic": topic,
            "direction": direction,
            "b": b,
            "t": t,
            "topic_id": tid,
            "qos": int(msg.qos),
            "retain": bool(msg.retain),
            "payload": parsed if parsed is not None else text,
        }
        if isinstance(parsed, dict):
            mm = parsed.get("M")
            sm = mm.get("SM") if isinstance(mm, dict) else None
            if isinstance(sm, str) and sm.count(".") >= 1:
                dec = decode_jwt_payload(sm)
                if isinstance(dec, dict):
                    record["sm_decoded"] = dec
        self.message_log.write(record)
        self.stats["messages"] = self.stats.get("messages", 0) + 1

        summary = ""
        if isinstance(parsed, dict):
            mm = parsed.get("M")
            if isinstance(mm, dict):
                summary = " M={" + ",".join(sorted(mm.keys())) + "}"
                if "OT" in mm:
                    summary += f" OT={mm.get('OT')}"
                if "SUB" in mm:
                    summary += f" SUB={mm.get('SUB')}"

        if direction == "d2c":
            ts = time.time()
            self.state.touch(ts)
            prev_status = self.state.status_copy()
            changed = None
            if parsed is not None:
                changed = self.state.apply_d2c(t, parsed, ts)
                self._maybe_recording_trigger(t, parsed)
                self._maybe_alerts(t, parsed, prev_status)
            else:
                self.state.save()
            if t != 29 or changed in ("dispense", "activity", "shadow", "device_info"):
                LOG.info("d2c T=%s len=%d%s%s", t, len(raw), summary, f" changed={changed}" if changed else "")
            else:
                LOG.debug("d2c T=%s len=%d%s", t, len(raw), summary)
            if (
                t == T_OBJECT_INGESTION
                and self.cfg.enable_upload_responder
                and isinstance(parsed, dict)
            ):
                self._answer_upload_request(client, b or self.cfg.account_id, t, parsed)
            self._sync_state(client)
        elif direction == "c2d":
            LOG.debug("c2d T=%s len=%d%s", t, len(raw), summary)
        else:
            LOG.debug("mqtt topic=%s len=%d", topic, len(raw))

    def _maybe_recording_trigger(self, t: int | None, parsed: Any) -> None:
        """Start/expand a recorder watch window from feeder events."""
        if t != 29 or not isinstance(parsed, dict):
            return
        m = parsed.get("M")
        if not isinstance(m, dict):
            return
        sub = m.get("SUB")
        pl = m.get("PL")
        if not isinstance(pl, dict):
            return
        if sub == 4:
            self.recorder.notify("dispense")
        elif sub == 3 and pl.get("PIR") is True:
            self.recorder.notify("pir")

    def _maybe_alerts(self, t: int | None, parsed: Any, prev_status: dict[str, Any]) -> None:
        """Evaluate feeder status/dispense changes for Discord alerts."""
        try:
            if t != 29 or not isinstance(parsed, dict):
                return
            m = parsed.get("M")
            if not isinstance(m, dict):
                return
            sub = m.get("SUB")
            pl = m.get("PL")
            if not isinstance(pl, dict):
                return
            if sub == 4:
                self.alerts.on_dispense(pl, self.notifier)
            elif sub == 3 or ("Battery" in pl and "Bowl" in pl and "Portion" not in pl):
                self.alerts.on_status(prev_status, self.state.status_copy(), self.notifier)
        except Exception:  # noqa: BLE001
            LOG.exception("alert evaluation failed")

    def _answer_upload_request(self, client, b: str, t: int, obj: dict[str, Any]) -> None:
        if not self.cfg.public_base_url:
            LOG.error("T=24 upload request received but PUBLIC_BASE_URL is empty; cannot answer")
            return
        mm = obj.get("M")
        if not isinstance(mm, dict):
            LOG.warning("T=24 request without object M; ignoring")
            return
        ot = mm.get("OT")
        cron = mm.get("CRON")
        if not isinstance(ot, str) or not ot:
            LOG.warning("T=24 request without M.OT; ignoring")
            return
        try:
            link = make_upload_link(
                self.cfg.public_base_url,
                b or self.cfg.account_id,
                self.cfg.device_mid,
                ot,
                cron,
                token_secret=self.upload_secret,
            )
        except Exception as exc:  # noqa: BLE001
            LOG.error("cannot build upload link for OT=%r: %s", ot, exc)
            return
        if extract_ot_from_url(link) != ot:
            LOG.error("internal error: upload link %s does not expose OT %s", link, ot)
            return
        resp = wrap_upload_response(self.cfg.account_id, self.cfg.device_mid, self.cfg.device_mk, link)
        topic = topic_c2d(b or self.cfg.account_id, t, self.cfg.device_topic_id)
        payload = json.dumps(resp, separators=(",", ":"))
        info = client.publish(topic, payload, qos=1)
        LOG.info("T=24 OT=%s CRON=%s -> %s (publish rc=%s mid=%s)", ot, cron, link, info.rc, info.mid)

    def _handle_command(self, topic: str, text: str) -> None:
        cmd = topic.rsplit("/", 1)[-1]
        LOG.info("local command: %s payload=%s", cmd, text[:160])
        try:
            if cmd == "feed_portion":
                # HA number publishes cups (e.g. "0.25"); plain integers stay
                # compatible with legacy 1/8-cup units (1..6).
                raw = text.strip()
                if "." in raw:
                    portion = cups_to_portion_units(raw)
                else:
                    portion = validate_portion_units(raw)
                if not self.state.set_feed_portion(portion):
                    LOG.warning("rejected feed_portion=%r", raw)
                    return
                self._sync_state()
            elif cmd == "feed_now":
                portion = int(self.state.data.get("feed_portion", 1))
                self.action_dispense(portion)
            elif cmd == "prime":
                self.action_priming()
            elif cmd == "request_shadow":
                self.action_request_shadow()
            elif cmd == "schedule":
                obj = json.loads(text)
                self.action_schedule(obj, source="mqtt")
            elif cmd == "quiet_ir":
                value = text.strip().lower()
                if value in ("on", "1", "true", "yes", "enable", "enabled"):
                    self.action_quiet_ir(True, source="mqtt")
                elif value in ("off", "0", "false", "no", "disable", "disabled"):
                    self.action_quiet_ir(False, source="mqtt")
                else:
                    LOG.warning("rejected quiet_ir=%r", text[:40])
                    return
            elif cmd == "night_vision":
                value = text.strip().lower()
                if value in ("auto", "on", "off"):
                    self.action_night_vision(value, source="mqtt")
                else:
                    LOG.warning("rejected night_vision=%r", text[:40])
                    return
            elif cmd == "bowl_roi":
                value = text.strip().lower()
                if value in ("on", "1", "true", "yes", "enable", "enabled"):
                    self.action_bowl_roi(True, source="mqtt")
                elif value in ("off", "0", "false", "no", "disable", "disabled"):
                    self.action_bowl_roi(False, source="mqtt")
                else:
                    LOG.warning("rejected bowl_roi=%r", text[:40])
                    return
            elif cmd == "ping":
                self.action_ping()
            else:
                LOG.warning("unknown command topic %s", topic)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("command %s failed: %s", cmd, exc)

    # ---- HTTP server
    def start_http(self) -> None:
        self.cfg.data_dir.mkdir(parents=True, exist_ok=True)
        (self.cfg.data_dir / "logs").mkdir(parents=True, exist_ok=True)
        (self.cfg.data_dir / "uploads").mkdir(parents=True, exist_ok=True)
        server = UploadHTTPServer(("0.0.0.0", self.cfg.http_port), RequestHandler)
        server.backend = self
        self.httpd = server
        threading.Thread(target=server.serve_forever, name="http", daemon=True).start()
        LOG.info("web UI + upload server listening on 0.0.0.0:%d", self.cfg.http_port)

    # ---- heartbeat / availability watchdog
    def _heartbeat_loop(self) -> None:
        try:
            self._process_skipped_meals()
        except Exception:  # noqa: BLE001
            LOG.exception("schedule skip processing failed")
        while not self.stop_event.wait(10):
            try:
                now = time.time()
                self._process_skipped_meals(now)
                self._sync_state()  # refreshes availability when the feeder goes quiet
                if not self._connected:
                    continue
                # If we have no schedule shadow yet (e.g. backend restarted while the
                # feeder was already connected), ask for it periodically until it arrives.
                if not self.state.data.get("shadow") and now - self._last_shadow_req > 30:
                    LOG.info("no schedule shadow yet; requesting it from feeder")
                    self.action_request_shadow()
                last = float(self.state.data.get("last_d2c_ts") or 0)
                reference = last if last > 0 else self._started_at
                if (
                    now - reference > self.cfg.heartbeat_interval
                    and now - self._last_ping > self.cfg.heartbeat_interval
                ):
                    self._last_ping = now
                    LOG.info("feeder quiet for %ds; sending Ping", int(now - reference))
                    self.action_ping()
            except Exception:  # noqa: BLE001
                LOG.debug("heartbeat error", exc_info=True)

    # ---- lifecycle
    def _handle_signal(self, signum, frame) -> None:  # noqa: ANN001, ARG002
        LOG.info("signal %s received; shutting down", signum)
        self.stop_event.set()
        try:
            self._publish(availability_topic(self.cfg.device_mid), "offline", retain=True)
            with self._client_lock:
                client = self.client
            if client is not None:
                client.disconnect()
        except Exception:  # noqa: BLE001
            pass

    def run(self) -> int:
        logging.basicConfig(
            level=getattr(logging, self.cfg.log_level, logging.INFO),
            format="%(asctime)s %(levelname)s %(message)s",
            stream=sys.stdout,
        )
        if not self.cfg.mqtt_password:
            LOG.error("MQTT_PASSWORD is not set (check your .env file)")
            return 2
        if self.cfg.enable_upload_responder and not self.cfg.public_base_url:
            LOG.error("PUBLIC_BASE_URL is empty (needed to answer upload requests)")
            return 2

        self.start_http()
        if self.cfg.auth_enabled and not self.auth.configured():
            LOG.warning(
                "auth: login is REQUIRED but no account is configured yet; run "
                "'docker compose exec petivity-local python petivity_auth.py set-password'"
            )
        elif self.cfg.auth_enabled:
            LOG.info("auth: login required (account %r configured)", self.auth.current_username())
        else:
            LOG.warning("auth: DISABLED (AUTH_ENABLED=false) — the web UI/API is open on the LAN")
        self.live.start()
        self.recorder.start()
        self.notifier.start()
        signal.signal(signal.SIGINT, self._handle_signal)
        signal.signal(signal.SIGTERM, self._handle_signal)

        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=self.cfg.mqtt_client_id,
            protocol=mqtt.MQTTv311,
            clean_session=True,
        )
        if self.cfg.mqtt_username:
            client.username_pw_set(self.cfg.mqtt_username, self.cfg.mqtt_password)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        client.reconnect_delay_set(min_delay=1, max_delay=30)
        try:
            client.will_set(availability_topic(self.cfg.device_mid), "offline", qos=1, retain=True)
        except Exception:  # noqa: BLE001
            pass
        with self._client_lock:
            self.client = client
        self._heartbeat = threading.Thread(target=self._heartbeat_loop, name="heartbeat", daemon=True)
        self._heartbeat.start()

        while not self.stop_event.is_set():
            try:
                client.connect(self.cfg.mqtt_host, self.cfg.mqtt_port, keepalive=60)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("MQTT connect to %s:%d failed: %s; retry in 5s", self.cfg.mqtt_host, self.cfg.mqtt_port, exc)
                self.stop_event.wait(5)
                continue
            try:
                client.loop_forever(retry_first_connection=False)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("MQTT loop ended with error: %s", exc)
            if not self.stop_event.is_set():
                self.stop_event.wait(3)

        try:
            client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        self._connected = False
        self.notifier.close()
        self.recorder.close()
        self.live.close()
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
        self.message_log.close()
        self.upload_log.close()
        LOG.info("petivity-local stopped")
        return 0


def main() -> int:
    settings = Settings.from_env()
    return PetivityBackend(settings).run()


if __name__ == "__main__":
    raise SystemExit(main())
