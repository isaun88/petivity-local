#!/usr/bin/env python3
"""CLI to send local commands to the Petivity feeder via the local Mosquitto.

Run inside the petivity-local container (it has the MQTT credentials in env):

  docker compose exec petivity-local python petivity_cli.py ping
  docker compose exec petivity-local python petivity_cli.py priming
  docker compose exec petivity-local python petivity_cli.py dispense --portion 1   # 1/8-cup units 1..6
  docker compose exec petivity-local python petivity_cli.py dispense --cups 0.25  # or cups 0.125..0.75
  docker compose exec petivity-local python petivity_cli.py schedule --file /app/schedule.sample.json
  docker compose exec petivity-local python petivity_cli.py request-shadow

Commands are ordinary MQTT publishes on the c2d topics the feeder subscribes to.
The T=23 commands use an unsigned JWT (alg none, empty signature) which the
stock feeder accepts (it only verifies a signature when one is present).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import paho.mqtt.client as mqtt

from petivity_proto import (
    WEEKDAYS,
    T_SCHEDULE_SHADOW,
    T_SECURE_REMOTE_FUNC,
    build_schedule_wrapper,
    cups_to_portion_units,
    topic_c2d,
    wrap_dispense_now,
    wrap_ping,
    wrap_priming,
    wrap_shadow_request,
)


def cfg(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name)
    return v if v not in (None, "") else default


def publish(topic: str, payload: dict[str, Any], dry_run: bool = False) -> int:
    text = json.dumps(payload, separators=(",", ":"))
    print(f"topic:   {topic}")
    print(f"payload: {text}")
    if dry_run:
        print("(dry run, nothing published)")
        return 0

    host = cfg("MQTT_HOST", "mosquitto") or "mosquitto"
    port = int(cfg("MQTT_PORT", "1883") or "1883")
    username = cfg("MQTT_USERNAME")
    password = cfg("MQTT_PASSWORD")
    if not password:
        print("ERROR: MQTT_PASSWORD is not set", file=sys.stderr)
        return 2

    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id=f"petivity-cli-{uuid.uuid4().hex[:8]}",
        protocol=mqtt.MQTTv311,
        clean_session=True,
    )
    if username:
        client.username_pw_set(username, password)

    connected: dict[str, Any] = {"ok": False}

    def on_connect(c, userdata, flags, reason_code, properties=None):  # noqa: ANN001
        failed = getattr(reason_code, "is_failure", None)
        if failed is None:
            failed = reason_code != 0
        connected["ok"] = not failed
        if failed:
            print(f"MQTT connect failed: {reason_code}", file=sys.stderr)

    client.on_connect = on_connect
    client.connect(host, port, keepalive=30)
    client.loop_start()
    try:
        deadline = time.time() + 5
        while not connected["ok"] and time.time() < deadline:
            time.sleep(0.05)
        if not connected["ok"]:
            print("ERROR: MQTT connect failed", file=sys.stderr)
            return 1
        info = client.publish(topic, text, qos=1)
        try:
            info.wait_for_publish(timeout=10)
        except Exception as exc:  # noqa: BLE001
            print(f"ERROR: publish not acknowledged: {exc}", file=sys.stderr)
            return 1
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            print(f"ERROR: publish rc={info.rc}", file=sys.stderr)
            return 1
        print(f"published (mid={info.mid})")
        return 0
    finally:
        client.loop_stop()
        try:
            client.disconnect()
        except Exception:  # noqa: BLE001
            pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="print the MQTT topic/payload only")
    sub = ap.add_subparsers(dest="command", required=True)

    sub.add_parser("ping", help="secure-remote-function Ping")
    sub.add_parser("priming", help="secure-remote-function Priming")
    p_disp = sub.add_parser("dispense", help="secure-remote-function DispenseNow")
    p_disp.add_argument("--portion", type=int, help="portion units (1-6; each unit is 1/8 cup ≈12 g)")
    p_disp.add_argument("--cups", type=float, help="portion size in cups (0.125-0.75 in 1/8-cup steps)")
    p_sched = sub.add_parser("schedule", help="send a T=15 schedule/timezone shadow update")
    p_sched.add_argument("--file", required=True, help="JSON file: SCH mapping or full {V,TZN,SCH} body")
    p_sched.add_argument("--tz", default=None, help="optional timezone name override, e.g. UTC or America/New_York")
    sub.add_parser("request-shadow", help="T=15 empty update; asks the feeder to report its current shadow")

    args = ap.parse_args(argv)
    account = cfg("ACCOUNT_ID", "ACCOUNT_ID") or "ACCOUNT_ID"
    mid = cfg("DEVICE_MID", "YOUR_DEVICE_ID") or "YOUR_DEVICE_ID"
    topic_id = cfg("DEVICE_TOPIC_ID", f"{account}_{mid}") or f"{account}_{mid}"
    mk = cfg("DEVICE_MK", "US") or "US"

    if args.command == "ping":
        payload = wrap_ping(account, mid)
        return publish(topic_c2d(account, T_SECURE_REMOTE_FUNC, topic_id), payload, args.dry_run)
    if args.command == "priming":
        payload = wrap_priming(account, mid)
        return publish(topic_c2d(account, T_SECURE_REMOTE_FUNC, topic_id), payload, args.dry_run)
    if args.command == "dispense":
        if (args.portion is None) == (args.cups is None):
            print("ERROR: give exactly one of --portion (1-6 units of 1/8 cup) or --cups (0.125-0.75)", file=sys.stderr)
            return 2
        try:
            units = args.portion if args.portion is not None else cups_to_portion_units(args.cups)
            payload = wrap_dispense_now(account, mid, units)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        return publish(topic_c2d(account, T_SECURE_REMOTE_FUNC, topic_id), payload, args.dry_run)
    if args.command == "schedule":
        path = Path(args.file)
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(f"ERROR: cannot read schedule file {path}: {exc}", file=sys.stderr)
            return 2
        try:
            payload = build_schedule_wrapper(account, mid, mk, obj, tz=args.tz)
        except ValueError as exc:
            print(f"ERROR: invalid schedule: {exc}", file=sys.stderr)
            return 2
        if isinstance(obj, dict):
            sch = obj.get("SCH") if isinstance(obj.get("SCH"), dict) else obj
            missing = [d for d in WEEKDAYS if d not in sch]
            if missing:
                print(
                    "WARNING: schedule file has no entry for "
                    + ", ".join(missing)
                    + "; the feeder replaces the whole week, so omitted days will be cleared.",
                    file=sys.stderr,
                )
        return publish(topic_c2d(account, T_SCHEDULE_SHADOW, topic_id), payload, args.dry_run)
    if args.command == "request-shadow":
        payload = wrap_shadow_request(account, mid, mk)
        return publish(topic_c2d(account, T_SCHEDULE_SHADOW, topic_id), payload, args.dry_run)
    print(f"unknown command {args.command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
