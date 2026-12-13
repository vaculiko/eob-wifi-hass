#!/usr/bin/env python3
"""Standalone probe for Elektrobock PT14 WiFi thermostat (base64 protocol).

Reverse-engineered from the official eobwifi.elektrobock.cz web app:

- Only PT14 (deviceType 14) uses Base64-encoded binary MQTT payloads;
  TS11/U2 use raw binary.
- Frame: [type1, type2, len_hi|0x08, len_lo, msgId_hi, msgId_lo, payload]
  (len includes the 2 msgId bytes; bit 3 of len_hi flags msgId presence).
- Chained read-all: outer type (0x7F,0xFF), payload = concatenation of
  inner 4-byte-header frames [t1, t2, len_hi, len_lo, payload].
- Response type1 = request type1 | 0x80 (same for both fw generations).

Credentials come from a ``.env`` file in the repo root (gitignored):

    EOB_USERNAME=your@app-login.email
    EOB_PASSWORD=your-app-password

Usage:
    uv run tools/probe_pt14.py list            # list devices from cloud
    uv run tools/probe_pt14.py state           # read state (0x80,0x02)
    uv run tools/probe_pt14.py readall         # chained read-all, dump all
    uv run tools/probe_pt14.py state --set-temp 21.5
    uv run tools/probe_pt14.py state --off     # permanent off mode
    uv run tools/probe_pt14.py state --on      # leave off mode
"""
# /// script
# requires-python = ">=3.11"
# dependencies = ["paho-mqtt>=2.1.0", "requests>=2.31"]
# ///

from __future__ import annotations

import argparse
import base64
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

# Chained outer types
CHAIN_TYPE = (0x7F, 0xFF)
# Inner read requests used by the app's getReadAllMessages()
READ_ALL_INNER = [
    (0xC8, 0x53, b""),  # hysteresis
    (0xD0, 0x52, b""),  # freeze protection (fw >= 17.17)
    (0xCC, 0x45, b""),  # auto summer/winter change
    (0xC8, 0x4D, b""),  # min minutes start count
    (0xD0, 0x5A, b""),  # PZ mode
    (0xD4, 0x31, b""),  # moon (eco) temp
    (0xCC, 0x54, b""),  # keyboard lock allowed temp (fw >= 17.17)
    (0xD4, 0x33, b""),  # party temp
    (0xD4, 0x32, b""),  # sun (comfort) temp
    (0xCB, 0x54, b""),  # keyboard lock allowed temp (old fw)
    (0x80, 0x03, b""),  # hardware id / fw version
    (0x80, 0x02, b""),  # state
    (0xD7, 0x54, b""),  # window temp
    (0x80, 0x05, b""),  # NTP / time settings
    (0x00, 0x22, b"\x00"),  # operating hours
    (0x80, 0x0D, b"\x01"),  # weekly program, index 1
]

CLIENT_ID_CHARS = string.ascii_letters + string.digits
HEADER_LEN = 6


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


def cmd_list(username: str, password: str) -> None:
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
        for key in ("thermData", "thermSettings", "deviceData", "constants"):
            val = d.get(key)
            if val:
                print(f"    {key}: {json.dumps(val, ensure_ascii=False)}")
        print()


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


# ---------------------------------------------------------------- protocol


def build_frame(t1: int, t2: int, payload: bytes, msg_id: int, chained: bool = False) -> bytes:
    if chained:
        # inner frame: no msgId, len = payload length, bit3 clear
        return bytes([t1, t2, (len(payload) >> 8) & 0xF7, len(payload) & 0xFF]) + payload
    total = len(payload) + 2  # msgId counts into len
    return (
        bytes([t1, t2, (total >> 8) | 0x08, total & 0xFF])
        + msg_id.to_bytes(2, "big")
        + payload
    )


def decode_state(payload: bytes) -> dict:
    def bit(byte: int, n: int) -> bool:
        return bool(byte & (1 << n))

    if len(payload) < 10:
        return {"raw": payload.hex()}
    return {
        "actualTemp_int": payload[0],
        "byte1": payload[1],
        "actualTemp_frac_0_9": payload[2] & 0x07,
        "selectedProgram": payload[3],
        "flags4": {
            "isAutoMode": bit(payload[4], 0),
            "isHolidayActivated": bit(payload[4], 1),
            "isWirelessVersion": bit(payload[4], 3),
            "negativeTemp": bit(payload[4], 7),
        },
        "desiredTemp": payload[5] / 2,
        "flags6": {
            "isLowBattery": bit(payload[6], 0),
            "isCommunicationError": bit(payload[6], 1),
            "isOffMode": bit(payload[6], 2),
            "isFreezeProtection": bit(payload[6], 3),
            "isOutputOn": bit(payload[6], 6),
            "isTempMeasureError": bit(payload[6], 7),
        },
        "flags7": {
            "isHolidayPlanActivated": bit(payload[7], 0),
            "isSummerMode": bit(payload[7], 1),
            "isEarlyStart": bit(payload[7], 2),
            "isGeofenceUsed": bit(payload[7], 5),
            "isGeofenceActivated": bit(payload[7], 6),
            "isTemporaryAuto": bit(payload[7], 7),
        },
        "byte8": payload[8],
        "flags9": {
            "isTimeManagedByNtp": bit(payload[9], 0),
            "isKeyboardLocked": bit(payload[9], 1),
            "isWindowMode": bit(payload[9], 2),
        },
        "raw": payload.hex(),
    }


PROGRAM_MODES = {0: "moon(eco)", 1: "sun(comfort)", 2: "party", 0x80: "notUsed"}


def decode_program(payload: bytes) -> dict:
    """102-byte weekly program: [index] + 7 days x 6 slots x (time,mode) + name.

    time byte: hours = b // 8, minutes = (b % 8) * 10.
    mode byte: 0=moon(eco) 1=sun(comfort) 2=party 0x80=slot unused.
    """
    days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    out = {"programIndex": payload[0], "days": {}}
    off = 1
    for day in days:
        slots = []
        for _ in range(6):
            tb, mb = payload[off], payload[off + 1]
            off += 2
            if mb != 0x80:
                slots.append({"time": f"{tb // 8:02d}:{(tb % 8) * 10:02d}", "mode": PROGRAM_MODES.get(mb, mb)})
        out["days"][day] = slots
    out["name"] = payload[86:].decode("ascii", "replace").rstrip("\x00 ")
    return out


def decode_hardware(payload: bytes) -> dict:
    if len(payload) < 5:
        return {"raw": payload.hex()}
    # app: s[0].toString(16) + "." + s[1].toString(16).padStart(2, "0")
    fw_major, fw_minor = payload[0], payload[1]
    return {
        "fwVersion": f"{fw_major:x}.{fw_minor:02x}",
        "supportsFw1717Requests": (fw_major, fw_minor) >= (17, 17),
        "deviceType": payload[2],
        "raw": payload.hex(),
    }


def decode_response(t1: int, t2: int, payload: bytes) -> dict:
    key = (t1, t2)
    if key == (0x80, 0x02):
        return {"type": "state", **decode_state(payload)}
    if key == (0x80, 0x03):
        return {"type": "hardware", **decode_hardware(payload)}
    if key == (0x80, 0x0D):
        return {"type": "weekly_program", **decode_program(payload)}
    if key == (0xC8, 0x53):
        return {"type": "hysteresis", "value": payload[0] / 10 if payload else None, "raw": payload.hex()}
    if key == (0xD4, 0x31):
        return {"type": "moon_eco_temp", "value": payload[0] / 2 if payload else None, "raw": payload.hex()}
    if key == (0xD4, 0x32):
        return {"type": "sun_comfort_temp", "value": payload[0] / 2 if payload else None, "raw": payload.hex()}
    if key == (0xD4, 0x33):
        return {"type": "party_temp", "value": payload[0] / 2 if payload else None, "raw": payload.hex()}
    if key == (0xC8, 0x4D):
        return {"type": "min_minutes_start_count", "value": payload[0] if payload else None, "raw": payload.hex()}
    if key == (0xD0, 0x5A):
        return {"type": "pz_mode", "value": payload[0] if payload else None, "raw": payload.hex()}
    if key == (0xCC, 0x45):
        return {"type": "auto_dst", "value": payload[0] == 65 if payload else None, "raw": payload.hex()}
    if key == (0xD0, 0x52):
        if payload and payload[0] == 200:
            return {"type": "freeze_protection", "value": "disabled", "raw": payload.hex()}
        return {"type": "freeze_protection", "value": (payload[0] - 100) / 10 if payload else None, "raw": payload.hex()}
    if key == (0xD7, 0x54):
        return {"type": "window_temp", "value": payload[0] / 10 if payload else None, "raw": payload.hex()}
    if key == (0xCC, 0x54) or key == (0xCB, 0x54):
        return {"type": "keyboard_lock_allowed_temp", "value": (payload[0] & 0x3F) / 2 if payload else None, "raw": payload.hex()}
    if key == (0x80, 0x22):
        return {"type": "operating_hours", "hours": 100 * payload[0] + payload[1] if len(payload) >= 2 else None, "raw": payload.hex()}
    if key == (0x80, 0x05):
        return {"type": "ntp_time_settings", "raw": payload.hex()}
    if key == (0x37, 0xDC):
        return {"type": "ack_ok", "raw": payload.hex()}
    if key == (0x37, 0xDD):
        # payload echoes the rejected request's type bytes
        rejected = f"0x{payload[0]:02X},0x{payload[1]:02X}" if len(payload) >= 2 else "?"
        return {"type": "ERROR_wrong_data", "rejectedRequest": rejected, "raw": payload.hex()}
    if key == (0x37, 0xDE):
        return {"type": "ERROR_wrong_password", "raw": payload.hex()}
    return {"type": f"unknown_0x{t1:02X}0x{t2:02X}", "raw": payload.hex()}


def parse_device_message(data: bytes) -> list[dict]:
    """Parse a decoded device frame; returns list of decoded responses."""
    if len(data) < HEADER_LEN:
        return [{"type": "too_short", "raw": data.hex()}]
    t1, t2 = data[0], data[1]
    out = []
    if (t1, t2) == (0xFF, 0xFF):
        # chained response: inner 4-byte-header frames; msgId echoed when the
        # request had one (len_hi bit 3 set -> 6-byte header)
        start = HEADER_LEN if (data[2] & 0x08) else 4
        payload = data[start:]
        off = 0
        while off + 4 <= len(payload):
            inner_len = payload[off + 3]  # low byte; high byte ignored (<256)
            inner = payload[off : off + 4 + inner_len]
            out.append(decode_response(inner[0], inner[1], inner[4:]))
            off += 4 + inner_len
        return out
    out.append(decode_response(t1, t2, data[HEADER_LEN:]))
    return out


class Pt14Session:
    def __init__(self, device: dict):
        import paho.mqtt.client as mqtt

        self.device = device
        uid = str(device["uniqueIdentifier"]).zfill(6)
        base = TOPIC_BASE[device["deviceType"]]
        self.sub_topic = f"{base}/O/{uid}"
        self.pub_topic = f"{base}/I/{uid}"
        self.msg_id = random.randint(0, 32000)
        self.received: list[dict] = []
        self.raw_received: list[bytes] = []

        self.client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION1,
            client_id="HA_" + "".join(random.choice(CLIENT_ID_CHARS) for _ in range(18)),
            transport="websockets",
        )
        self.client.ws_set_options(path=MQTT_BROKER_WS_PATH)
        self.client.username_pw_set(base + "_" + uid, device["mqttPass"])
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message

    def _on_connect(self, _c, _u, _f, rc, _p=None):
        print(f"[MQTT] connected rc={rc}, subscribing {self.sub_topic}")
        self.client.subscribe(self.sub_topic)

    def _on_message(self, _c, _u, msg):
        raw = bytes(msg.payload)
        self.raw_received.append(raw)
        print(f"[RECV] ascii={raw!r}")
        try:
            data = base64.b64decode(raw)
        except Exception:
            print("[RECV] not base64, dumping raw")
            data = raw
        print(f"[RECV] decoded={data.hex()}")
        for parsed in parse_device_message(data):
            print(f"[RECV] -> {json.dumps(parsed)}")
            self.received.append(parsed)

    def connect(self, timeout: float = 5.0):
        self.client.tls_set()
        self.client.connect_async(MQTT_BROKER_HOST, MQTT_BROKER_PORT, 60)
        self.client.loop_start()
        deadline = time.time() + timeout
        while time.time() < deadline and not self.client.is_connected():
            time.sleep(0.1)
        if not self.client.is_connected():
            sys.exit("MQTT connection failed (check credentials / network)")

    def send(self, t1: int, t2: int, payload: bytes = b"", chained: bool = False):
        self.msg_id = (self.msg_id + 1) % 64000
        frame = build_frame(t1, t2, payload, self.msg_id, chained)
        b64 = base64.b64encode(frame)
        print(f"[SEND] t1=0x{t1:02X} t2=0x{t2:02X} payload={payload.hex() or '-'} frame={frame.hex()} b64={b64!r}")
        self.client.publish(self.pub_topic, b64)

    def wait(self, seconds: float) -> list[dict]:
        time.sleep(seconds)
        return self.received

    def close(self):
        self.client.loop_stop()
        self.client.disconnect()


def cmd_read(device: dict, action: str, set_temp: float | None, listen: float) -> None:
    session = Pt14Session(device)
    session.connect()

    if action == "state":
        session.send(0x80, 0x02)
    elif action == "readall":
        # outer read-all is a normal (non-chained) frame with msgId whose
        # payload is the concatenation of inner 4-byte-header read frames
        inner = b"".join(build_frame(t1, t2, p, 0, chained=True) for t1, t2, p in READ_ALL_INNER)
        session.send(CHAIN_TYPE[0], CHAIN_TYPE[1], inner)

    session.wait(listen)

    # NOTE: writes below are opt-in only (--set-temp/--off/--on); the current
    # phase is read-only, so they are not exercised by default.
    if set_temp is not None:
        temp_int = max(6, min(78, int(round(set_temp * 2))))
        # status write (0x00,0x02): [outputIndex=1, modeByte, desiredTemp*2]
        session.send(0x00, 0x02, bytes([1, 0, temp_int]))
        session.wait(listen)

    if "--off" in sys.argv:
        session.send(0x00, 0x02, bytes([1, 0x04, 38]))  # ignoreDesired bit + 38 sentinel
        session.wait(listen)
    if "--on" in sys.argv:
        session.send(0x00, 0x02, bytes([1, 0x00, 42]))  # manu mode, 21.0 C
        session.wait(listen)

    print(f"\n=== {len(session.received)} parsed responses ===")
    session.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="list devices from the EOB cloud")

    p_state = sub.add_parser("state", help="send state read (0x80,0x02) and decode")
    p_all = sub.add_parser("readall", help="chained read-all (0x7F,0xFF), decode everything")
    for p in (p_state, p_all):
        p.add_argument("--device", type=int, default=None, help="deviceId (default: the only PT14)")
        p.add_argument("--listen", type=float, default=6.0, help="seconds to listen after each send")
        p.add_argument("--set-temp", type=float, default=None, help="after read: test status write with this temp")
        p.add_argument("--off", action="store_true", help="after read: test permanent-off write")
        p.add_argument("--on", action="store_true", help="after read: test on (manu 21C) write")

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
    cmd_read(device, args.cmd, args.set_temp, args.listen)


if __name__ == "__main__":
    main()
