#!/usr/bin/env python3
"""Offline self-test for the petivity-local backend/protocol code.

Runs with only the Python standard library: paho-mqtt is stubbed so this can be
run on the workstation before building the Docker image.

    python serverfiles/tests/selftest.py
"""
from __future__ import annotations

import base64
import contextlib
import http.client
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import types
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))


def install_paho_stub() -> None:
    paho = types.ModuleType("paho")
    paho.__path__ = []
    mqtt_pkg = types.ModuleType("paho.mqtt")
    mqtt_pkg.__path__ = []
    client_mod = types.ModuleType("paho.mqtt.client")

    class _Info:
        rc = 0
        mid = 1

        def wait_for_publish(self, timeout=None):
            return None

    class Client:
        def __init__(self, *args, **kwargs):
            self.on_connect = None
            self.on_disconnect = None
            self.on_message = None
            self.published = []
            self.subscribed = []

        def username_pw_set(self, *args, **kwargs):
            pass

        def reconnect_delay_set(self, *args, **kwargs):
            pass

        def will_set(self, *args, **kwargs):
            pass

        def connect(self, *args, **kwargs):
            pass

        def loop_start(self):
            pass

        def loop_stop(self):
            pass

        def loop_forever(self, *args, **kwargs):
            pass

        def disconnect(self):
            pass

        def subscribe(self, topic, qos=0):
            self.subscribed.append((topic, qos))
            return (0, 1)

        def publish(self, topic, payload=None, qos=0, retain=False):
            if isinstance(payload, str):
                payload = payload.encode()
            self.published.append((topic, payload, qos, retain))
            return _Info()

    client_mod.Client = Client
    client_mod.CallbackAPIVersion = type("CallbackAPIVersion", (), {"VERSION2": 2})
    client_mod.MQTTv311 = 4
    client_mod.MQTT_ERR_SUCCESS = 0
    mqtt_pkg.client = client_mod
    paho.mqtt = mqtt_pkg
    sys.modules["paho"] = paho
    sys.modules["paho.mqtt"] = mqtt_pkg
    sys.modules["paho.mqtt.client"] = client_mod


install_paho_stub()

import petivity_proto as proto  # noqa: E402
import petivity_state as state_mod  # noqa: E402
import petivity_ha as ha  # noqa: E402
import petivity_live as live_mod  # noqa: E402
import petivity_record as record_mod  # noqa: E402
import petivity_notify as notify_mod  # noqa: E402
import petivity_auth as auth_mod  # noqa: E402
import petivity_backend as backend  # noqa: E402


def b64url_decode(s: str) -> bytes:
    s += "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s.encode())


def test_jwt_and_srf() -> None:
    claims = proto.make_srf_claims(
        "42", "TESTDEVICE01", "DispenseNow", {"portion": 2}, ttl=300, now=1_800_000_000
    )
    assert claims["aud"] == "42_TESTDEVICE01"
    assert claims["iss"] == "CatFeederBackend"
    assert claims["exp"] == 1_800_000_300
    assert claims["fpar"] == {"v": "1.0.0", "portion": 2}
    token = proto.make_unsigned_jwt(claims)
    assert token.endswith("."), "empty signature segment (trailing dot) is required"
    h, p, s = token.split(".")
    assert s == ""
    assert json.loads(b64url_decode(h)) == {"alg": "none", "typ": "JWT"}
    assert json.loads(b64url_decode(p)) == claims

    w = proto.wrap_dispense_now("42", "TESTDEVICE01", 2, now=1_800_000_000)
    assert w["T"] == 23 and w["P"] == 1 and w["MID"] == "TESTDEVICE01"
    got = json.loads(b64url_decode(w["M"]["SM"].split(".")[1]))
    assert got["sub"] == "DispenseNow" and got["fpar"]["portion"] == 2
    assert proto.wrap_ping("42", "TESTDEVICE01")["M"]["SM"].count(".") == 2
    assert proto.wrap_priming("42", "TESTDEVICE01")["M"]["SM"].endswith(".")

    # portions: protocol units are 1/8 cup (1..6, official range 1/8..3/4 cup)
    assert proto.validate_portion_units(1) == 1 and proto.validate_portion_units("6") == 6
    assert proto.cups_to_portion_units(0.125) == 1 and proto.cups_to_portion_units("0.75") == 6
    assert proto.portion_units_to_cups(2) == 0.25 and proto.portion_cups_text(3) == "0.375"
    assert proto.portion_cups_text(6) == "0.75" and "3/4 cup" in proto.portion_label(6)
    assert len(proto.portion_options()) == 6 and proto.portion_options()[0]["label"].startswith("1/8 cup")
    for bad in (0, 7, 0.25, True, "1.5"):
        try:
            proto.validate_portion_units(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid portion units accepted: {bad!r}")
    for bad in (0.1, 0.2, 1.0, "abc", True):
        try:
            proto.cups_to_portion_units(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid cups accepted: {bad!r}")
    assert proto.wrap_dispense_now("42", "TESTDEVICE01", 6)["T"] == 23
    try:
        proto.wrap_dispense_now("42", "TESTDEVICE01", 7)
    except ValueError:
        pass
    else:
        raise AssertionError("wrap_dispense_now accepted 7 units (> 3/4 cup)")


def test_schedule() -> None:
    sample = json.loads((BACKEND_DIR / "schedule.sample.json").read_text())
    w = proto.build_schedule_wrapper("42", "TESTDEVICE01", "US", sample)
    assert w["T"] == 15 and w["M"]["TZN"] == "UTC"
    assert w["M"]["V"] == "1.1.0" and len(w["M"]["SCH"]) == 7
    assert w["M"]["SCH"]["Monday"][1] == {"time": "1800", "num": 1}
    try:
        proto.build_schedule_wrapper("42", "TESTDEVICE01", "US", {"Monday": [{"time": "07:30", "num": 2}]})
    except ValueError:
        pass
    else:
        raise AssertionError("invalid time was accepted")
    # one-shot skip expiry: next occurrence of the weekday/time + 60 s
    mon_0700 = datetime(2026, 12, 21, 7, 0, tzinfo=timezone.utc).timestamp()
    assert backend.next_skip_expiry("Monday", "0800", "UTC", mon_0700) == datetime(
        2026, 12, 21, 8, 1, tzinfo=timezone.utc
    ).timestamp()
    mon_080030 = datetime(2026, 12, 21, 8, 0, 30, tzinfo=timezone.utc).timestamp()
    assert backend.next_skip_expiry("Monday", "0800", "UTC", mon_080030) == datetime(
        2026, 12, 28, 8, 1, tzinfo=timezone.utc
    ).timestamp()
    sun_2300 = datetime(2026, 12, 20, 23, 0, tzinfo=timezone.utc).timestamp()
    assert backend.next_skip_expiry("Sunday", "2330", "UTC", sun_2300) == datetime(
        2026, 12, 20, 23, 31, tzinfo=timezone.utc
    ).timestamp()


def test_schedule_errors() -> None:
    for bad in [
        {"Funday": []},
        {"Monday": [{"time": "2400", "num": 1}]},
        {"Monday": [{"time": "0800", "num": 0}]},
        {"Monday": [{"time": "0800", "num": 7}]},
        {"Monday": [{"time": "0800", "num": 1}, {"time": "0800", "num": 2}]},
    ]:
        try:
            proto.validate_schedule(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid schedule accepted: {bad}")
    ok = proto.validate_schedule({"Monday": [{"time": 800, "num": "1"}], "Tuesday": [], "Wednesday": [{"time": "1600", "num": 6}]})
    assert ok["Monday"] == [{"time": "0800", "num": 1}] and ok["Tuesday"] == []
    assert ok["Wednesday"] == [{"time": "1600", "num": 6}]
    req = proto.build_schedule_wrapper("42", "TESTDEVICE01", "US", {})
    assert req["T"] == 15 and req["M"] == {}


def test_upload_link_and_response() -> None:
    link = proto.make_upload_link("http://192.0.2.50:8099/", "42", "TESTDEVICE01", "Image", 1798000000)
    assert link.startswith("http://192.0.2.50:8099/42/d2c/TESTDEVICE01/Image/")
    assert proto.extract_ot_from_url(link) == "Image"
    l2 = proto.make_upload_link("http://192.0.2.50:8099", "42", "TESTDEVICE01", "LoadCell", 1798000000)
    assert proto.extract_ot_from_url(l2 + "?ignored=1") == "LoadCell"
    signed = proto.make_upload_link(
        "http://192.0.2.50:8099/", "42", "TESTDEVICE01", "Image", 1798000000, token_secret=b"unit-test-secret"
    )
    assert signed.startswith("http://192.0.2.50:8099/u/") and "/42/d2c/TESTDEVICE01/Image/" in signed
    assert proto.extract_ot_from_url(signed) == "Image"
    token = signed.split("/u/", 1)[1].split("/", 1)[0]
    rel = signed.split("/u/", 1)[1].split("/", 1)[1]
    assert token == proto.upload_link_token(b"unit-test-secret", rel)
    assert proto.upload_link_token(b"other-secret", rel) != token
    r = proto.wrap_upload_response("42", "TESTDEVICE01", "US", link)
    assert r["T"] == 24 and r["B"] == 42 and r["M"] == {"ST": "OK", "LNK": link}


def test_next_feed() -> None:
    tz = ZoneInfo("UTC")
    # 2026-12-21 is a Monday
    now = datetime(2026, 12, 21, 6, 0, tzinfo=tz).timestamp()
    shadow = {"TZN": "UTC", "SCH": {"Monday": [{"time": "0800", "num": 1}, {"time": "1600", "num": 2}]}}
    ts, iso = state_mod.compute_next_feed(shadow, now=now)
    expected = datetime(2026, 12, 21, 8, 0, tzinfo=tz).timestamp()
    assert abs(ts - expected) < 1 and iso.endswith("Z"), (ts, expected, iso)
    # after the last meal of the week it wraps to next week
    now2 = datetime(2026, 12, 21, 17, 0, tzinfo=tz).timestamp()
    ts2, iso2 = state_mod.compute_next_feed(shadow, now=now2)
    expected2 = datetime(2026, 12, 28, 8, 0, tzinfo=tz).timestamp()
    assert abs(ts2 - expected2) < 1, (ts2, expected2)
    assert state_mod.compute_next_feed({"TZN": "Invalid/Zone", "SCH": {}}) == (None, None)
    assert state_mod.compute_next_feed({}) == (None, None)


def test_state_store() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = state_mod.StateStore(Path(td), "TESTDEVICE01")
        ts = 1800000000.85
        store.touch(ts)
        status_pl = {
            "Battery": 100, "Bowl": True, "Jam": False, "Tip": False, "Camera": True,
            "PIR": False, "IR": True, "RSSI": -44, "Power": "AC", "Kibble": "Normal",
            "MN": "TestCat", "Wifi": "TestWifi", "V": "1.0.3", "CRON": 1800000000,
            "DVI": {"HWR": "PA0.62", "MCU-FWR": "3.1.6", "SOC-FWR": "3.2.3", "TZ": "UTC"},
        }
        assert store.apply_d2c(29, {"P": 1, "T": 29, "M": {"SUB": 3, "PL": status_pl}}, ts) == "status"
        disp = {"Intended": "1600", "Mode": "Scheduled", "Status": "Success", "Portion": 1, "Weight": 77.6, "EC": 1200, "CRON": 1800000054, "V": "1.1.0"}
        assert store.apply_d2c(29, {"P": 1, "T": 29, "M": {"SUB": 4, "PL": disp}}, ts + 50) == "dispense"
        shadow = {"V": "1.1.1", "TZN": "UTC", "SCH": {"Sunday": [{"time": "0800", "num": 1}]}}
        assert store.apply_d2c(15, {"P": 1, "T": 15, "M": shadow}, ts + 60) == "shadow"
        assert store.apply_d2c(1, {"P": 5, "T": 1, "M": {"DVI": {"MOD": "RV1106", "FWR": "3.2.3"}}}, ts + 61) == "device_info"
        store.add_upload("Image", "x.jpg", 1234, "/uploads/Image/x.jpg")
        snap = store.snapshot()
        assert snap["status"]["Battery"] == 100 and snap["status"]["MN"] == "TestCat"
        assert snap["last_dispense"]["Status"] == "Success"
        assert snap["shadow"]["V"] == "1.1.1" and snap["next_feed_iso"] and snap["next_feed_iso"].endswith("Z")
        assert len(snap["events"]) == 1 and snap["events"][0]["kind"] == "dispense"
        assert snap["uploads"][0]["filename"] == "x.jpg"
        # reload from disk
        store2 = state_mod.StateStore(Path(td), "TESTDEVICE01")
        assert store2.snapshot()["shadow"]["V"] == "1.1.1"
        assert store2.set_feed_portion(3) and store2.snapshot()["feed_portion"] == 3
        assert store2.set_feed_portion(6) and store2.snapshot()["feed_portion"] == 6
        assert not store2.set_feed_portion(0) and not store2.set_feed_portion(7) and not store2.set_feed_portion(True)
        assert store2.snapshot()["quiet_ir"] is True
        store2.set_quiet_ir(False)
        assert store2.snapshot()["quiet_ir"] is False
        assert state_mod.StateStore(Path(td), "TESTDEVICE01").snapshot()["quiet_ir"] is False
        assert store2.status_copy()["Battery"] == 100
        assert store2.snapshot()["night_vision"] == "auto" and store2.snapshot()["bowl_roi"] is True
        assert store2.set_night_vision("ON") == "on" and store2.snapshot()["night_vision"] == "on"
        assert store2.set_night_vision("off") == "off"
        assert store2.set_bowl_roi(False) is False and store2.snapshot()["bowl_roi"] is False
        try:
            store2.set_night_vision("bogus")
        except ValueError:
            pass
        else:
            raise AssertionError("invalid night_vision accepted")
        assert state_mod.StateStore(Path(td), "TESTDEVICE01").snapshot()["night_vision"] == "off"
        assert state_mod.StateStore(Path(td), "TESTDEVICE01").snapshot()["bowl_roi"] is False
        # manual bowl ROI override persistence + validation
        assert store2.snapshot().get("record_roi") is None
        assert store2.set_record_roi([0.2, 0.3, 0.7, 0.9]) == [0.2, 0.3, 0.7, 0.9]
        assert state_mod.StateStore(Path(td), "TESTDEVICE01").snapshot()["record_roi"] == [0.2, 0.3, 0.7, 0.9]
        store2.clear_record_roi()
        assert state_mod.StateStore(Path(td), "TESTDEVICE01").snapshot().get("record_roi") is None
        try:
            store2.set_record_roi([0.6, 0.2, 0.5, 1.0])
        except ValueError:
            pass
        else:
            raise AssertionError("invalid record_roi accepted")
        # one-shot skipped meal tracking (active skips + pending restores)
        skips_ok = [{"day": "Monday", "time": "0800", "num": 1, "expires_ts": 1800000000.0}]
        pending_ok = [{"day": "Tuesday", "time": "1200", "num": 2}]
        assert store2.set_schedule_tracking(skips_ok, pending_ok) == (skips_ok, pending_ok)
        snap_sk = state_mod.StateStore(Path(td), "TESTDEVICE01").snapshot()
        assert snap_sk["schedule_skips"] == skips_ok and snap_sk["schedule_pending_restore"] == pending_ok
        bad_skips, bad_pending = store2.set_schedule_tracking(
            [{"day": "Funday", "time": "0800", "num": 1, "expires_ts": 1}], [{"day": "Monday"}]
        )
        assert bad_skips == [] and bad_pending == []


def test_ha_payloads_and_discovery() -> None:
    data = {
        "status": {
            "Battery": 100, "Power": "AC", "Kibble": "Normal", "MN": "TestCat", "RSSI": -44,
            "Wifi": "TestWifi", "Bowl": True, "Jam": False, "Tip": False, "Camera": True,
            "PIR": False, "IR": True, "V": "1.0.3",
            "DVI": {"HWR": "PA0.62", "MCU-FWR": "3.1.6", "SOC-FWR": "3.2.3", "TZ": "UTC"},
        },
        "status_ts": 1800000000.85,
        "shadow": {"V": "1.1.1", "TZN": "UTC", "SCH": {"Sunday": []}},
        "next_feed_iso": "2026-12-27T16:00:00Z",
        "last_dispense": {"Status": "Success", "Portion": 1},
        "feed_portion": 2,
    }
    out = ha.build_state_payloads(data)
    assert out["battery"] == "100" and out["bowl"] == "ON" and out["jam"] == "OFF"
    assert out["rssi"] == "-44" and out["mcu_fw"] == "3.1.6" and out["next_feed"].endswith("Z")
    assert json.loads(out["shadow"])["V"] == "1.1.1" and json.loads(out["last_dispense"])["Status"] == "Success"
    assert out["feed_portion"] == "0.25" and out["last_status"].endswith("Z")
    assert out["quiet_ir"] == "ON"
    assert out["night_vision"] == "Auto" and out["bowl_roi"] == "ON"
    assert ha.build_state_payloads({"feed_portion": 6})["feed_portion"] == "0.75"
    assert ha.build_state_payloads({"feed_portion": 99})["feed_portion"] == "0.125"
    assert ha.build_state_payloads({"quiet_ir": False})["quiet_ir"] == "OFF"
    assert ha.build_state_payloads({"night_vision": "on"})["night_vision"] == "On"
    assert ha.build_state_payloads({"night_vision": "off"})["night_vision"] == "Off"
    assert ha.build_state_payloads({"night_vision": "weird"})["night_vision"] == "Auto"
    assert ha.build_state_payloads({"bowl_roi": False})["bowl_roi"] == "OFF"

    cfg = types.SimpleNamespace(device_mid="TESTDEVICE01", ha_discovery_prefix="homeassistant")
    msgs = ha.build_discovery_messages(cfg)
    topics = [t for t, _ in msgs]
    assert len(topics) == len(set(topics)), "duplicate discovery topics"
    assert "homeassistant/sensor/petivity_testdevice01/battery/config" in topics
    assert "homeassistant/number/petivity_testdevice01/feed_portion/config" in topics
    assert "homeassistant/button/petivity_testdevice01/feed_now/config" in topics
    assert "homeassistant/switch/petivity_testdevice01/quiet_ir/config" in topics
    assert "homeassistant/select/petivity_testdevice01/night_vision/config" in topics
    assert "homeassistant/switch/petivity_testdevice01/bowl_roi/config" in topics
    for t, c in msgs:
        assert c["device"]["identifiers"] == ["petivity_testdevice01"]
        assert c["availability_topic"] == "petivity/TESTDEVICE01/availability"
        assert c["unique_id"].startswith("petivity_testdevice01_")
        json.dumps(c)
    num_cfg = dict(msgs)["homeassistant/number/petivity_testdevice01/feed_portion/config"]
    assert num_cfg["min"] == 0.125 and num_cfg["max"] == 0.75 and num_cfg["step"] == 0.125
    assert num_cfg["unit_of_measurement"] == "cup"
    sw_cfg = dict(msgs)["homeassistant/switch/petivity_testdevice01/quiet_ir/config"]
    assert sw_cfg["command_topic"] == "petivity/TESTDEVICE01/cmd/quiet_ir"
    assert sw_cfg["state_topic"] == "petivity/TESTDEVICE01/state/quiet_ir"
    assert sw_cfg["payload_on"] == "ON" and sw_cfg["payload_off"] == "OFF"
    nv_cfg = dict(msgs)["homeassistant/select/petivity_testdevice01/night_vision/config"]
    assert nv_cfg["options"] == ["Auto", "On", "Off"]
    assert nv_cfg["command_topic"] == "petivity/TESTDEVICE01/cmd/night_vision"
    assert nv_cfg["state_topic"] == "petivity/TESTDEVICE01/state/night_vision"
    roi_cfg = dict(msgs)["homeassistant/switch/petivity_testdevice01/bowl_roi/config"]
    assert roi_cfg["command_topic"] == "petivity/TESTDEVICE01/cmd/bowl_roi"
    assert roi_cfg["state_topic"] == "petivity/TESTDEVICE01/state/bowl_roi"
    assert roi_cfg["payload_on"] == "ON" and roi_cfg["payload_off"] == "OFF"


def test_live_manager_demand() -> None:
    lv = live_mod.LiveVideoManager("rtsp://192.0.2.20:554/live/0", idle_stop=1.0)
    st = lv.status()
    assert st["enabled"] is True and st["state"] == "idle" and st["desired"] is False
    assert lv.shim_poll(0, 0) == 0
    st = lv.status()
    assert st["shim_online"] is True and st["shim_reported_running"] == 0

    lv.register_viewer()
    assert lv.shim_poll(0, 0) == 1
    assert lv.status()["desired"] is True and lv.status()["viewers"] == 1
    assert lv.shim_poll(1, 0) == 1
    assert lv.status()["shim_reported_running"] == 1

    lv.unregister_viewer()
    assert lv.shim_poll(1, 0) == 1  # idle grace period
    with lv._cond:
        lv._demand_until = time.monotonic() - 0.01
    assert lv.shim_poll(1, 0) == 0

    lv.enabled = False
    lv.register_viewer()
    assert lv.shim_poll(0, 0) == 0 and lv.status()["state"] == "disabled"
    lv.unregister_viewer()
    lv.enabled = True
    assert lv.snapshot(timeout=0.05) is None  # 1s min timeout but no frames produced


def test_live_manager_native_demand() -> None:
    lv = live_mod.LiveVideoManager("rtsp://192.0.2.20:554/live/0", idle_stop=1.0)
    assert lv.status()["native_url"] == "/api/live/native.ts"
    lv.register_native_viewer()
    assert lv.shim_poll(0, 0) == 1
    assert lv.status()["native_viewers"] == 1 and lv.status()["desired"] is True
    with lv._cond:
        now = time.monotonic()
        assert lv._desired_locked(now) is True
        assert lv._decode_desired_locked(now) is False  # no wasted MJPEG decode
    assert lv.wait_rtsp_ready(0.01) is False  # shim still reports stopped
    lv.shim_poll(1, 0)
    assert lv.wait_rtsp_ready(0.2) is True
    lv.native_session_opened()
    st = lv.status()
    assert st["native_streams"] == 1 and st["state"] == "streaming" and st["shim_reported_running"] == 1
    lv.native_session_closed()
    assert lv.status()["native_streams"] == 0
    lv.unregister_native_viewer()
    assert lv.shim_poll(1, 0) == 1  # idle grace
    with lv._cond:
        lv._demand_until = time.monotonic() - 0.01
    assert lv.shim_poll(1, 0) == 0

    # recorder holds keep RTSP alive independently of live viewers
    lv.register_recorder_hold()
    assert lv.shim_poll(0, 0) == 1
    assert lv.status()["recorder_holds"] == 1
    lv.unregister_recorder_hold()
    with lv._cond:
        lv._demand_until = 0.0
    assert lv.shim_poll(0, 0) == 0
    assert lv.status()["recorder_holds"] == 0


def test_live_manager_cached_snapshot() -> None:
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "live_last.jpg"
        p.write_bytes(b"\xff\xd8\xff\xe0test")
        lv = live_mod.LiveVideoManager("rtsp://192.0.2.20:554/live/0", cache_path=p)
        assert lv.cached_snapshot(300) == b"\xff\xd8\xff\xe0test"
        assert lv.cached_snapshot(0) is None
        lv._frame_ts = time.time() - 1000
        assert lv.cached_snapshot(300) is None
        lv._write_cache(b"\xff\xd8\xff\xe0new", force=True)
        lv2 = live_mod.LiveVideoManager("rtsp://192.0.2.20:554/live/0", cache_path=p)
        assert lv2.cached_snapshot(60) == b"\xff\xd8\xff\xe0new"


def test_recorder_watch_and_retention() -> None:
    assert record_mod.parse_roi("0.18,0.32,0.62,1.0") == (0.18, 0.32, 0.62, 1.0)
    assert record_mod.parse_roi((0.1, 0.2, 0.9, 0.95)) == (0.1, 0.2, 0.9, 0.95)
    assert record_mod.parse_roi("") is None and record_mod.parse_roi(None) is None
    assert record_mod.parse_roi("0.5,0.5,0.4,1") is None and record_mod.parse_roi("a,b,c,d") is None
    assert record_mod.parse_roi("0.1,0.2,0.9") is None

    class FakeLive:
        rtsp_url = "rtsp://192.0.2.20:554/live/0"
        def __init__(self) -> None:
            self.holds = 0
        def register_recorder_hold(self) -> None:
            self.holds += 1
        def unregister_recorder_hold(self) -> None:
            self.holds -= 1
        def wait_rtsp_ready(self, timeout: float = 0.01) -> bool:
            return False

    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        live = FakeLive()
        rec = record_mod.PetivityRecorder(live, d, enabled=True, retention_days=7.0, max_clips=100)
        # bowl ROI detection toggle (default ON; OFF = default full-frame detection)
        assert rec.roi_status()["bowl_roi_enabled"] is True and rec.roi_status()["detection_mode"] == "bowl_roi"
        assert rec.status()["bowl_roi_enabled"] is True and rec.status()["detection_mode"] == "bowl_roi"
        assert rec.set_use_roi(False) is False
        assert rec.roi_status()["detection_mode"] == "default" and rec.status()["bowl_roi_enabled"] is False
        assert rec.set_use_roi(True) is True and rec.status()["detection_mode"] == "bowl_roi"
        assert rec.roi_status()["bowl_roi"] == [0.18, 0.32, 0.62, 1.0]
        assert rec.set_roi([0.2, 0.3, 0.7, 0.9]) == [0.2, 0.3, 0.7, 0.9]
        assert rec.roi_status()["bowl_roi"] == [0.2, 0.3, 0.7, 0.9]
        assert rec.set_roi("0.18,0.32,0.62,1.0") == [0.18, 0.32, 0.62, 1.0]
        try:
            rec.set_roi([0.5, 0.5, 0.5, 1.0])
        except ValueError:
            pass
        else:
            raise AssertionError("invalid ROI accepted")
        # trigger/watch bookkeeping works without loading the detector/thread
        rec._ready = True
        t0 = time.monotonic()
        rec.notify("pir")
        with rec._cond:
            assert rec._watch_until >= t0 + rec.pir_watch - 0.5
            assert "pir" in rec._watch_reasons
        first_until = rec._watch_until
        rec.notify("dispense")
        with rec._cond:
            assert rec._watch_until > first_until
            assert rec._watch_reasons == {"pir", "dispense"}
        st = rec.status()
        assert st["state"] == "watching" and st["ready"] is True
        assert st["last_trigger"]["reason"] == "dispense"

        # retention by age
        now = time.time()
        def add_clip(name: str, end_ts: float, size: int = 2048) -> None:
            (d / f"{name}.mp4").write_bytes(b"x" * size)
            meta = {
                "filename": f"{name}.mp4", "start_ts": end_ts - 5.0, "end_ts": end_ts,
                "duration": 5.0, "bytes": size, "triggers": ["pir", "cat_detected"],
                "max_cat_score": 0.42,
            }
            (d / f"{name}.json").write_text(json.dumps(meta), encoding="utf-8")
        add_clip("20200101-000000", now - 8 * 86400)
        add_clip("20200102-000000", now - 6 * 86400)
        add_clip("20200103-000000", now - 3600)
        deleted = rec.purge()
        assert deleted == ["20200101-000000.mp4"], deleted
        assert not (d / "20200101-000000.mp4").exists() and not (d / "20200101-000000.json").exists()
        # retention by max clips (oldest first)
        rec.max_clips = 2
        add_clip("20200104-000000", now - 60)
        deleted = rec.purge()
        assert deleted == ["20200102-000000.mp4"], deleted
        recs = rec.list_recordings()
        assert [r["filename"] for r in recs] == ["20200104-000000.mp4", "20200103-000000.mp4"]
        assert recs[0]["url"] == "/recordings/20200104-000000.mp4"
        assert rec.status()["recordings_count"] == 2 and rec.status()["recordings_bytes"] == 4096


def test_discord_notifier_and_alerts() -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    received: list[tuple[str, dict, bytes]] = []

    class HookHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *args):  # noqa: D401
            return None

        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n)
            received.append((self.path, {k: v for k, v in self.headers.items()}, body))
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def wait_for(pred, timeout: float = 8.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if pred():
                return True
            time.sleep(0.02)
        return pred()

    with tempfile.TemporaryDirectory() as td:
        srv = ThreadingHTTPServer(("127.0.0.1", 0), HookHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        rec_dir = Path(td) / "recordings"
        rec_dir.mkdir()
        notifier = notify_mod.DiscordNotifier(
            alert_webhook=f"http://127.0.0.1:{port}/alert",
            recording_webhook=f"http://127.0.0.1:{port}/rec",
            data_dir=Path(td),
            battery_low_pct=20,
            alert_cooldown=300.0,
            timeout=5.0,
        )
        st = notifier.status()
        assert st["enabled"] and st["alerts_enabled"] and st["recordings_enabled"]
        assert "/alert" not in json.dumps(st) and str(port) not in json.dumps(st)
        notifier.start()
        try:
            engine = notify_mod.AlertEngine(battery_low_pct=20, cooldown=300.0)
            base = {"Power": "AC", "Battery": 100, "Kibble": "Normal", "Jam": False, "Tip": False, "Bowl": True}
            assert engine.on_status({}, base, notifier, now=1000.0) == []  # baseline: no alert
            cur = dict(base, Power="Battery", Battery=85)
            assert engine.on_status(base, cur, notifier, now=1100.0) == ["power_lost"]
            assert engine.on_status(cur, cur, notifier, now=1200.0) == []
            low = dict(cur, Battery=20)
            assert engine.on_status(cur, low, notifier, now=1300.0) == ["battery_low"]
            lower = dict(cur, Battery=10)
            assert engine.on_status(low, lower, notifier, now=1400.0) == []  # latched
            ac = dict(base, Battery=10)
            assert engine.on_status(lower, ac, notifier, now=1400.0) == ["power_restored"]
            cur2 = dict(ac, Power="Battery", Battery=15)
            assert engine.on_status(ac, cur2, notifier, now=2000.0) == ["power_lost", "battery_low"]
            assert engine.on_status(cur2, dict(cur2, Jam=True), notifier, now=2100.0) == ["jam"]
            assert engine.on_status(dict(cur2, Jam=True), dict(cur2, Jam=False), notifier, now=2150.0) == []
            assert engine.on_status(dict(cur2, Jam=False), dict(cur2, Jam=True), notifier, now=2200.0) == []  # cooldown
            assert engine.on_status(dict(cur2, Jam=False), dict(cur2, Jam=True), notifier, now=3000.0) == ["jam"]
            assert engine.on_status(cur2, dict(cur2, Tip=True), notifier, now=3001.0) == ["tip"]
            assert engine.on_status(cur2, dict(cur2, Kibble="Low"), notifier, now=3100.0) == ["kibble_low"]
            assert engine.on_status(dict(cur2, Kibble="Low"), dict(cur2, Kibble="Empty"), notifier, now=3200.0) == ["kibble_empty"]
            assert engine.on_status(dict(cur2, Kibble="Empty"), dict(cur2, Kibble="Normal"), notifier, now=3300.0) == []
            eng2 = notify_mod.AlertEngine(battery_low_pct=20, cooldown=60.0)
            assert eng2.on_dispense({"Status": "Jammed", "Portion": 1}, notifier, now=4000.0) == ["jam"]
            assert eng2.on_dispense({"Status": "Success", "Portion": 1}, notifier, now=4001.0) == []
            assert eng2.on_dispense({"Status": "Tipped over"}, notifier, now=4002.0) == ["tip"]

            def alert_posts():
                return [r for r in received if r[0] == "/alert"]

            assert wait_for(lambda: len(alert_posts()) >= 12), len(alert_posts())
            first = json.loads(alert_posts()[0][2])
            assert first["embeds"][0]["title"] == "AC power lost" and first["username"] == "Petivity Local"
            titles = [json.loads(r[2])["embeds"][0]["title"] for r in alert_posts()]
            assert any("Food level low" in x for x in titles) and any("Battery low" in x for x in titles)

            clip = rec_dir / "20261223-030000.mp4"
            clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"x" * 5000)
            meta = {
                "filename": clip.name,
                "start_ts": 1798023600.0,
                "end_ts": 1798023612.0,
                "duration": 12.0,
                "bytes": clip.stat().st_size,
                "triggers": ["pir", "cat_detected"],
                "max_cat_score": 0.42,
                "stop_reason": "cat_absent",
                "url": "/recordings/" + clip.name,
            }
            assert notifier.submit_recording(meta, rec_dir)
            assert wait_for(lambda: any(r[0] == "/rec" for r in received))
            path, headers, body = [r for r in received if r[0] == "/rec"][0]
            assert path == "/rec" and "multipart/form-data" in headers.get("Content-Type", "")
            assert b'name="payload_json"' in body and b"New cat recording" in body
            assert b'name="files[0]"; filename="20261223-030000.mp4"' in body and b"ftypmp42" in body
            assert notifier.submit_test()
            assert wait_for(lambda: any(r[0] == "/alert" and b"Test notification" in r[2] for r in received))
            st = notifier.status()
            assert st["sent"] >= 14 and st["errors"] == 0, st
            assert "http://127.0.0.1" not in json.dumps(st)
        finally:
            notifier.close()
            srv.shutdown()
            srv.server_close()

        # disabled notifier: no network activity, submit returns False
        off = notify_mod.DiscordNotifier(alert_webhook="", data_dir=Path(td))
        assert off.status()["enabled"] is False and off.submit_test() is False
        assert off.submit_alert(key="x", title="t") is False


def test_auth_manager_and_cli() -> None:
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "auth.json"
        # CLI set-password via stdin (two matching lines); stores hash only, mode 0600
        old_stdin = sys.stdin
        try:
            sys.stdin = io.StringIO("correct-horse-battery\ncorrect-horse-battery\n")
            with contextlib.redirect_stdout(io.StringIO()):
                rc = auth_mod.cli_main(["--auth-file", str(path), "set-password", "--username", "admin"])
        finally:
            sys.stdin = old_stdin
        assert rc == 0 and path.is_file()
        raw = path.read_text(encoding="utf-8")
        assert "correct-horse-battery" not in raw and '"algorithm": "scrypt"' in raw
        if os.name == "posix":
            assert (os.stat(path).st_mode & 0o777) == 0o600
        record = auth_mod.load_auth_file(path)
        assert record and record["username"] == "admin" and record["params"]["n"] == auth_mod.SCRYPT_N
        assert auth_mod.verify_password(record, "admin", "correct-horse-battery")
        assert not auth_mod.verify_password(record, "admin", "wrong")
        assert not auth_mod.verify_password(record, "root", "correct-horse-battery")
        try:
            sys.stdin = io.StringIO("short\nshort\n")
            with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                rc_bad = auth_mod.cli_main(["--auth-file", str(path), "set-password"])
        finally:
            sys.stdin = old_stdin
        assert rc_bad != 0

        # Fast params for the manager tests.
        fast = auth_mod.hash_password("admin", "correct-horse-battery", n=2 ** 13)
        auth_mod.save_auth_file(path, fast)
        mgr = auth_mod.AuthManager(
            path,
            session_ttl=100.0,
            idle_ttl=50.0,
            max_failures=3,
            failure_window=60.0,
            basic_cache_ttl=10.0,
        )
        assert mgr.configured() and mgr.current_username() == "admin"
        ok = mgr.login("admin", "correct-horse-battery", "1.2.3.4", now=1000.0)
        assert ok["ok"] and ok["token"] and ok["csrf"]
        sess = mgr.authenticate(ok["token"], now=1001.0)
        assert sess and sess["username"] == "admin" and sess["csrf"] == ok["csrf"]
        assert mgr.authenticate("not-a-real-token", now=1001.0) is None
        assert mgr.authenticate(ok["token"], now=1055.0) is None  # idle TTL exceeded
        l2 = mgr.login("admin", "correct-horse-battery", "1.2.3.4", now=2000.0)
        assert l2["ok"] and mgr.authenticate(l2["token"], now=2049.0) is not None
        assert mgr.authenticate(l2["token"], now=2180.0) is None  # absolute TTL exceeded

        # Rate limiting: 3 failures lock this IP; another IP is unaffected.
        for i in range(3):
            r = mgr.login("admin", "wrong", "9.9.9.9", now=3000.0 + i)
            assert r["ok"] is False and r["error"] == "invalid"
        r = mgr.login("admin", "correct-horse-battery", "9.9.9.9", now=3010.0)
        assert r["ok"] is False and r["error"] == "rate_limited" and r["retry_after"] >= 1
        assert mgr.login("admin", "correct-horse-battery", "8.8.8.8", now=3010.0)["ok"] is True
        # Basic auth (HA camera style)
        assert mgr.verify_basic("admin", "correct-horse-battery", "7.7.7.7", now=4000.0) is True
        assert mgr.verify_basic("admin", "wrong", "7.7.7.7", now=4001.0) is False

        # Changing the password on disk invalidates existing sessions; old fails, new works.
        s3 = mgr.login("admin", "correct-horse-battery", "5.5.5.5", now=5000.0)
        assert s3["ok"] and mgr.authenticate(s3["token"], now=5001.0)
        time.sleep(0.02)
        auth_mod.save_auth_file(path, auth_mod.hash_password("admin", "another-strong-password", n=2 ** 13))
        assert mgr.authenticate(s3["token"], now=5002.0) is None
        assert mgr.login("admin", "correct-horse-battery", "5.5.5.6", now=5003.0)["ok"] is False
        l4 = mgr.login("admin", "another-strong-password", "5.5.5.6", now=5004.0)
        assert l4["ok"] and mgr.authenticate(l4["token"], now=5005.0)
        mgr.logout(l4["token"])
        assert mgr.authenticate(l4["token"], now=5006.0) is None

        # Missing/invalid auth file fails closed (no login possible).
        path.unlink()
        assert not mgr.configured()
        assert mgr.login("admin", "another-strong-password", "6.6.6.6", now=6000.0)["ok"] is False


class FakeMsg:
    def __init__(self, topic, payload, qos=1, retain=False):
        self.topic = topic
        self.payload = payload if isinstance(payload, bytes) else payload.encode()
        self.qos = qos
        self.retain = retain


def test_backend_message_and_http() -> None:
    with tempfile.TemporaryDirectory() as td:
        # Pre-seed a persisted manual ROI to verify startup loading from state.json.
        (Path(td) / "state.json").write_text(
            json.dumps({"record_roi": [0.25, 0.3, 0.65, 0.9]}), encoding="utf-8"
        )
        cfg = backend.Settings(
            mqtt_host="mosquitto", mqtt_port=1883, mqtt_username="petivity", mqtt_password="secret",
            mqtt_client_id="test", account_id="42", device_mid="TESTDEVICE01",
            device_topic_id="42_TESTDEVICE01", device_mk="US",
            public_base_url="http://192.0.2.50:8099", http_port=0, data_dir=Path(td),
            enable_upload_responder=True, max_upload_bytes=1024 * 1024, log_level="DEBUG",
        )
        app = backend.PetivityBackend(cfg)
        fake = types.SimpleNamespace(published=[])

        def publish(topic, payload=None, qos=0, retain=False):
            if isinstance(payload, str):
                payload = payload.encode()
            fake.published.append((topic, payload, qos, retain))
            return types.SimpleNamespace(rc=0, mid=len(fake.published))

        fake.publish = publish
        app.client = fake
        app._connected = True

        def msgs():
            return [(t, p, q, r) for (t, p, q, r) in fake.published if t.startswith("messages/")]

        req = {"P": 2, "MID": "TESTDEVICE01", "MK": "US", "B": 42, "T": 24, "M": {"OT": "Image", "CRON": 1798000000}}
        app._handle_message(fake, FakeMsg("messages/42/24/TESTDEVICE01/d2c", json.dumps(req)))
        published = [x for x in fake.published if x[0] == "messages/42/24/42_TESTDEVICE01/c2d"]
        assert len(published) == 1, fake.published
        topic, payload, qos, retain = published[0]
        resp = json.loads(payload)
        assert resp["T"] == 24 and resp["M"]["ST"] == "OK" and qos == 1 and retain is False
        link = resp["M"]["LNK"]
        assert link.startswith("http://192.0.2.50:8099/u/") and "/42/d2c/TESTDEVICE01/Image/" in link
        assert proto.extract_ot_from_url(link) == "Image"

        # status message updates state and publishes HA state topics + availability
        status = {"B": 42, "M": {"SUB": 3, "PL": {"Battery": 100, "Bowl": True, "DVI": {"TZ": "UTC"}}},
                  "MID": "TESTDEVICE01", "P": 1, "T": 29}
        app._handle_message(fake, FakeMsg("messages/42/29/TESTDEVICE01/d2c", json.dumps(status)))
        assert any(t == "petivity/TESTDEVICE01/state/battery" and p == b"100" for t, p, q, r in fake.published)
        assert any(t == "petivity/TESTDEVICE01/availability" and p == b"online" for t, p, q, r in fake.published)

        # LoadCell request gets a link too
        req2 = dict(req, M={"OT": "LoadCell", "CRON": 1798000000})
        app._handle_message(fake, FakeMsg("messages/42/24/TESTDEVICE01/d2c", json.dumps(req2)))
        lc = [json.loads(p) for t, p, q, r in fake.published if t == "messages/42/24/42_TESTDEVICE01/c2d"][-1]
        assert proto.extract_ot_from_url(lc["M"]["LNK"]) == "LoadCell"

        # HA command topics -> device c2d commands
        app._handle_message(fake, FakeMsg("petivity/TESTDEVICE01/cmd/feed_portion", "0.25"))
        assert app.state.data["feed_portion"] == 2
        app._handle_message(fake, FakeMsg("petivity/TESTDEVICE01/cmd/feed_portion", "2"))
        assert app.state.data["feed_portion"] == 2
        before = len(msgs())
        app._handle_message(fake, FakeMsg("petivity/TESTDEVICE01/cmd/feed_now", "PRESS"))
        sent = msgs()[before:]
        assert len(sent) == 1 and sent[0][0] == "messages/42/23/42_TESTDEVICE01/c2d"
        j = json.loads(sent[0][1]); claims = json.loads(b64url_decode(j["M"]["SM"].split(".")[1]))
        assert claims["sub"] == "DispenseNow" and claims["fpar"]["portion"] == 2

        # HTTP server (login-protected; feeder poll/upload exceptions)
        auth_path = Path(td) / "auth.json"
        auth_mod.save_auth_file(auth_path, auth_mod.hash_password("admin", "test-password-123", n=2 ** 14))
        srv = backend.UploadHTTPServer(("127.0.0.1", 0), backend.RequestHandler)
        srv.backend = app
        app.httpd = srv
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        try:
            def raw_request(method, path, body=None, headers=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request(method, path, body=body, headers=headers or {})
                r = conn.getresponse(); data = r.read(); st = r.status; hdrs = r.getheaders(); conn.close()
                return st, data, hdrs

            # --- unauthenticated behavior ---
            st, data, hdrs = raw_request("GET", "/", headers={"Accept": "text/html"})
            assert st == 303 and any(k.lower() == "location" and v.startswith("/login?next=") for k, v in hdrs)
            st, data, hdrs = raw_request("GET", "/schedule", headers={"Accept": "text/html"})
            assert st == 303 and any(
                k.lower() == "location" and (v.startswith("/login?next=/schedule") or v.startswith("/login?next=%2Fschedule"))
                for k, v in hdrs
            )
            st, data, _ = raw_request("GET", "/api/state")
            assert st == 401 and json.loads(data)["error"] == "authentication required"
            st, data, _ = raw_request("GET", "/api/live/snapshot.jpg")
            assert st == 401
            st, data, _ = raw_request("GET", "/recordings/nope.mp4")
            assert st == 401
            st, data, _ = raw_request("GET", "/uploads/Image/x.jpg")
            assert st == 401
            st, data, hdrs = raw_request("GET", "/login", headers={"Accept": "text/html"})
            assert st == 200 and b"Sign in" in data and b"No account is configured" not in data
            st, data, _ = raw_request("GET", "/login")
            assert st == 200 and b"Sign in" in data
            st, data, _ = raw_request("GET", "/healthz")
            h = json.loads(data); assert st == 200 and h["ok"] is True and "feeder_online" not in h
            # feeder poll stays reachable without login (from loopback / configured feeder IP)
            st, data, _ = raw_request("GET", "/feeder/rtsp/poll?cur=0&ret=0")
            assert st == 200 and data == b"0 1 0 0\n"
            assert app.feeder_ip_allowed("127.0.0.1") and app.feeder_ip_allowed("192.0.2.20")
            assert not app.feeder_ip_allowed("192.0.2.50")
            # bad login -> 401, no cookies
            st, data, hdrs = raw_request(
                "POST", "/login", json.dumps({"username": "admin", "password": "wrong-password"}).encode(),
                {"Content-Type": "application/json"},
            )
            assert st == 401 and json.loads(data)["error"] == "invalid"
            assert not any(k.lower() == "set-cookie" for k, _ in hdrs)
            # good login (JSON) -> session + csrf cookies
            st, data, hdrs = raw_request(
                "POST", "/login", json.dumps({"username": "admin", "password": "test-password-123"}).encode(),
                {"Content-Type": "application/json"},
            )
            assert st == 200 and json.loads(data)["ok"] is True
            set_cookies = [v for k, v in hdrs if k.lower() == "set-cookie"]
            joined = "; ".join(v.split(";", 1)[0] for v in set_cookies)
            m = re.search(r"petivity_csrf=([^;]+)", joined)
            assert "petivity_session=" in joined and m and any("HttpOnly" in v for v in set_cookies)
            session_cookie = joined
            csrf = m.group(1)
            # HTTP Basic auth works for GET/HEAD (Home Assistant camera / curl)
            basic_ok = "Basic " + base64.b64encode(b"admin:test-password-123").decode()
            st, data, _ = raw_request("GET", "/api/state", headers={"Authorization": basic_ok})
            assert st == 200 and json.loads(data)["feeder_online"] is True
            st, data, _ = raw_request(
                "GET", "/api/state",
                headers={"Authorization": "Basic " + base64.b64encode(b"admin:wrong").decode()},
            )
            assert st == 401
            st, data, _ = raw_request(
                "POST", "/api/prime", body=b"{}",
                headers={"Content-Type": "application/json", "Authorization": basic_ok},
            )
            assert st == 401  # Basic is read-only; POST needs a cookie session
            # cookie-authenticated POST without CSRF header is rejected
            st, data, _ = raw_request(
                "POST", "/api/prime", body=b"{}", headers={"Content-Type": "application/json", "Cookie": session_cookie}
            )
            assert st == 403 and json.loads(data)["ok"] is False
            # JSON login with bad "next" is sanitized; already-authenticated /login redirects
            st, data, hdrs = raw_request("GET", "/login?next=//evil.example", headers={"Accept": "text/html", "Cookie": session_cookie})
            assert st == 303 and not any("evil" in v for k, v in hdrs if k.lower() == "location")

            def request(method, path, body=None, headers=None):
                h = dict(headers or {})
                h.setdefault("Cookie", session_cookie)
                if method == "POST":
                    h.setdefault("X-CSRF-Token", csrf)
                st_, data_, _h = raw_request(method, path, body=body, headers=h)
                return st_, data_

            st, data = request("GET", "/")
            assert st == 200 and b"Petivity Smart Feeder" in data and b"<script>" in data
            assert b'id="btnQuietIr"' in data and b"Quiet IR: " in data
            assert b'id="nightVision"' in data and b'id="btnBowlRoi"' in data and b"Bowl ROI detection: " in data
            assert b'<option value="auto">Auto</option>' in data and b'<option value="on">On (night / IR)</option>' in data
            assert b"is muted by the" not in data
            # settings cog: themes (default black/purple) + detection-zone debug overlay
            assert b'data-theme="purple"' in data and b'id="btnSettings"' in data and b'id="settingsPanel"' in data
            assert b'id="themeSelect"' in data and b"Midnight Purple (default)" in data
            assert b'id="chkDebugZone"' in data and b"Show detection zone overlay (debug)" in data
            assert b'id="roiOverlay"' in data and b'id="roiZone"' in data and b"Detection zone" in data
            assert b'id="btnRoiReset"' in data and b'id="roiValueText"' in data
            assert b'data-handle="nw"' in data and b'data-handle="se"' in data and b'"/api/roi"' in data
            assert b'data-skip=' in data and b"<b>Skip</b> skips that meal once" in data
            st, data = request("GET", "/api/state")
            s = json.loads(data); assert st == 200 and s["feeder_online"] is True and s["status"]["Battery"] == 100
            st, data = request("GET", "/healthz")
            h = json.loads(data); assert st == 200 and h["ok"] is True and h["feeder_online"] is True
            st, data = request("GET", "/api/live/status")
            lv = json.loads(data); assert st == 200 and lv["ok"] is True and lv["live"]["enabled"] is True
            assert lv["live"]["state"] == "idle"
            assert lv["live"]["native_url"] == "/api/live/native.ts" and lv["live"]["native_viewers"] == 0
            # preload shim poll: first integer = RTSP demand, then quiet_ir,
            # recording and night-vision flags (0 auto / 1 on-night / 2 off-day)
            st, data = request("GET", "/feeder/rtsp/poll?cur=0&ret=0")
            assert st == 200 and data == b"0 1 0 0\n"
            app.live.register_viewer()
            st, data = request("GET", "/feeder/rtsp/poll?cur=0&ret=0")
            assert st == 200 and data == b"1 1 0 0\n"
            app.live.unregister_viewer()
            with app.live._cond:
                app.live._demand_until = 0.0
            st, data = request("GET", "/feeder/rtsp/poll?cur=0&ret=0")
            assert st == 200 and data == b"0 1 0 0\n"
            # quiet IR toggle via HA command topic -> state topic + poll flag
            app._handle_message(fake, FakeMsg("petivity/TESTDEVICE01/cmd/quiet_ir", "OFF"))
            assert app.state.data["quiet_ir"] is False
            assert any(t == "petivity/TESTDEVICE01/state/quiet_ir" and p == b"OFF" for t, p, q, r in fake.published)
            st, data = request("GET", "/feeder/rtsp/poll?cur=0&ret=0")
            assert st == 200 and data == b"0 0 0 0\n"
            app._handle_message(fake, FakeMsg("petivity/TESTDEVICE01/cmd/quiet_ir", "ON"))
            assert app.state.data["quiet_ir"] is True
            st, data = request("GET", "/feeder/rtsp/poll?cur=0&ret=0")
            assert st == 200 and data == b"0 1 0 0\n"
            # dashboard Quiet IR button endpoint (same state as the HA switch)
            st, data = request("POST", "/api/quiet_ir", body=b'{"enabled": false}', headers={"Content-Type": "application/json"})
            assert st == 200 and json.loads(data)["quiet_ir"] is False and app.state.data["quiet_ir"] is False
            assert fake.published[-1][0] == "petivity/TESTDEVICE01/state/quiet_ir" or any(
                t == "petivity/TESTDEVICE01/state/quiet_ir" and p == b"OFF" for t, p, q, r in fake.published
            )
            st, data = request("GET", "/feeder/rtsp/poll?cur=0&ret=0")
            assert st == 200 and data == b"0 0 0 0\n"
            st, data = request("POST", "/api/quiet_ir", body=b'{"enabled": true}', headers={"Content-Type": "application/json"})
            assert st == 200 and json.loads(data)["quiet_ir"] is True and app.state.data["quiet_ir"] is True
            st, data = request("GET", "/feeder/rtsp/poll?cur=0&ret=0")
            assert st == 200 and data == b"0 1 0 0\n"
            st, data = request("POST", "/api/quiet_ir", body=b'{"enabled": "bogus"}', headers={"Content-Type": "application/json"})
            assert st == 400 and json.loads(data)["ok"] is False and app.state.data["quiet_ir"] is True
            # recording flag is forwarded to the shim (camera LED fade)
            with app.recorder._cond:
                app.recorder._recording = True
            st, data = request("GET", "/feeder/rtsp/poll?cur=0&ret=0")
            assert st == 200 and data == b"0 1 1 0\n"
            with app.recorder._cond:
                app.recorder._recording = False
            assert app.recorder.recording_now() is False
            # night vision mode: HA select topic -> state payload + poll flag
            app._handle_message(fake, FakeMsg("petivity/TESTDEVICE01/cmd/night_vision", "On"))
            assert app.state.data["night_vision"] == "on"
            assert any(t == "petivity/TESTDEVICE01/state/night_vision" and p == b"On" for t, p, q, r in fake.published)
            st, data = request("GET", "/feeder/rtsp/poll?cur=0&ret=0")
            assert st == 200 and data == b"0 1 0 1\n"
            app._handle_message(fake, FakeMsg("petivity/TESTDEVICE01/cmd/night_vision", "Off"))
            assert app.state.data["night_vision"] == "off"
            st, data = request("GET", "/feeder/rtsp/poll?cur=0&ret=0")
            assert st == 200 and data == b"0 1 0 2\n"
            app._handle_message(fake, FakeMsg("petivity/TESTDEVICE01/cmd/night_vision", "bogus"))
            assert app.state.data["night_vision"] == "off"
            app._handle_message(fake, FakeMsg("petivity/TESTDEVICE01/cmd/night_vision", "Auto"))
            assert app.state.data["night_vision"] == "auto"
            st, data = request("GET", "/feeder/rtsp/poll?cur=0&ret=0")
            assert st == 200 and data == b"0 1 0 0\n"
            # dashboard night vision API
            st, data = request("POST", "/api/night_vision", body=b'{"mode":"ON"}', headers={"Content-Type": "application/json"})
            assert st == 200 and json.loads(data)["night_vision"] == "on" and app.state.data["night_vision"] == "on"
            assert any(t == "petivity/TESTDEVICE01/state/night_vision" and p == b"On" for t, p, q, r in fake.published)
            st, data = request("POST", "/api/night_vision", body=b'{"mode":"auto"}', headers={"Content-Type": "application/json"})
            assert st == 200 and json.loads(data)["night_vision"] == "auto"
            st, data = request("POST", "/api/night_vision", body=b'{"mode":"night"}', headers={"Content-Type": "application/json"})
            assert st == 400 and json.loads(data)["ok"] is False and app.state.data["night_vision"] == "auto"
            # bowl ROI detection toggle (ON = bowl area; OFF = default full-frame)
            assert app.state.data["bowl_roi"] is True and app.recorder.roi_status()["bowl_roi_enabled"] is True
            assert app.recorder.roi_status()["detection_mode"] == "bowl_roi"
            app._handle_message(fake, FakeMsg("petivity/TESTDEVICE01/cmd/bowl_roi", "OFF"))
            assert app.state.data["bowl_roi"] is False and app.recorder.roi_status()["bowl_roi_enabled"] is False
            assert app.recorder.roi_status()["detection_mode"] == "default"
            assert any(t == "petivity/TESTDEVICE01/state/bowl_roi" and p == b"OFF" for t, p, q, r in fake.published)
            st, data = request("POST", "/api/bowl_roi", body=b'{"enabled": true}', headers={"Content-Type": "application/json"})
            assert st == 200 and json.loads(data)["bowl_roi"] is True and app.recorder.roi_status()["detection_mode"] == "bowl_roi"
            st, data = request("POST", "/api/bowl_roi", body=b'{"enabled": "bogus"}', headers={"Content-Type": "application/json"})
            assert st == 400 and json.loads(data)["ok"] is False and app.state.data["bowl_roi"] is True
            # manual bowl ROI adjust/reset (debug overlay drag); startup loads saved override
            default_roi = [0.18, 0.32, 0.62, 1.0]
            assert app.recorder.roi_status()["bowl_roi"] == [0.25, 0.3, 0.65, 0.9]
            st, data = request("POST", "/api/roi", body=b'{"roi":[0.22,0.30,0.60,0.95]}', headers={"Content-Type": "application/json"})
            assert st == 200 and json.loads(data)["bowl_roi"] == [0.22, 0.3, 0.6, 0.95]
            assert app.recorder.roi_status()["bowl_roi"] == [0.22, 0.3, 0.6, 0.95]
            assert app.state.data["record_roi"] == [0.22, 0.3, 0.6, 0.95]
            assert app.public_state()["recorder"]["bowl_roi"] == [0.22, 0.3, 0.6, 0.95]
            st, data = request("POST", "/api/roi", body=b'{"roi":"0.15,0.25,0.55,0.85"}', headers={"Content-Type": "application/json"})
            assert st == 200 and json.loads(data)["bowl_roi"] == [0.15, 0.25, 0.55, 0.85]
            st, data = request("POST", "/api/roi", body=b'{"roi":[0.6,0.2,0.5,1.0]}', headers={"Content-Type": "application/json"})
            assert st == 400 and json.loads(data)["ok"] is False and app.recorder.roi_status()["bowl_roi"] == [0.15, 0.25, 0.55, 0.85]
            st, data = request("POST", "/api/roi", body=b'{"roi":[0.5,0.5,0.5,1.0]}', headers={"Content-Type": "application/json"})
            assert st == 400 and json.loads(data)["ok"] is False
            st, data = request("POST", "/api/roi", body=b'{"roi":"nope"}', headers={"Content-Type": "application/json"})
            assert st == 400 and json.loads(data)["ok"] is False
            st, data = request("POST", "/api/roi", body=b'{"roi":[0.2,0.2,0.8,0.8,1.0]}', headers={"Content-Type": "application/json"})
            assert st == 400 and json.loads(data)["ok"] is False
            st, data = request("POST", "/api/roi", body=b'{"reset":true}', headers={"Content-Type": "application/json"})
            assert st == 200 and json.loads(data)["bowl_roi"] == default_roi and app.state.data.get("record_roi") is None
            # notification test endpoint without webhook configured
            st, data = request("POST", "/api/notifications/test", body=b"{}", headers={"Content-Type": "application/json"})
            assert st == 400 and json.loads(data)["ok"] is False
            st, data = request("GET", "/api/state")
            s = json.loads(data)
            assert s["quiet_ir"] is True and s["night_vision"] == "auto" and s["bowl_roi"] is True
            assert s["notifications"]["enabled"] is False

            # web API -> c2d commands
            before = len(msgs())
            st, data = request("POST", "/api/prime", body=b"{}", headers={"Content-Type": "application/json"})
            assert st == 200 and json.loads(data)["ok"] is True
            sent = msgs()[before:]
            assert len(sent) == 1 and sent[0][0] == "messages/42/23/42_TESTDEVICE01/c2d"
            claims = json.loads(b64url_decode(json.loads(sent[0][1])["M"]["SM"].split(".")[1]))
            assert claims["sub"] == "Priming"

            sample = json.loads((BACKEND_DIR / "schedule.sample.json").read_text())
            before = len(msgs())
            st, data = request("POST", "/api/schedule", body=json.dumps(sample).encode(), headers={"Content-Type": "application/json"})
            assert st == 200 and json.loads(data)["ok"] is True
            sent = msgs()[before:]
            assert len(sent) == 1 and sent[0][0] == "messages/42/15/42_TESTDEVICE01/c2d"
            assert json.loads(sent[0][1])["M"]["SCH"]["Monday"][0] == {"time": "0800", "num": 1}

            # one-shot meal skip: skipped meal omitted from feeder payload, expiry persisted
            skip_sched = {
                "V": "1.1.1", "TZN": "UTC",
                "SCH": {
                    "Monday": [{"time": "0800", "num": 1, "skip": True}, {"time": "1200", "num": 2}],
                    "Tuesday": [{"time": "0900", "num": 1}],
                },
            }
            before = len(msgs())
            st, data = request("POST", "/api/schedule", body=json.dumps(skip_sched).encode(), headers={"Content-Type": "application/json"})
            assert st == 200 and json.loads(data)["ok"] is True
            sent = msgs()[before:]
            assert len(sent) == 1 and sent[0][0] == "messages/42/15/42_TESTDEVICE01/c2d"
            wire_sch = json.loads(sent[0][1])["M"]["SCH"]
            assert wire_sch["Monday"] == [{"time": "1200", "num": 2}]
            assert wire_sch["Tuesday"] == [{"time": "0900", "num": 1}]
            skips_state = app.state.data["schedule_skips"]
            assert len(skips_state) == 1 and skips_state[0]["day"] == "Monday" and skips_state[0]["time"] == "0800"
            assert skips_state[0]["num"] == 1 and skips_state[0]["expires_ts"] > time.time()
            first_exp = skips_state[0]["expires_ts"]
            st, data = request("GET", "/api/state")
            assert json.loads(data)["schedule_skips"][0]["time"] == "0800"
            # resaving another edit preserves the active skip's expiry
            skip_sched["SCH"]["Tuesday"][0]["num"] = 2
            st, data = request("POST", "/api/schedule", body=json.dumps(skip_sched).encode(), headers={"Content-Type": "application/json"})
            assert st == 200 and app.state.data["schedule_skips"][0]["expires_ts"] == first_exp
            # revoking skip sends the meal back and clears active skips
            skip_sched["SCH"]["Monday"][0].pop("skip")
            before = len(msgs())
            st, data = request("POST", "/api/schedule", body=json.dumps(skip_sched).encode(), headers={"Content-Type": "application/json"})
            assert st == 200
            wire_sch = json.loads(msgs()[before:][0][1])["M"]["SCH"]
            assert wire_sch["Monday"] == [{"time": "0800", "num": 1}, {"time": "1200", "num": 2}]
            assert app.state.data["schedule_skips"] == [] and app.state.data["schedule_pending_restore"] == []
            # re-enable, simulate feeder shadow without the meal, expire once, restore
            skip_sched["SCH"]["Monday"][0]["skip"] = True
            st, data = request("POST", "/api/schedule", body=json.dumps(skip_sched).encode(), headers={"Content-Type": "application/json"})
            assert st == 200
            exp = app.state.data["schedule_skips"][0]["expires_ts"]
            echoed = {"M": {"V": "1.1.1", "TZN": "UTC", "SCH": {
                "Monday": [{"time": "1200", "num": 2}], "Tuesday": [{"time": "0900", "num": 2}]}}}
            app.state.apply_d2c(15, echoed, time.time())
            before = len(msgs())
            app._process_skipped_meals(now=exp + 1)
            assert app.state.data["schedule_skips"] == []
            assert len(app.state.data["schedule_pending_restore"]) == 1
            assert app.state.data["schedule_pending_restore"][0]["day"] == "Monday"
            sent = msgs()[before:]
            assert len(sent) == 1 and sent[0][0] == "messages/42/15/42_TESTDEVICE01/c2d"
            restored = json.loads(sent[0][1])["M"]["SCH"]
            assert restored["Monday"] == [{"time": "0800", "num": 1}, {"time": "1200", "num": 2}]
            assert restored["Tuesday"] == [{"time": "0900", "num": 2}]
            # feeder echo confirms restore -> pending clears, nothing else sent
            app.state.apply_d2c(15, {"M": {"V": "1.1.1", "TZN": "UTC", "SCH": restored}}, time.time())
            before = len(msgs())
            app._process_skipped_meals(now=exp + 2)
            assert app.state.data["schedule_pending_restore"] == [] and len(msgs()[before:]) == 0

            st, data = request("POST", "/api/feed", body=b'{"portion": 3}', headers={"Content-Type": "application/json"})
            assert st == 200 and json.loads(data)["portion"] == 3 and app.state.data["feed_portion"] == 3
            assert json.loads(data)["cups"] == 0.375 and json.loads(data)["grams"] == 36
            st, data = request("POST", "/api/feed", body=b'{"cups": 0.5}', headers={"Content-Type": "application/json"})
            assert st == 200 and json.loads(data)["portion"] == 4 and app.state.data["feed_portion"] == 4
            st, data = request("POST", "/api/feed", body=b'{"portion": 0}', headers={"Content-Type": "application/json"})
            assert st == 400 and json.loads(data)["ok"] is False
            st, data = request("POST", "/api/feed", body=b'{"portion": 7}', headers={"Content-Type": "application/json"})
            assert st == 400 and json.loads(data)["ok"] is False
            st, data = request("POST", "/api/feed", body=b'{"cups": 0.2}', headers={"Content-Type": "application/json"})
            assert st == 400 and json.loads(data)["ok"] is False
            st, data = request("GET", "/api/state")
            s = json.loads(data)
            assert s["feed_portion"] == 4 and s["feed_cups"] == 0.5 and s["feed_label"] == "1/2 cup (≈48 g)"
            assert len(s["portion_options"]) == 6 and s["portion_options"][5]["cups"] == 0.75
            assert "recorder" in s and isinstance(s["recordings"], list)
            st, data = request("GET", "/api/recordings")
            rj = json.loads(data)
            assert st == 200 and rj["ok"] is True and "recorder" in rj and isinstance(rj["recordings"], list)
            st, data = request("GET", "/recordings/nope.mp4")
            assert st == 404
            st, data = request("GET", "/schedule")
            assert st == 200 and b"Feeding schedule" in data and b"Save schedule to feeder" in data
            assert b'data-skip=' in data and b"<b>Skip</b> skips that meal once" in data

            # device HTTP upload via link path
            path = urllib.parse.urlsplit(link).path
            body = b"fake-jpeg-bytes" * 10
            st, data = request("PUT", path, body=body, headers={"Content-Type": "application/octet-stream"})
            assert st == 200, (st, data)
            stored = Path(td) / "uploads" / "Image" / link.rsplit("/", 1)[-1]
            assert stored.read_bytes() == body
            assert app.stats["uploads"] == 1
            st, data = request("GET", f"/uploads/Image/{stored.name}")
            assert st == 200 and data == body
            # upload recorded in state & exposed in API
            st, data = request("GET", "/api/state")
            ups = json.loads(data)["uploads"]
            assert ups and ups[-1]["filename"] == stored.name and ups[-1]["url"].startswith("/uploads/Image/")
            # duplicate upload is stored with suffix, original untouched
            st, data = request("PUT", path, body=b"second", headers={"Content-Length": "6"})
            assert st == 200 and stored.read_bytes() == body
            assert len(list(stored.parent.glob(stored.name + "*"))) == 2
            # upload links are signed: tampered token and unsigned legacy path are rejected
            u = urllib.parse.urlsplit(link).path.strip("/").split("/")
            bad_upload = "/u/" + "0" * 32 + "/" + "/".join(u[2:])
            st, data, _ = raw_request("PUT", bad_upload, body=b"nope", headers={"Content-Length": "4"})
            assert st == 403
            st, data, _ = raw_request(
                "PUT", "/42/d2c/TESTDEVICE01/Image/unsigned.jpg", body=b"nope", headers={"Content-Length": "4"}
            )
            assert st == 403
            assert not (Path(td) / "uploads" / "Image" / "unsigned.jpg").exists()

            # logout invalidates the session server-side and clears cookies
            st, data, hdrs = raw_request(
                "POST", "/logout", body=b"{}",
                headers={"Content-Type": "application/json", "Cookie": session_cookie, "X-CSRF-Token": csrf},
            )
            assert st == 200 and json.loads(data)["ok"] is True
            assert any(k.lower() == "set-cookie" and "Max-Age=0" in v for k, v in hdrs)
            st, data, _ = raw_request("GET", "/api/state", headers={"Cookie": session_cookie})
            assert st == 401

            # logs written
            log_files = list((Path(td) / "logs").glob("messages-*.jsonl"))
            assert log_files and len(log_files[0].read_text().splitlines()) >= 3
        finally:
            srv.shutdown(); srv.server_close()
            app.message_log.close(); app.upload_log.close()


def main() -> int:
    tests = [
        test_jwt_and_srf,
        test_schedule,
        test_schedule_errors,
        test_upload_link_and_response,
        test_next_feed,
        test_state_store,
        test_ha_payloads_and_discovery,
        test_live_manager_demand,
        test_live_manager_native_demand,
        test_live_manager_cached_snapshot,
        test_recorder_watch_and_retention,
        test_discord_notifier_and_alerts,
        test_auth_manager_and_cli,
        test_backend_message_and_http,
    ]
    for t in tests:
        t()
        print("PASS", t.__name__)
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
