"""Home Assistant MQTT Discovery definitions + state payload mapping."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from petivity_proto import portion_cups_text


def node_id(device_mid: str) -> str:
    return "petivity_" + re.sub(r"[^a-z0-9]+", "_", device_mid.lower()).strip("_")


def base_topic(device_mid: str) -> str:
    return f"petivity/{device_mid}"


def state_topic(device_mid: str, key: str) -> str:
    return f"{base_topic(device_mid)}/state/{key}"


def cmd_topic(device_mid: str, key: str) -> str:
    return f"{base_topic(device_mid)}/cmd/{key}"


def availability_topic(device_mid: str) -> str:
    return f"{base_topic(device_mid)}/availability"


def _iso_utc(ts: float | int | None) -> str | None:
    if not ts:
        return None
    try:
        return (
            datetime.fromtimestamp(float(ts), timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
    except Exception:  # noqa: BLE001
        return None


def build_state_payloads(data: dict[str, Any]) -> dict[str, str]:
    """Translate the persisted state dict into MQTT state payloads by key."""
    out: dict[str, str] = {}
    st = data.get("status") if isinstance(data.get("status"), dict) else {}

    def put(key: str, value: Any) -> None:
        if value is not None:
            out[key] = str(value)

    if "Battery" in st:
        put("battery", st.get("Battery"))
    if "Power" in st:
        put("power", st.get("Power"))
    if "Kibble" in st:
        put("kibble", st.get("Kibble"))
    if "MN" in st:
        put("cat_name", st.get("MN"))
    if "RSSI" in st:
        put("rssi", st.get("RSSI"))
    if "Wifi" in st:
        put("wifi", st.get("Wifi"))
    if "V" in st:
        put("sw_controller", st.get("V"))

    dvi = st.get("DVI") if isinstance(st.get("DVI"), dict) else {}
    put("timezone", dvi.get("TZ"))
    put("soc_fw", dvi.get("SOC-FWR"))
    put("mcu_fw", dvi.get("MCU-FWR"))
    put("hw_rev", dvi.get("HWR"))

    for key, src in (
        ("bowl", "Bowl"),
        ("jam", "Jam"),
        ("tip", "Tip"),
        ("camera", "Camera"),
        ("pir", "PIR"),
        ("ir", "IR"),
    ):
        if src in st:
            out[key] = "ON" if bool(st.get(src)) else "OFF"

    last_status = _iso_utc(data.get("status_ts"))
    if last_status:
        out["last_status"] = last_status
    out["quiet_ir"] = "ON" if bool(data.get("quiet_ir", True)) else "OFF"
    night_mode = str(data.get("night_vision") or "auto").strip().lower()
    out["night_vision"] = {"auto": "Auto", "on": "On", "off": "Off"}.get(night_mode, "Auto")
    out["bowl_roi"] = "ON" if bool(data.get("bowl_roi", True)) else "OFF"

    shadow = data.get("shadow")
    if isinstance(shadow, dict) and shadow:
        out["shadow"] = json.dumps(shadow, ensure_ascii=False, separators=(",", ":"))
        out["next_feed"] = data.get("next_feed_iso") or "unknown"

    disp = data.get("last_dispense")
    if isinstance(disp, dict) and disp:
        out["last_dispense"] = json.dumps(disp, ensure_ascii=False, separators=(",", ":"))

    try:
        out["feed_portion"] = portion_cups_text(data.get("feed_portion", 1))
    except Exception:  # noqa: BLE001
        out["feed_portion"] = portion_cups_text(1)
    return out


def build_discovery_messages(cfg: Any) -> list[tuple[str, dict[str, Any]]]:
    """Return [(discovery_topic, retained_config_dict), ...]."""
    mid = cfg.device_mid
    prefix = (getattr(cfg, "ha_discovery_prefix", "homeassistant") or "homeassistant").strip("/")
    node = node_id(mid)
    device = {
        "identifiers": [node],
        "name": "Petivity Smart Feeder",
        "manufacturer": "Purina",
        "model": "Petivity CF1A",
        "serial_number": mid,
    }
    avail = {
        "availability_topic": availability_topic(mid),
        "payload_available": "online",
        "payload_not_available": "offline",
    }
    msgs: list[tuple[str, dict[str, Any]]] = []

    def add(component: str, obj: str, config: dict[str, Any]) -> None:
        c = dict(config)
        c["unique_id"] = f"{node}_{obj}"
        c["device"] = device
        c.update(avail)
        msgs.append((f"{prefix}/{component}/{node}/{obj}/config", c))

    def sensor(obj: str, name: str, key: str, **extra: Any) -> None:
        c = {"name": name, "state_topic": state_topic(mid, key)}
        c.update(extra)
        add("sensor", obj, c)

    def binary(obj: str, name: str, key: str, **extra: Any) -> None:
        c = {
            "name": name,
            "state_topic": state_topic(mid, key),
            "payload_on": "ON",
            "payload_off": "OFF",
        }
        c.update(extra)
        add("binary_sensor", obj, c)

    sensor("battery", "Battery", "battery", unit_of_measurement="%", device_class="battery", state_class="measurement")
    sensor("power", "Power source", "power", icon="mdi:power-plug")
    sensor("kibble", "Kibble level", "kibble", icon="mdi:pet-food")
    sensor("cat_name", "Last cat", "cat_name", icon="mdi:cat")
    sensor("rssi", "Wi-Fi signal", "rssi", unit_of_measurement="dBm", device_class="signal_strength", state_class="measurement", entity_category="diagnostic", icon="mdi:wifi")
    sensor("wifi", "Wi-Fi network", "wifi", entity_category="diagnostic", icon="mdi:wifi-cog")
    sensor("timezone", "Timezone", "timezone", entity_category="diagnostic", icon="mdi:map-clock")
    sensor("soc_fw", "SoC firmware", "soc_fw", entity_category="diagnostic", icon="mdi:chip")
    sensor("mcu_fw", "MCU firmware", "mcu_fw", entity_category="diagnostic", icon="mdi:chip")
    sensor("hw_rev", "Hardware revision", "hw_rev", entity_category="diagnostic", icon="mdi:chip")
    sensor("sw_controller", "Controller software", "sw_controller", entity_category="diagnostic")
    sensor("last_status", "Last status update", "last_status", device_class="timestamp", entity_category="diagnostic", icon="mdi:clock-outline")
    sensor(
        "next_feed",
        "Next feeding",
        "next_feed",
        device_class="timestamp",
        json_attributes_topic=state_topic(mid, "shadow"),
        icon="mdi:calendar-clock",
    )
    sensor(
        "last_dispense",
        "Last dispense",
        "last_dispense",
        value_template="{{ value_json.Status }}",
        json_attributes_topic=state_topic(mid, "last_dispense"),
        icon="mdi:food",
    )

    binary("bowl", "Bowl present", "bowl", icon="mdi:bowl")
    binary("jam", "Jam", "jam", device_class="problem", icon="mdi:alert")
    binary("tip", "Tip detected", "tip", device_class="problem", icon="mdi:alert-outline")
    binary("camera", "Camera active", "camera", icon="mdi:cctv")
    binary("pir", "PIR motion", "pir", device_class="motion", icon="mdi:motion-sensor")
    binary("ir", "IR LED", "ir", icon="mdi:lightbulb-on-outline")

    add(
        "number",
        "feed_portion",
        {
            "name": "Feed portion",
            "state_topic": state_topic(mid, "feed_portion"),
            "command_topic": cmd_topic(mid, "feed_portion"),
            "min": 0.125,
            "max": 0.75,
            "step": 0.125,
            "unit_of_measurement": "cup",
            "mode": "box",
            "icon": "mdi:cup",
        },
    )
    add(
        "button",
        "feed_now",
        {
            "name": "Feed now",
            "command_topic": cmd_topic(mid, "feed_now"),
            "payload_press": "PRESS",
            "icon": "mdi:food",
        },
    )
    add(
        "button",
        "prime",
        {
            "name": "Prime",
            "command_topic": cmd_topic(mid, "prime"),
            "payload_press": "PRESS",
            "icon": "mdi:cog-play",
        },
    )
    add(
        "button",
        "request_shadow",
        {
            "name": "Refresh schedule",
            "command_topic": cmd_topic(mid, "request_shadow"),
            "payload_press": "PRESS",
            "icon": "mdi:refresh",
        },
    )
    add(
        "switch",
        "quiet_ir",
        {
            "name": "Quiet IR (no camera click)",
            "state_topic": state_topic(mid, "quiet_ir"),
            "command_topic": cmd_topic(mid, "quiet_ir"),
            "payload_on": "ON",
            "payload_off": "OFF",
            "state_on": "ON",
            "state_off": "OFF",
            "icon": "mdi:volume-off",
        },
    )
    add(
        "select",
        "night_vision",
        {
            "name": "Night vision mode",
            "state_topic": state_topic(mid, "night_vision"),
            "command_topic": cmd_topic(mid, "night_vision"),
            "options": ["Auto", "On", "Off"],
            "icon": "mdi:weather-night",
        },
    )
    add(
        "switch",
        "bowl_roi",
        {
            "name": "Bowl ROI detection",
            "state_topic": state_topic(mid, "bowl_roi"),
            "command_topic": cmd_topic(mid, "bowl_roi"),
            "payload_on": "ON",
            "payload_off": "OFF",
            "state_on": "ON",
            "state_off": "OFF",
            "icon": "mdi:image-filter-center-focus",
        },
    )
    return msgs
