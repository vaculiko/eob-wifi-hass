#!/usr/bin/env python3
"""Standalone probe for Elektrobock PT14 WiFi thermostat.

Used to reverse-engineer / verify the binary MQTT protocol of the PT14
outside of Home Assistant. Credentials come from a ``.env`` file in the
repo root (gitignored):

    EOB_USERNAME=your@app-login.email
    EOB_PASSWORD=your-app-password

Usage:
    uv run tools/probe_pt14.py list                 # list devices from cloud
    uv run tools/probe_pt14.py read [--device ID]   # multi-read, dump responses
    uv run tools/probe_pt14.py read --set-temp 21.5 # after read: temp write test
    uv run tools/probe_pt14.py read --relay on      # after read: relay write test

Run `read` from the same network as the thermostat, then check the device
display to see whether a write actually took effect.
"""
# /// script
# requires-python = ">=3.11"
# dependencies = ["paho-mqtt>=2.1.0", "requests>=2.31"]
# ///

from __future__ import annotations

import argparse
import json
import os
import random
import string
import sys
import time
from pathlib import Path

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent

BASE_SERVER_URL = "https://data.elektrobock.cz"
API_LOGIN = "/api/Auth/login"
API_DEVICES_WITH_FCM = "/api/UsersDevices/withFcmData"

MQTT_BROKER_HOST = "mqtt.elbock.cz"
MQTT_BROKER_PORT = 8081
MQTT_BROKER_WS_PATH = "/wss"

DEVICE_TYPE_PT14 = 14
DEVICE_TYPE_PT14_WIF_ONLY = 20

TOPIC_BASE = {8: "TSWIFI", 14: "PTWIFI", 20: "PTWIFI", 7: "U2WIFI"}

MULTI_READ_FIELDS = [0x01, 0x02, 0x03, 0x06, 0x07, 0x05, 0x09, 0x0B, 0x0C]

CLIENT_ID_CHARS = string.ascii_letters + string.digits


def load_env() -> tuple[str, str]:
    env_path = REPO_ROOT / ".env"
    values: dict[str, str] = {}
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            values[key.strip()] = val.strip().strip('"').strip("'")
    username = values.get("EOB_USERNAME") or os.environ.get("EOB_USERNAME")
    password = values.get("EOB_PASSWORD") or os.environ.get("EOB_PASSWORD")
    if not username or not password:
        sys.exit(
            f"Missing credentials. Create {env_path} with:\n"
            "EOB_USERNAME=your@app-login.email\n"
            "EOB_PASSWORD=your-app-password"
        )
    return username, password


def api_login(username: str, password: str) -> tuple[str, int]:
    resp = requests.post(
        BASE_SERVER_URL + API_LOGIN,
        json={"userName": username, "password": password},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["authToken"], data["id"]


def fetch_devices(token: str, user_id: int) -> list[dict]:
    resp = requests.get(
        BASE_SERVER_URL + API_DEVICES_WITH_FCM,
        headers={"Authorization": f"Bearer {token}"},
        params={"userId": str(user_id)},
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json() or []


def cmd_list(username: str, password: str) -> list[dict]:
    token, user_id = api_login(username, password)
    devices = fetch_devices(token, user_id)
    print(f"Found {len(devices)} devices:\n")
    for d in devices:
        mqtt_pass = d.get("mqttPass") or ""
        masked = (mqtt_pass[:2] + "***") if mqtt_pass else "<missing>"
        print(
            f"  deviceId={d.get('deviceId')}  name={d.get('name')!r}  "
            f"type={d.get('deviceType')}  variant={d.get('deviceVariant')}  "
            f"uid={d.get('uniqueIdentifier')}  mqttPass={masked}"
        )
        for key in ("thermData", "thermSettings", "deviceData"):
            val = d.get(key)
            if val:
                print(f"    {key}: {json.dumps(val, ensure_ascii=False)}")
        print()
    return devices


def pick_device(devices: list[dict], device_id: int | None) -> dict:
    if device_id is not None:
        for d in devices:
            if d.get("deviceId") == device_id:
                return d
        sys.exit(f"deviceId {device_id} not found")
    candidates = [d for d in devices if d.get("deviceType") in (DEVICE_TYPE_PT14, DEVICE_TYPE_PT14_WIF_ONLY)]
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        sys.exit("No PT14 device found; use --device ID (see `list` output)")
    sys.exit(
        "Multiple PT14 devices found: "
        + ", ".join(str(d["deviceId"]) for d in candidates)
        + " — use --device ID"
    )


def build_message(t1: int, t2: int, payload: bytes, msg_id: int | None = None) -> bytes:
    if msg_id is None:
        msg_id = random.randint(0, 63999)
    return bytes([t1, t2]) + msg_id.to_bytes(2, "big") + len(payload).to_bytes(2, "big") + payload


def topic_base(device: dict) -> str:
    base = TOPIC_BASE.get(device.get("deviceType"))
    if not base:
        sys.exit(f"No MQTT topic base for deviceType {device.get('deviceType')}")
    return base


def cmd_read(device: dict, set_temp: float | None, relay: str | None, listen: float) -> None:
    import paho.mqtt.client as mqtt

    uid = str(device["uniqueIdentifier"]).zfill(6)
    base = topic_base(device)
    username = f"{base}_{uid}"
    sub_topic = f"{base}/O/{uid}"
    pub_topic = f"{base}/I/{uid}"

    received: list[bytes] = []
    responses_by_msg_id: dict[int, bytes] = {}

    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION1,
        client_id="HA_" + "".join(random.choice(CLIENT_ID_CHARS) for _ in range(18)),
        transport="websockets",
    )
    client.ws_set_options(path=MQTT_BROKER_WS_PATH)
    client.username_pw_set(username, device["mqttPass"])

    def on_connect(_c, _u, _f, rc, _p=None):
        print(f"[MQTT] connected rc={rc}, subscribing {sub_topic}")
        client.subscribe(sub_topic)

    def on_message(_c, _u, msg):
        data = bytes(msg.payload)
        received.append(data)
        if len(data) >= 4:
            responses_by_msg_id[(data[2] << 8) | data[3]] = data
        t1, t2 = (data[0], data[1]) if len(data) >= 2 else (0, 0)
        print(f"[RECV] type=0x{t1:02X}{t2:02X} len={len(data)} payload={data.hex()}")

    client.on_connect = on_connect
    client.on_message = on_message
    client.tls_set()
    client.connect_async(MQTT_BROKER_HOST, MQTT_BROKER_PORT, 60)
    client.loop_start()

    for _ in range(50):
        if client.is_connected():
            break
        time.sleep(0.1)
    if not client.is_connected():
        sys.exit("MQTT connection failed (check credentials / network)")

    print(f"\n[SEND] multi-read (0x10 0x0A) fields {[hex(f) for f in MULTI_READ_FIELDS]}")
    payload = b"".join(bytes([0x20, f, 0x00, 0x00]) for f in MULTI_READ_FIELDS)
    client.publish(pub_topic, build_message(0x10, 0x0A, payload))
    time.sleep(listen)

    if set_temp is not None:
        temp_int = max(0, min(78, int(round(set_temp * 2))))
        print(f"\n[SEND] temp write (0x10 0x0B): {set_temp} C -> payload={bytes([temp_int, 0]).hex()}")
        client.publish(pub_topic, build_message(0x10, 0x0B, bytes([temp_int, 0])))
        time.sleep(listen)

    if relay in ("on", "off"):
        val = 1 if relay == "on" else 0
        print(f"\n[SEND] relay write (0x10 0x02): {relay} -> payload={bytes([val]).hex()}")
        client.publish(pub_topic, build_message(0x10, 0x02, bytes([val])))
        time.sleep(listen)

    print(f"\n=== {len(received)} messages received ===")
    client.loop_stop()
    client.disconnect()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="list devices from the EOB cloud")

    p_read = sub.add_parser("read", help="connect MQTT, multi-read, dump responses")
    p_read.add_argument("--device", type=int, default=None, help="deviceId (default: the only PT14)")
    p_read.add_argument("--listen", type=float, default=6.0, help="seconds to listen after each send")
    p_read.add_argument("--set-temp", type=float, default=None, help="test a temperature write")
    p_read.add_argument("--relay", choices=["on", "off"], default=None, help="test a relay write")

    args = parser.parse_args()
    username, password = load_env()

    if args.cmd == "list":
        cmd_list(username, password)
        return

    token, user_id = api_login(username, password)
    devices = fetch_devices(token, user_id)
    device = pick_device(devices, args.device)
    print(f"Probing device: {device.get('name')} (deviceId={device.get('deviceId')}, "
          f"type={device.get('deviceType')}, variant={device.get('deviceVariant')})\n")
    cmd_read(device, args.set_temp, args.relay, args.listen)


if __name__ == "__main__":
    main()
