"""Protocol helpers for the local Petivity Smart Feeder backend.

Shapes and constants come from static reverse engineering of
/oem/usr/bin/feeder (firmware 3.2.3, MCU 3.1.6) — see notes/phase1/.

Kinds of MQTT messages used here
-------------------------------
* Schedule/timezone shadow update (no JWT):     T=15  -> c2d
* Secure remote function (unsigned JWT in SM):  T=23  -> c2d
* Object ingestion response (ST + LNK):         T=24  -> c2d

The feeder accepts a JWT whose signature segment is empty ("alg":"none").
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import re
import time
import uuid
from typing import Any

WEEKDAYS = (
    "Sunday",
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
)

T_SCHEDULE_SHADOW = 15
T_SECURE_REMOTE_FUNC = 23
T_OBJECT_INGESTION = 24

SHADOW_VERSION = "1.1.0"
SRF_VERSION = "1.0.0"
OBJECT_TYPES = ("Image", "LoadCell")

# Portion sizes: the feeder's schedule `num` and DispenseNow `portion` are
# integer counts of 1/8-cup units (official range 1/8 to 3/4 cup per meal,
# i.e. 1..6 units; 1/8 cup ≈ 12 g). See Petivity FAQ / notes/phase4.
PORTION_UNITS_MIN = 1
PORTION_UNITS_MAX = 6
PORTION_GRAMS_PER_UNIT = 12
PORTION_CUPS_LABELS = {1: "1/8", 2: "1/4", 3: "3/8", 4: "1/2", 5: "5/8", 6: "3/4"}


def validate_portion_units(value: Any) -> int:
    """Validate a portion count in 1/8-cup units (integer 1..6)."""
    units: int | None = None
    if isinstance(value, bool):
        units = None
    elif isinstance(value, int):
        units = value
    elif isinstance(value, float) and value.is_integer():
        units = int(value)
    elif isinstance(value, str) and value.strip().isdigit():
        units = int(value.strip())
    if units is None:
        raise ValueError("portion must be a whole number of 1/8-cup units (1..6)")
    if units < PORTION_UNITS_MIN or units > PORTION_UNITS_MAX:
        raise ValueError("portion must be between 1 and 6 units (1/8 to 3/4 cup)")
    return units


def cups_to_portion_units(value: Any) -> int:
    """Convert cups (0.125..0.75 in 1/8-cup steps) to portion units (1..6)."""
    if isinstance(value, bool):
        raise ValueError("cups must be a number")
    try:
        cups = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("cups must be a number") from exc
    if not math.isfinite(cups):
        raise ValueError("cups must be a finite number")
    eighths = cups * 8.0
    rounded = round(eighths)
    if abs(eighths - rounded) > 1e-6:
        raise ValueError("cups must be in 1/8-cup increments (0.125, 0.25, ... 0.75)")
    return validate_portion_units(int(rounded))


def portion_units_to_cups(units: Any) -> float:
    return round(validate_portion_units(units) / 8.0, 3)


def portion_cups_text(units: Any) -> str:
    """Compact decimal cup string for MQTT/HA: 0.125, 0.25, 0.375, 0.5, 0.625, 0.75."""
    return ("%.3f" % portion_units_to_cups(units)).rstrip("0").rstrip(".")


def portion_label(units: Any) -> str:
    u = validate_portion_units(units)
    return f"{PORTION_CUPS_LABELS[u]} cup (≈{u * PORTION_GRAMS_PER_UNIT} g)"


def portion_options() -> list[dict[str, Any]]:
    return [
        {
            "units": u,
            "cups": round(u / 8.0, 3),
            "grams": u * PORTION_GRAMS_PER_UNIT,
            "label": portion_label(u),
        }
        for u in range(PORTION_UNITS_MIN, PORTION_UNITS_MAX + 1)
    ]

_HHMM_RE = re.compile(r"^([01]\d|2[0-3])([0-5]\d)$")
_OT_RE = re.compile(r"^[A-Za-z0-9_]+$")
_TZ_RE = re.compile(r"^[A-Za-z0-9_+\-/]+$")


def b64url_nopad(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def make_unsigned_jwt(claims: dict[str, Any]) -> str:
    """Return header.payload. (trailing dot = empty signature)."""
    header = {"alg": "none", "typ": "JWT"}
    h = b64url_nopad(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p = b64url_nopad(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    return f"{h}.{p}."


def make_srf_claims(
    account_id: str,
    device_mid: str,
    sub: str,
    fpar: dict[str, Any] | None = None,
    *,
    ttl: int = 300,
    now: float | None = None,
    nonce: int = 0,
) -> dict[str, Any]:
    now_i = int(time.time() if now is None else now)
    fp: dict[str, Any] = {"v": SRF_VERSION}
    if fpar:
        fp.update(fpar)
    return {
        "rid": str(uuid.uuid4()),
        "sub": sub,
        "exp": now_i + int(ttl),
        "iss": "CatFeederBackend",
        "n": int(nonce),
        "aud": f"{account_id}_{device_mid}",
        "iat": now_i,
        "fpar": fp,
    }


def wrap_srf(
    account_id: str,
    device_mid: str,
    sub: str,
    fpar: dict[str, Any] | None = None,
    *,
    ttl: int = 300,
    now: float | None = None,
    nonce: int = 0,
) -> dict[str, Any]:
    """Build a T=23 secure-remote-function wrapper (unsigned JWT)."""
    claims = make_srf_claims(
        account_id, device_mid, sub, fpar, ttl=ttl, now=now, nonce=nonce
    )
    return {
        "P": 1,
        "B": int(account_id) if str(account_id).isdigit() else account_id,
        "MID": device_mid,
        "T": T_SECURE_REMOTE_FUNC,
        "M": {"SM": make_unsigned_jwt(claims)},
    }


def wrap_dispense_now(
    account_id: str, device_mid: str, portion: int, **kw: Any
) -> dict[str, Any]:
    """portion = number of 1/8-cup units (1..6; 1=1/8 cup, 6=3/4 cup)."""
    portion = validate_portion_units(portion)
    return wrap_srf(account_id, device_mid, "DispenseNow", {"portion": portion}, **kw)


def wrap_priming(account_id: str, device_mid: str, **kw: Any) -> dict[str, Any]:
    return wrap_srf(account_id, device_mid, "Priming", None, **kw)


def wrap_ping(account_id: str, device_mid: str, **kw: Any) -> dict[str, Any]:
    return wrap_srf(account_id, device_mid, "Ping", None, **kw)


def validate_schedule(sch: Any) -> dict[str, list[dict[str, Any]]]:
    """Validate/normalise a SCH object: weekday -> [{time:"HHMM", num:int}]."""
    if not isinstance(sch, dict):
        raise ValueError("SCH must be an object mapping weekday names to lists")
    out: dict[str, list[dict[str, Any]]] = {}
    for day, entries in sch.items():
        if day not in WEEKDAYS:
            raise ValueError(f"unknown weekday {day!r}; expected one of {WEEKDAYS}")
        if entries is None:
            entries = []
        if not isinstance(entries, list):
            raise ValueError(f"{day}: expected a list of schedule entries")
        norm: list[dict[str, Any]] = []
        seen: set[str] = set()
        for idx, e in enumerate(entries):
            if not isinstance(e, dict):
                raise ValueError(f"{day}[{idx}]: expected an object with time/num")
            raw_time = e.get("time")
            if isinstance(raw_time, int):
                raw_time = f"{raw_time:04d}"
            if not isinstance(raw_time, str):
                raise ValueError(f"{day}[{idx}]: time must be a 4-digit HHMM string")
            t = raw_time.strip()
            if len(t) == 3 and t.isdigit():
                t = "0" + t
            if not _HHMM_RE.match(t):
                raise ValueError(f"{day}[{idx}]: invalid time {raw_time!r} (expected HHMM)")
            num = e.get("num")
            try:
                num_i = validate_portion_units(num)
            except ValueError as exc:
                raise ValueError(f"{day}[{idx}]: num (1/8-cup units 1..6): {exc}") from exc
            if t in seen:
                raise ValueError(f"{day}: duplicate time {t}")
            seen.add(t)
            norm.append({"time": t, "num": num_i})
        norm.sort(key=lambda x: x["time"])
        out[day] = norm
    return out


def build_schedule_wrapper(
    account_id: str,
    device_mid: str,
    device_mk: str,
    schedule_obj: Any,
    *,
    tz: str | None = None,
    version: str | None = None,
) -> dict[str, Any]:
    """Build a T=15 c2d message.

    schedule_obj may be either a full shadow body
    {"V": "...", "TZN": "...", "SCH": {...}} or the SCH mapping directly.
    If it is None/{} the message asks the device to report its current shadow
    (M={} applies no changes; the handler still re-publishes its shadow).
    """
    body: dict[str, Any] = {}
    if schedule_obj is None or schedule_obj == {}:
        body = {}
    else:
        if not isinstance(schedule_obj, dict):
            raise ValueError("schedule object must be a JSON object")
        if "SCH" in schedule_obj:
            sch = schedule_obj.get("SCH")
            tz = tz if tz is not None else schedule_obj.get("TZN")
            version = version if version is not None else schedule_obj.get("V")
        else:
            sch = schedule_obj
        body["SCH"] = validate_schedule(sch)
        body["V"] = version or SHADOW_VERSION
    if tz is not None:
        if not isinstance(tz, str) or not _TZ_RE.match(tz):
            raise ValueError(f"invalid timezone name {tz!r}")
        body["TZN"] = tz
    return {
        "P": 1,
        "MID": device_mid,
        "MK": device_mk,
        "B": str(account_id),
        "T": T_SCHEDULE_SHADOW,
        "M": body,
    }


def wrap_shadow_request(
    account_id: str, device_mid: str, device_mk: str
) -> dict[str, Any]:
    return {
        "P": 1,
        "MID": device_mid,
        "MK": device_mk,
        "B": str(account_id),
        "T": T_SCHEDULE_SHADOW,
        "M": {},
    }


def topic_c2d(account_id: str, msg_type: int, device_topic_id: str) -> str:
    return f"messages/{account_id}/{msg_type}/{device_topic_id}/c2d"


def topic_d2c(account_id: str, msg_type: int, device_topic_id: str) -> str:
    return f"messages/{account_id}/{msg_type}/{device_topic_id}/d2c"


def upload_link_token(secret: bytes | str, rel: str) -> str:
    """Short HMAC token binding an upload link to its relative path."""
    key = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
    return hmac.new(key, rel.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def make_upload_link(
    public_base_url: str,
    account_id: str,
    device_mid: str,
    ot: str,
    cron: int | float | None = None,
    token_secret: bytes | str | None = None,
) -> str:
    """Build a local upload URL.

    The feeder extracts the object type from the *second-to-last* path segment
    (parent directory of the filename), exactly like the S3 link shape
    /<account_id>/d2c/<MID>/<Image|LoadCell>/<filename>. Keep that shape.

    With ``token_secret`` the link gets an unguessable HMAC path prefix
    (/u/<token>/...) so the upload endpoint can stay protected while the feeder
    still uploads without a browser login.
    """
    if not _OT_RE.match(ot or ""):
        raise ValueError(f"invalid object type {ot!r}")
    base = public_base_url.rstrip("/")
    ts = int(time.time() if cron is None else cron)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(ts))
    filename = f"{stamp}_{ot}"
    rel = f"{account_id}/d2c/{device_mid}/{ot}/{filename}"
    if token_secret:
        return f"{base}/u/{upload_link_token(token_secret, rel)}/{rel}"
    return f"{base}/{rel}"


def wrap_upload_response(
    account_id: str, device_mid: str, device_mk: str, link: str
) -> dict[str, Any]:
    return {
        "P": 2,
        "T": T_OBJECT_INGESTION,
        "MID": device_mid,
        "MK": device_mk,
        "B": int(account_id) if str(account_id).isdigit() else account_id,
        "M": {"ST": "OK", "LNK": link},
    }


def extract_ot_from_url(url: str) -> str | None:
    """Mirror the feeder's object-type extraction (parent dir of filename)."""
    path = url.split("?", 1)[0].rstrip("/")
    parts = [p for p in path.split("/") if p]
    if len(parts) < 2:
        return None
    return parts[-2]


def decode_jwt_payload(token: str) -> dict[str, Any] | None:
    """Best-effort decode of a JWT payload (used for logging device responses)."""
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return None
        payload = parts[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
    except Exception:  # noqa: BLE001
        return None
