"""Persistent local state for the Petivity Smart Feeder.

Collects what the feeder publishes on d2c topics into a small JSON state file
(/data/state.json) that the HA discovery bridge and the local web UI read from.
"""
from __future__ import annotations

import copy
import json
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from petivity_proto import PORTION_UNITS_MAX, PORTION_UNITS_MIN

WEEKDAYS = (
    "Sunday",
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
)


def compute_next_feed(
    shadow: dict[str, Any] | None, now: float | None = None
) -> tuple[float | None, str | None]:
    """Return (epoch, UTC ISO8601) for the next scheduled dispense, or (None, None)."""
    if not isinstance(shadow, dict):
        return None, None
    sch = shadow.get("SCH")
    tzname = shadow.get("TZN")
    if not isinstance(sch, dict) or not isinstance(tzname, str) or not tzname:
        return None, None
    try:
        tz = ZoneInfo(tzname)
    except Exception:  # invalid/unknown zone -> cannot compute
        return None, None
    now_dt = datetime.now(tz) if now is None else datetime.fromtimestamp(float(now), tz)
    best = None
    for offset in range(0, 9):
        day = now_dt.date() + timedelta(days=offset)
        entries = sch.get(day.strftime("%A"))
        if not isinstance(entries, list):
            continue
        for e in entries:
            if not isinstance(e, dict):
                continue
            t = str(e.get("time", ""))
            if len(t) != 4 or not t.isdigit():
                continue
            hh, mm = int(t[:2]), int(t[2:])
            if hh > 23 or mm > 59:
                continue
            cand = datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
            if cand > now_dt and (best is None or cand < best):
                best = cand
        if best is not None:
            break
    if best is None:
        return None, None
    return best.timestamp(), best.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def decode_jwt_payload(token: str) -> dict[str, Any] | None:
    """Best-effort decode of a JWT payload (device responses are SS256-signed)."""
    import base64

    try:
        parts = token.split(".")
        if len(parts) < 2:
            return None
        payload = parts[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
    except Exception:  # noqa: BLE001
        return None


class StateStore:
    def __init__(self, data_dir: Path, device_mid: str):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / "state.json"
        self.device_mid = device_mid
        self._lock = threading.RLock()
        self.data: dict[str, Any] = self._defaults()
        self._load()

    @staticmethod
    def _defaults() -> dict[str, Any]:
        return {
            "feed_portion": 1,
            "quiet_ir": True,
            "night_vision": "auto",
            "bowl_roi": True,
            "record_roi": None,
            "schedule_skips": [],
            "schedule_pending_restore": [],
            "last_d2c_ts": 0.0,
            "status": {},
            "status_ts": 0.0,
            "shadow": {},
            "shadow_ts": 0.0,
            "shadow_received_ts": 0.0,
            "next_feed_ts": None,
            "next_feed_iso": None,
            "device_info": {},
            "last_dispense": {},
            "last_dispense_ts": 0.0,
            "last_activity": {},
            "last_activity_ts": 0.0,
            "last_command_response": {},
            "last_ota_request": {},
            "last_network_error": {},
            "last_nonce": None,
            "events": [],
            "uploads": [],
        }

    def _load(self) -> None:
        try:
            if self.path.exists():
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    d = self._defaults()
                    d.update(loaded)
                    fp = d.get("feed_portion")
                    if isinstance(fp, bool) or not isinstance(fp, int) or not (PORTION_UNITS_MIN <= fp <= PORTION_UNITS_MAX):
                        d["feed_portion"] = 1
                    nv = str(d.get("night_vision") or "auto").strip().lower()
                    if nv not in ("auto", "on", "off"):
                        nv = "auto"
                    d["night_vision"] = nv
                    d["bowl_roi"] = bool(d.get("bowl_roi", True))
                    d["quiet_ir"] = bool(d.get("quiet_ir", True))
                    d["record_roi"] = self._clean_roi(d.get("record_roi"))
                    d["schedule_skips"] = self._clean_schedule_entries(d.get("schedule_skips"), with_expiry=True)
                    d["schedule_pending_restore"] = self._clean_schedule_entries(
                        d.get("schedule_pending_restore"), with_expiry=False
                    )
                    self.data = d
        except Exception:  # noqa: BLE001
            self.data = self._defaults()

    def _save_locked(self) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception:  # noqa: BLE001
            pass

    def save(self) -> None:
        with self._lock:
            self._save_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self.data)

    def status_copy(self) -> dict[str, Any]:
        with self._lock:
            st = self.data.get("status")
            return dict(st) if isinstance(st, dict) else {}

    # ---- mutations -------------------------------------------------------
    def touch(self, ts: float) -> None:
        with self._lock:
            if ts > float(self.data.get("last_d2c_ts") or 0):
                self.data["last_d2c_ts"] = float(ts)

    def set_feed_portion(self, portion: int) -> bool:
        if isinstance(portion, bool) or not isinstance(portion, int):
            return False
        if portion < PORTION_UNITS_MIN or portion > PORTION_UNITS_MAX:
            return False
        with self._lock:
            self.data["feed_portion"] = portion
            self._save_locked()
        return True

    def set_quiet_ir(self, enabled: bool) -> None:
        with self._lock:
            self.data["quiet_ir"] = bool(enabled)
            self._save_locked()

    def set_night_vision(self, mode: str) -> str:
        value = str(mode or "").strip().lower()
        if value not in ("auto", "on", "off"):
            raise ValueError("night_vision must be auto, on or off")
        with self._lock:
            self.data["night_vision"] = value
            self._save_locked()
        return value

    def set_bowl_roi(self, enabled: bool) -> bool:
        with self._lock:
            self.data["bowl_roi"] = bool(enabled)
            self._save_locked()
        return bool(enabled)

    @staticmethod
    def _clean_roi(roi: Any) -> list[float] | None:
        """Validate a normalized ROI box; invalid/empty -> None."""
        if not isinstance(roi, (list, tuple)) or len(roi) != 4:
            return None
        try:
            vals = [float(v) for v in roi]
        except (TypeError, ValueError):
            return None
        if not all(math.isfinite(v) for v in vals):
            return None
        if not (0.0 <= vals[0] < vals[2] <= 1.0 and 0.0 <= vals[1] < vals[3] <= 1.0):
            return None
        return vals

    def set_record_roi(self, roi: Any) -> list[float]:
        """Persist a manual bowl ROI box (normalized x0,y0,x1,y1)."""
        clean = self._clean_roi(roi)
        if clean is None:
            raise ValueError("record_roi must be x0,y0,x1,y1 within 0..1")
        with self._lock:
            self.data["record_roi"] = clean
            self._save_locked()
        return list(clean)

    def clear_record_roi(self) -> None:
        """Remove the manual ROI override (falls back to RECORD_ROI/default)."""
        with self._lock:
            self.data["record_roi"] = None
            self._save_locked()

    @staticmethod
    def _clean_schedule_entries(items: Any, *, with_expiry: bool) -> list[dict[str, Any]]:
        """Validate one-shot skipped-meal entries (day, HHMM time, num 1..6)."""
        out: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        if not isinstance(items, list):
            return out
        for it in items:
            if not isinstance(it, dict):
                continue
            day = it.get("day")
            t = it.get("time")
            num = it.get("num")
            if day not in WEEKDAYS or not isinstance(t, str) or len(t) != 4 or not t.isdigit():
                continue
            if t[:2] > "23" or t[2:] > "59":
                continue
            if isinstance(num, bool) or not isinstance(num, (int, float)):
                continue
            if isinstance(num, float) and (not math.isfinite(num) or int(num) != num):
                continue
            num_i = int(num)
            if not (PORTION_UNITS_MIN <= num_i <= PORTION_UNITS_MAX):
                continue
            key = (day, t)
            if key in seen:
                continue
            seen.add(key)
            entry: dict[str, Any] = {"day": day, "time": t, "num": num_i}
            if with_expiry:
                try:
                    expires = float(it.get("expires_ts"))
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(expires) or expires <= 0:
                    continue
                entry["expires_ts"] = expires
            out.append(entry)
        return out

    def set_schedule_tracking(self, skips: Any, pending: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Persist active one-shot meal skips and restores awaiting feeder confirmation."""
        clean_skips = self._clean_schedule_entries(skips, with_expiry=True)
        clean_pending = self._clean_schedule_entries(pending, with_expiry=False)
        with self._lock:
            self.data["schedule_skips"] = clean_skips
            self.data["schedule_pending_restore"] = clean_pending
            self._save_locked()
        return copy.deepcopy(clean_skips), copy.deepcopy(clean_pending)

    def _add_event_locked(self, ts: float, kind: str, title: str, data: dict[str, Any]) -> None:
        ev = {"ts": float(ts), "kind": kind, "title": title, "data": data}
        events = self.data.setdefault("events", [])
        events.append(ev)
        if len(events) > 200:
            del events[:-200]

    def add_event(self, kind: str, title: str, data: dict[str, Any] | None = None, ts: float | None = None) -> None:
        with self._lock:
            self._add_event_locked(time.time() if ts is None else float(ts), kind, title, data or {})
            self._save_locked()

    def add_upload(self, ot: str, filename: str, size: int, url: str) -> None:
        with self._lock:
            ups = self.data.setdefault("uploads", [])
            ups.append(
                {
                    "ts": time.time(),
                    "ot": ot,
                    "filename": filename,
                    "bytes": int(size),
                    "url": url,
                }
            )
            if len(ups) > 200:
                del ups[:-200]
            self._save_locked()

    def apply_d2c(self, t: int | None, payload: Any, ts: float) -> str | None:
        """Update state from a decoded d2c payload.

        Returns a short event/change tag when something interesting changed
        (used only for logging), or None.
        """
        if not isinstance(payload, dict):
            with self._lock:
                self.data["last_d2c_ts"] = max(float(self.data.get("last_d2c_ts") or 0), float(ts))
                self._save_locked()
            return None

        m = payload.get("M")
        if not isinstance(m, dict):
            m = {}
        changed: str | None = None

        with self._lock:
            self.data["last_d2c_ts"] = max(float(self.data.get("last_d2c_ts") or 0), float(ts))

            if t == 29:
                pl = m.get("PL")
                sub = m.get("SUB")
                if isinstance(pl, dict):
                    is_status = sub == 3 or ("Battery" in pl and "Bowl" in pl and "Portion" not in pl)
                    if is_status:
                        self.data["status"].update(pl)
                        self.data["status_ts"] = float(ts)
                        changed = "status"
                    elif sub == 4:
                        self.data["last_dispense"] = copy.deepcopy(pl)
                        self.data["last_dispense_ts"] = float(ts)
                        self._add_event_locked(
                            ts,
                            "dispense",
                            f"Dispense: {pl.get('Status', '?')} ({pl.get('Portion', '?')} portion(s), {pl.get('Weight', '?')} g)",
                            copy.deepcopy(pl),
                        )
                        changed = "dispense"
                    else:
                        self.data["last_activity"] = {"SUB": sub, **copy.deepcopy(pl)}
                        self.data["last_activity_ts"] = float(ts)
                        self._add_event_locked(
                            ts,
                            "activity",
                            f"Feeding activity (SUB={sub})",
                            {"SUB": sub, **copy.deepcopy(pl)},
                        )
                        changed = "activity"
            elif t == 15:
                shadow = self.data.setdefault("shadow", {})
                if isinstance(m.get("SCH"), dict):
                    shadow["SCH"] = copy.deepcopy(m["SCH"])
                if isinstance(m.get("TZN"), str) and m.get("TZN"):
                    shadow["TZN"] = m["TZN"]
                if isinstance(m.get("V"), str) and m.get("V"):
                    shadow["V"] = m["V"]
                self.data["shadow_ts"] = float(ts)
                self.data["shadow_received_ts"] = time.time()
                nxt_ts, nxt_iso = compute_next_feed(shadow)
                self.data["next_feed_ts"] = nxt_ts
                self.data["next_feed_iso"] = nxt_iso
                changed = "shadow"
            elif t == 1:
                dvi = m.get("DVI")
                if isinstance(dvi, dict):
                    self.data["device_info"].update(dvi)
                    changed = "device_info"
            elif t == 23:
                sm = m.get("SM")
                if isinstance(sm, str):
                    claims = decode_jwt_payload(sm)
                    if isinstance(claims, dict):
                        self.data["last_command_response"] = {"ts": float(ts), "claims": claims}
                        changed = "command_response"
            elif t == 4:
                self.data["last_ota_request"] = {"ts": float(ts), **m}
                changed = "ota_request"
            elif t == 16:
                self.data["last_network_error"] = {"ts": float(ts), **m}
                changed = "network_error"
            elif t == 22:
                self.data["last_nonce"] = m.get("N")
                changed = "nonce"
            elif t == 24:
                # object ingestion request; handled by the backend upload responder
                changed = "upload_request"
            else:
                changed = "other"

            self._save_locked()
        return changed
