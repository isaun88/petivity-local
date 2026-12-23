"""Discord webhook notifications + feeder alert rules for petivity-local.

All outbound HTTP happens on a single background worker thread so MQTT/HTTP
handlers never block on Discord.  The webhook URLs are secrets: they are only
read from configuration and are never exposed in status()/public_state().
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LOG = logging.getLogger("petivity-local")

USERNAME = "Petivity Local"

COLOR_RED = 0xE74C3C
COLOR_ORANGE = 0xE67E22
COLOR_GREEN = 0x2ECC71
COLOR_BLUE = 0x3498DB
COLOR_PURPLE = 0x9B59B6


def _iso_utc(ts: float | None) -> str | None:
    if not ts:
        return None
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except Exception:  # noqa: BLE001
        return None


def _make_embed(
    title: str,
    description: str = "",
    color: int = COLOR_BLUE,
    fields: dict[str, Any] | list[Any] | None = None,
    footer: str = "Petivity Smart Feeder",
    timestamp: float | None = None,
) -> dict[str, Any]:
    emb: dict[str, Any] = {"title": str(title)[:256], "color": int(color), "footer": {"text": footer}}
    if description:
        emb["description"] = str(description)[:4000]
    items: list[dict[str, Any]] = []
    if isinstance(fields, dict):
        for k, v in fields.items():
            if v is None or v == "":
                continue
            items.append({"name": str(k)[:256], "value": str(v)[:1024], "inline": True})
    elif isinstance(fields, list):
        for item in fields:
            if isinstance(item, dict) and item.get("name") and item.get("value") is not None:
                items.append(
                    {
                        "name": str(item["name"])[:256],
                        "value": str(item["value"])[:1024],
                        "inline": bool(item.get("inline", True)),
                    }
                )
    if items:
        emb["fields"] = items[:25]
    emb["timestamp"] = _iso_utc(timestamp or time.time())
    return emb


class DiscordNotifier:
    """Queue + Discord webhook delivery (alerts and recording clips)."""

    def __init__(
        self,
        *,
        alert_webhook: str = "",
        recording_webhook: str = "",
        data_dir: Path | str | None = None,
        enabled: bool = True,
        battery_low_pct: int = 20,
        alert_cooldown: float = 300.0,
        max_upload_bytes: int = 9_400_000,
        timeout: float = 20.0,
    ) -> None:
        self.alert_url = (alert_webhook or "").strip()
        self.recording_url = (recording_webhook or "").strip() or self.alert_url
        self.enabled = bool(enabled)
        self.battery_low_pct = int(battery_low_pct)
        self.alert_cooldown = float(alert_cooldown)
        self.max_upload_bytes = max(100_000, int(max_upload_bytes))
        self.timeout = float(timeout)
        self.data_dir = Path(data_dir) if data_dir else None
        self._q: queue.Queue = queue.Queue(maxsize=256)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._stats: dict[str, Any] = {
            "queued": 0,
            "sent": 0,
            "errors": 0,
            "dropped": 0,
            "last_error": "",
            "last_ok_ts": None,
        }
        self._recent: deque[dict[str, Any]] = deque(maxlen=20)

    # ------------------------------------------------------------------ lifecycle
    @property
    def configured(self) -> bool:
        return bool(self.alert_url or self.recording_url)

    @property
    def active(self) -> bool:
        return bool(self.enabled and self.configured)

    def start(self) -> None:
        if not self.active or (self._thread is not None and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="discord", daemon=True)
        self._thread.start()
        LOG.info(
            "notifier: Discord enabled (alerts=%s recordings=%s battery_low=%d%% cooldown=%ss)",
            bool(self.alert_url),
            bool(self.recording_url),
            self.battery_low_pct,
            int(self.alert_cooldown),
        )

    def close(self) -> None:
        self._stop.set()
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            st = dict(self._stats)
            recent = list(self._recent)
        return {
            "enabled": self.active,
            "alerts_enabled": bool(self.enabled and self.alert_url),
            "recordings_enabled": bool(self.enabled and self.recording_url),
            "battery_low_pct": self.battery_low_pct,
            "alert_cooldown": self.alert_cooldown,
            "queued": self._q.qsize(),
            "sent": int(st.get("sent") or 0),
            "errors": int(st.get("errors") or 0),
            "dropped": int(st.get("dropped") or 0),
            "last_error": str(st.get("last_error") or ""),
            "last_ok_ts": st.get("last_ok_ts"),
            "recent": recent,
        }

    # ------------------------------------------------------------------ submit
    def _enqueue(self, job: dict[str, Any]) -> bool:
        if self._stop.is_set():
            return False
        try:
            self._q.put_nowait(job)
        except queue.Full:
            with self._lock:
                self._stats["dropped"] = int(self._stats.get("dropped") or 0) + 1
            LOG.warning("notifier: Discord queue full; dropping %s", job.get("what") or job.get("kind"))
            return False
        with self._lock:
            self._stats["queued"] = int(self._stats.get("queued") or 0) + 1
        return True

    def submit_alert(
        self,
        *,
        key: str,
        title: str,
        description: str = "",
        color: int = COLOR_BLUE,
        fields: dict[str, Any] | None = None,
        timestamp: float | None = None,
    ) -> bool:
        if not (self.enabled and self.alert_url):
            return False
        job = {
            "kind": "alert",
            "what": key or title,
            "webhook": self.alert_url,
            "embed": _make_embed(title, description, color, fields, timestamp=timestamp),
        }
        return self._enqueue(job)

    def submit_test(self) -> bool:
        if not (self.enabled and self.configured):
            return False
        job = {
            "kind": "test",
            "what": "test",
            "webhook": self.alert_url or self.recording_url,
            "embed": _make_embed(
                "Test notification",
                "If you can read this, Petivity Local Discord notifications are working.",
                COLOR_PURPLE,
            ),
        }
        return self._enqueue(job)

    def submit_recording(self, meta: dict[str, Any], recordings_dir: Path | str) -> bool:
        if not (self.enabled and self.recording_url):
            return False
        filename = str(meta.get("filename") or "")
        size = int(meta.get("bytes") or 0)
        duration = float(meta.get("duration") or 0.0)
        triggers = ", ".join(str(x) for x in (meta.get("triggers") or [])) or "unknown"
        embed = _make_embed(
            title="New cat recording",
            description=meta.get("summary")
            or f"A {duration:.1f}s clip was recorded when a cat visited the feeder.",
            color=COLOR_PURPLE,
            fields={
                "Duration": f"{duration:.1f} s",
                "Size": f"{size / 1048576.0:.2f} MB" if size else "unknown",
                "Triggers": triggers,
                "Cat score": f"{float(meta.get('max_cat_score') or 0.0):.2f}",
                "Stopped": str(meta.get("stop_reason") or "?"),
            },
            timestamp=float(meta.get("start_ts") or time.time()),
            footer="Petivity Smart Feeder - recording",
        )
        job = {
            "kind": "recording",
            "what": f"recording {filename}",
            "webhook": self.recording_url,
            "embed": embed,
            "meta": dict(meta),
            "recordings_dir": str(recordings_dir),
        }
        return self._enqueue(job)

    # ------------------------------------------------------------------ worker
    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            if job is None:
                break
            try:
                self._deliver(job)
                outcome = {"ok": True, "error": ""}
            except Exception as exc:  # noqa: BLE001
                outcome = {"ok": False, "error": str(exc)[:300]}
                with self._lock:
                    self._stats["errors"] = int(self._stats.get("errors") or 0) + 1
                    self._stats["last_error"] = outcome["error"]
                LOG.warning("notifier: Discord delivery failed for %s: %s", job.get("what") or job.get("kind"), exc)
            else:
                with self._lock:
                    self._stats["sent"] = int(self._stats.get("sent") or 0) + 1
                    self._stats["last_ok_ts"] = time.time()
            entry = {
                "ts": round(time.time(), 3),
                "kind": job.get("kind"),
                "what": job.get("what") or "",
                "ok": outcome["ok"],
                "error": outcome["error"],
            }
            with self._lock:
                self._recent.append(entry)

    def _deliver(self, job: dict[str, Any]) -> None:
        kind = job.get("kind")
        url = str(job.get("webhook") or "")
        if not url:
            raise RuntimeError("no Discord webhook URL configured")
        embed = dict(job.get("embed") or {})
        payload: dict[str, Any] = {"username": USERNAME, "allowed_mentions": {"parse": []}, "embeds": [embed]}
        if kind != "recording":
            self._post_json(url, payload)
            return

        meta = job.get("meta") or {}
        src = Path(str(job.get("recordings_dir") or "")) / str(meta.get("filename") or "")
        preview: Path | None = None
        try:
            attach: Path | None = None
            if src.is_file():
                size = src.stat().st_size
                if size <= self.max_upload_bytes:
                    attach = src
                else:
                    preview = self._make_preview(src, meta)
                    if preview is not None and preview.is_file() and preview.stat().st_size <= self.max_upload_bytes:
                        attach = preview
                        embed.setdefault("fields", []).append(
                            {
                                "name": "Attachment",
                                "value": (
                                    f"compressed preview ({preview.stat().st_size / 1048576.0:.1f} MB; "
                                    f"original clip {size / 1048576.0:.1f} MB)"
                                ),
                                "inline": False,
                            }
                        )
                    else:
                        embed.setdefault("fields", []).append(
                            {
                                "name": "Attachment",
                                "value": (
                                    f"clip is {size / 1048576.0:.1f} MB (over Discord's upload limit) "
                                    "and no preview could be encoded"
                                ),
                                "inline": False,
                            }
                        )
            else:
                embed.setdefault("fields", []).append(
                    {"name": "Attachment", "value": "clip file is no longer available", "inline": False}
                )
            payload["embeds"] = [embed]
            if attach is not None:
                attach_name = src.name if attach == src else f"preview-{src.stem}.mp4"
                payload["attachments"] = [{"id": 0, "filename": attach_name}]
                self._post_multipart(url, payload, attach, attach_name)
            else:
                self._post_json(url, payload)
        finally:
            if preview is not None:
                try:
                    preview.unlink(missing_ok=True)
                except OSError:
                    pass

    # ------------------------------------------------------------------ http
    def _post_json(self, url: str, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "User-Agent": "petivity-local/1.0 (+https://github.com/isaun88/petivity-local)",
            },
        )
        self._send(req)

    def _post_multipart(self, url: str, payload: dict[str, Any], file_path: Path, filename: str) -> None:
        boundary = "----petivity" + uuid.uuid4().hex
        parts: list[bytes] = []
        parts.append(
            (
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="payload_json"\r\n'
                "Content-Type: application/json; charset=utf-8\r\n\r\n"
            ).encode("utf-8")
            + json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            + b"\r\n"
        )
        safe_name = filename.replace('"', "_")
        file_bytes = file_path.read_bytes()
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="files[0]"; filename="{safe_name}"\r\n'
                "Content-Type: video/mp4\r\n\r\n"
            ).encode("utf-8")
            + file_bytes
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "User-Agent": "petivity-local/1.0 (+https://github.com/isaun88/petivity-local)",
            },
        )
        self._send(req)

    def _send(self, req: urllib.request.Request) -> None:
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
                code = resp.status
                resp.read(2048)
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read(300).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                detail = ""
            raise RuntimeError(f"Discord HTTP {exc.code}: {detail}".strip()) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Discord connection failed: {exc.reason}") from exc
        if not (200 <= int(code) < 300):
            raise RuntimeError(f"Discord HTTP {code}")

    # ------------------------------------------------------------------ preview
    def _make_preview(self, src: Path, meta: dict[str, Any]) -> Path | None:
        """Re-encode an oversized clip to a small 480p preview that fits Discord."""
        if self.data_dir is None:
            return None
        try:
            import av  # type: ignore  # noqa: F401
        except Exception:  # noqa: BLE001
            LOG.warning("notifier: PyAV unavailable; cannot make Discord preview")
            return None
        try:
            tmp_dir = self.data_dir / "discord_tmp"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            dst = tmp_dir / f"{uuid.uuid4().hex}.mp4"
        except OSError:
            return None
        duration = max(1.0, float(meta.get("duration") or 1.0))
        kbps = int((self.max_upload_bytes * 8 * 0.78) / duration / 1000.0)
        kbps = max(120, min(kbps, 1200))
        for attempt in range(2):
            try:
                self._encode_preview(src, dst, kbps)
            except Exception:  # noqa: BLE001
                LOG.warning("notifier: preview transcode failed (attempt %d)", attempt + 1, exc_info=True)
                try:
                    dst.unlink(missing_ok=True)
                except OSError:
                    pass
                return None
            if dst.is_file() and dst.stat().st_size <= self.max_upload_bytes:
                return dst
            kbps = max(80, int(kbps * 0.65))
        try:
            dst.unlink(missing_ok=True)
        except OSError:
            pass
        return None

    def _encode_preview(self, src: Path, dst: Path, kbps: int) -> None:
        import av  # type: ignore
        from fractions import Fraction

        fps = 15
        max_w, max_h = 854, 480
        inp = av.open(str(src))
        try:
            ist = inp.streams.video[0]
            cctx = ist.codec_context
            src_w = int(cctx.width or 1280)
            src_h = int(cctx.height or 720)
            scale = min(1.0, max_w / float(src_w), max_h / float(src_h))
            w = max(2, int(src_w * scale) // 2 * 2)
            h = max(2, int(src_h * scale) // 2 * 2)

            out = av.open(str(dst), mode="w", format="mp4")
            try:
                ost = out.add_stream("libx264", rate=fps)
                oc = ost.codec_context
                oc.width = w
                oc.height = h
                oc.pix_fmt = "yuv420p"
                oc.bit_rate = kbps * 1000
                oc.options = {
                    "preset": "veryfast",
                    "maxrate": f"{max(90, int(kbps * 1.25))}k",
                    "bufsize": f"{max(180, int(kbps * 2))}k",
                    "g": str(fps * 2),
                }
                next_t = 0.0
                n = 0
                for frame in inp.decode(video=0):
                    if frame.pts is None or frame.time_base is None:
                        continue
                    t = float(frame.pts * frame.time_base)
                    if t < next_t - 0.02:
                        continue
                    fr = frame.reformat(width=w, height=h, format="yuv420p")
                    fr.pts = n
                    fr.time_base = Fraction(1, fps)
                    for pkt in ost.encode(fr):
                        out.mux(pkt)
                    n += 1
                    next_t = n / float(fps)
                for pkt in ost.encode():
                    out.mux(pkt)
            finally:
                out.close()
        finally:
            inp.close()


class AlertEngine:
    """Translate feeder status/dispense changes into deduplicated Discord alerts."""

    def __init__(self, battery_low_pct: int = 20, cooldown: float = 300.0) -> None:
        self.battery_low_pct = int(battery_low_pct)
        self.cooldown = max(0.0, float(cooldown))
        self._last: dict[str, float] = {}
        self._battery_alerted = False
        self._lock = threading.Lock()

    # -- helpers
    def _emit(
        self,
        notifier: DiscordNotifier,
        key: str,
        title: str,
        description: str,
        color: int,
        fields: dict[str, Any] | None,
        now: float,
        emitted: list[str],
    ) -> bool:
        with self._lock:
            last = float(self._last.get(key) or 0.0)
            if self.cooldown > 0 and now - last < self.cooldown:
                return False
            self._last[key] = now
        if notifier.submit_alert(key=key, title=title, description=description, color=color, fields=fields, timestamp=now):
            emitted.append(key)
            return True
        return False

    def _reset_battery(self) -> None:
        with self._lock:
            self._battery_alerted = False

    def _battery_ack(self, cur: dict[str, Any]) -> None:
        power = str(cur.get("Power") or "").upper()
        try:
            bat = int(cur.get("Battery"))
        except (TypeError, ValueError):
            bat = None
        with self._lock:
            if power == "AC":
                self._battery_alerted = False
            elif bat is not None and bat > self.battery_low_pct + 5:
                self._battery_alerted = False

    @staticmethod
    def _status_fields(cur: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if "Kibble" in cur:
            out["Food"] = cur.get("Kibble")
        if "Power" in cur:
            out["Power"] = cur.get("Power")
        if "Battery" in cur:
            out["Battery"] = f"{cur.get('Battery')}%"
        if cur.get("Jam"):
            out["Jam"] = "yes"
        if cur.get("Tip"):
            out["Tip"] = "yes"
        if "Bowl" in cur:
            out["Bowl present"] = "yes" if cur.get("Bowl") else "no"
        return out

    # -- periodic status (T=29 SUB=3 and equivalents)
    def on_status(
        self, prev: dict[str, Any], cur: dict[str, Any], notifier: DiscordNotifier, now: float | None = None
    ) -> list[str]:
        if not isinstance(cur, dict) or not cur:
            return []
        now_f = time.time() if now is None else float(now)
        prev_d = prev if isinstance(prev, dict) else {}
        emitted: list[str] = []
        fields = self._status_fields(cur)
        if not prev_d:
            # first status after startup: baseline only, never alert on existing state
            bat = None
            try:
                bat = int(cur.get("Battery"))
            except (TypeError, ValueError):
                pass
            with self._lock:
                self._battery_alerted = bool(
                    str(cur.get("Power") or "").upper() == "BATTERY" and bat is not None and bat <= self.battery_low_pct
                )
            return emitted

        # Jam
        if cur.get("Jam") is True and not bool(prev_d.get("Jam")):
            self._emit(
                notifier,
                "jam",
                "Feeder jammed",
                "The feeder reports a jam. Check the auger and food bowl for blockages.",
                COLOR_RED,
                fields,
                now_f,
                emitted,
            )

        # Tipped over
        if cur.get("Tip") is True and not bool(prev_d.get("Tip")):
            self._emit(
                notifier,
                "tip",
                "Feeder tipped over",
                "The feeder reports it is tipped over. Stand it upright and check the bowl.",
                COLOR_RED,
                fields,
                now_f,
                emitted,
            )

        # Food level (Kibble: Normal / Low / Empty)
        prev_k = str(prev_d.get("Kibble") or "")
        cur_k = str(cur.get("Kibble") or "")
        if cur_k and cur_k != prev_k:
            kl = cur_k.lower()
            if kl == "low":
                self._emit(
                    notifier,
                    "kibble_low",
                    "Food level low",
                    "Kibble is running low; refill soon.",
                    COLOR_ORANGE,
                    {"Food": cur_k},
                    now_f,
                    emitted,
                )
            elif kl == "empty":
                self._emit(
                    notifier,
                    "kibble_empty",
                    "Food hopper empty",
                    "Kibble is empty; refill the hopper.",
                    COLOR_RED,
                    {"Food": cur_k},
                    now_f,
                    emitted,
                )

        # AC power / battery
        prev_p = str(prev_d.get("Power") or "").upper()
        cur_p = str(cur.get("Power") or "").upper()
        if prev_p == "AC" and cur_p == "BATTERY":
            self._emit(
                notifier,
                "power_lost",
                "AC power lost",
                "The feeder lost AC power and is running on its backup battery.",
                COLOR_ORANGE,
                fields,
                now_f,
                emitted,
            )
        elif prev_p == "BATTERY" and cur_p == "AC":
            self._reset_battery()
            self._emit(
                notifier,
                "power_restored",
                "AC power restored",
                "The feeder is back on AC power.",
                COLOR_GREEN,
                fields,
                now_f,
                emitted,
            )

        # Low battery while on battery power (latched until AC returns / recovers)
        if cur_p == "BATTERY":
            try:
                bat = int(cur.get("Battery"))
            except (TypeError, ValueError):
                bat = None
            if bat is not None and bat <= self.battery_low_pct:
                with self._lock:
                    already = self._battery_alerted
                    if not already:
                        self._battery_alerted = True
                if not already:
                    self._emit(
                        notifier,
                        "battery_low",
                        f"Battery low ({bat}%)",
                        f"The feeder battery is at {bat}%. Plug in AC power to recharge.",
                        COLOR_ORANGE,
                        fields,
                        now_f,
                        emitted,
                    )
        self._battery_ack(cur)
        return emitted

    # -- dispense event (T=29 SUB=4)
    def on_dispense(self, pl: dict[str, Any], notifier: DiscordNotifier, now: float | None = None) -> list[str]:
        if not isinstance(pl, dict):
            return []
        now_f = time.time() if now is None else float(now)
        emitted: list[str] = []
        status = str(pl.get("Status") or "")
        sl = status.lower()
        fields: dict[str, Any] = {}
        if status:
            fields["Status"] = status
        if pl.get("Portion") is not None:
            fields["Portion"] = pl.get("Portion")
        if pl.get("Weight") is not None:
            fields["Weight"] = pl.get("Weight")
        if "jam" in sl:
            self._emit(
                notifier,
                "jam",
                "Feeder jammed",
                f"A dispense event reported: {status}",
                COLOR_RED,
                fields,
                now_f,
                emitted,
            )
        elif "fault" in sl:
            self._emit(
                notifier,
                "dispense_fault",
                "Feeder dispense fault",
                f"A dispense event reported: {status}",
                COLOR_RED,
                fields,
                now_f,
                emitted,
            )
        elif "fail" in sl or "error" in sl:
            self._emit(
                notifier,
                "dispense_failed",
                "Dispense failed",
                f"A dispense event reported: {status}",
                COLOR_RED,
                fields,
                now_f,
                emitted,
            )
        if "tip" in sl:
            self._emit(
                notifier,
                "tip",
                "Feeder tipped over",
                f"A dispense event reported: {status}",
                COLOR_RED,
                fields,
                now_f,
                emitted,
            )
        return emitted
