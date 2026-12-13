"""PT14 WiFi binary protocol (base64 transport), independent of Home Assistant.

Reverse-engineered from the official eobwifi.elektrobock.cz web app and
verified against a real PT14-P WiFi (deviceType 14, fw 17.05). See
docs/PT14_PROTOCOL.md for the full reference.

Key facts:
- PT14 is the only EOB device type whose MQTT payload is Base64-encoded
  ASCII. TS11/U2 use raw binary.
- Frame: type1, type2, len_hi|0x08, len_lo, msgId_hi, msgId_lo, payload
  (len includes the 2 msgId bytes; bit 3 of len_hi flags msgId presence).
- Chained read-all: outer (0x7F, 0xFF) with normal framing; payload is the
  concatenation of inner 4-byte-header frames [t1, t2, 0x00, len, payload].
- Chained response: outer (0xFF, 0xFF), header ff ff 40 xx when the chained
  request carried no msgId, or ff ff 48 xx <msgId> when it did (bit 3 of
  len_hi flags msgId presence, as on normal frames); inner response frames
  are [t1, t2, 0x40, len, payload...].
- Error frames: (0x37, 0xDD) wrong data (payload echoes rejected request
  type bytes), (0x37, 0xDE) wrong password, (0x37, 0xDC) ok.
"""

from __future__ import annotations

import base64

HEADER_LEN = 6
INNER_HEADER_LEN = 4

CHAIN_REQUEST_TYPE = (0x7F, 0xFF)
CHAIN_RESPONSE_TYPE = (0xFF, 0xFF)

MSG_TYPE_READ_STATE = (0x80, 0x02)
MSG_TYPE_READ_HW = (0x80, 0x03)
MSG_TYPE_STATUS_WRITE = (0x00, 0x02)

ERROR_WRONG_DATA = (0x37, 0xDD)
ERROR_WRONG_PASSWORD = (0x37, 0xDE)
ACK_OK = (0x37, 0xDC)

# Requests rejected by firmware < 17.17 (seen on a fw 17.05 device)
FW_1717_ONLY = {
    (0xD0, 0x52),  # freeze protection read
    (0xCC, 0x54),  # keyboard lock allowed temp read
}

# Chained read-all subset that works on all known firmware generations
READ_ALL_INNER = [
    (0xC8, 0x53, b""),  # hysteresis
    (0xCC, 0x45, b""),  # auto summer/winter time change
    (0xC8, 0x4D, b""),  # min minutes start count
    (0xD0, 0x5A, b""),  # PZ mode
    (0xD4, 0x31, b""),  # moon (eco) temp
    (0xD4, 0x33, b""),  # party temp
    (0xD4, 0x32, b""),  # sun (comfort) temp
    (0xCB, 0x54, b""),  # keyboard lock allowed temp (old fw)
    (0x80, 0x03, b""),  # hardware id / fw version
    (0x80, 0x02, b""),  # full state
    (0xD7, 0x54, b""),  # window temp
    (0x80, 0x05, b""),  # NTP / time settings
    (0x00, 0x22, b"\x00"),  # operating hours
    (0x80, 0x0D, b"\x01"),  # weekly program, index 1
]

PROGRAM_MODES = {0: "moon", 1: "sun", 2: "party", 0x80: "notUsed"}

DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def build_frame(t1: int, t2: int, payload: bytes, msg_id: int, chained: bool = False) -> bytes:
    """Build one protocol frame. `chained=True` builds an inner chain member."""
    if chained:
        return bytes([t1, t2, (len(payload) >> 8) & 0xF7, len(payload) & 0xFF]) + payload
    total = len(payload) + 2  # msgId counts into len
    return (
        bytes([t1, t2, (total >> 8) | 0x08, total & 0xFF])
        + msg_id.to_bytes(2, "big")
        + payload
    )


def encode_b64(frame: bytes) -> bytes:
    """Encode a frame for the MQTT wire (PT14 only)."""
    return base64.b64encode(frame)


def decode_b64(raw: bytes) -> bytes | None:
    """Decode a received MQTT payload; returns None if it is not base64."""
    try:
        return base64.b64decode(bytes(raw), validate=True)
    except Exception:
        return None


def build_state_read(msg_id: int) -> bytes:
    return build_frame(*MSG_TYPE_READ_STATE, b"", msg_id)


def build_hw_read(msg_id: int) -> bytes:
    return build_frame(*MSG_TYPE_READ_HW, b"", msg_id)


def build_status_write(output_index: int, mode_byte: int, desired_temp_half: int | None, msg_id: int) -> bytes:
    """(0x00,0x02) status write. desired_temp_half = temperature × 2, or the
    38 sentinel with mode bit 0x04 for 'permanently off'."""
    payload = bytearray(3)
    payload[0] = output_index
    payload[1] = mode_byte
    if desired_temp_half is not None:
        payload[2] = max(0, min(78, desired_temp_half))
    return build_frame(*MSG_TYPE_STATUS_WRITE, bytes(payload), msg_id)


def build_read_all(msg_id: int) -> bytes:
    inner = b"".join(build_frame(t1, t2, p, 0, chained=True) for t1, t2, p in READ_ALL_INNER)
    return build_frame(*CHAIN_REQUEST_TYPE, inner, msg_id)


def _bit(byte: int, n: int) -> bool:
    return bool(byte & (1 << n))


def decode_state(payload: bytes) -> dict:
    """Decode the 10-byte (0x80,0x02) state payload."""
    if len(payload) < 10:
        return {}
    actual = payload[0] + (payload[2] & 0x07) / 10.0
    if _bit(payload[4], 7):
        actual = -actual
    return {
        "actualTemp": actual,
        "desiredTemp": payload[5] / 2.0,
        "selectedProgram": payload[3],
        "isAuto": _bit(payload[4], 0),
        "isHolidayActivated": _bit(payload[4], 1),
        "isWirelessVersion": _bit(payload[4], 3),
        "isLowBattery": _bit(payload[6], 0),
        "isCommunicationError": _bit(payload[6], 1),
        "isOffMode": _bit(payload[6], 2),
        "isFreezeProtection": _bit(payload[6], 3),
        "isOutputOn": _bit(payload[6], 6),
        "isTempMeasureError": _bit(payload[6], 7),
        "isHolidayPlanActivated": _bit(payload[7], 0),
        "isSummerMode": _bit(payload[7], 1),
        "isEarlyStart": _bit(payload[7], 2),
        "isGeofenceUsed": _bit(payload[7], 5),
        "isGeofenceActivated": _bit(payload[7], 6),
        "isTemporaryAuto": _bit(payload[7], 7),
        "isTimeManagedByNtp": _bit(payload[9], 0),
        "isKeyboardLocked": _bit(payload[9], 1),
        "isWindowMode": _bit(payload[9], 2),
    }


def decode_hardware(payload: bytes) -> dict:
    """Decode the 5-byte (0x80,0x03) hw id payload."""
    if len(payload) < 5:
        return {}
    # app format: hex(b0) + "." + hex(b1) zero-padded
    fw = f"{payload[0]:x}.{payload[1]:02x}"
    return {
        "fwVersion": fw,
        "fwMajorMinor": (payload[0], payload[1]),
        "deviceType": payload[2],
    }


def decode_program(payload: bytes) -> dict:
    """Decode the 102-byte (0x80,0x0D) weekly program payload.

    Layout: [programIndex] + 7 days x 6 slots x (timeByte, modeByte) +
    name string from offset 86. timeByte: hours = b//8, minutes = (b%8)*10.
    modeByte: 0=moon(eco) 1=sun(comfort) 2=party 0x80=slot unused.
    """
    if len(payload) < 86:
        return {}
    out: dict = {"programIndex": payload[0], "programList": []}
    off = 1
    for day in DAY_NAMES:
        slots = []
        for _ in range(6):
            tb, mb = payload[off], payload[off + 1]
            off += 2
            if mb != 0x80:
                slots.append(
                    {"time": f"{tb // 8:02d}:{(tb % 8) * 10:02d}", "mode": PROGRAM_MODES.get(mb, mb)}
                )
        out["programList"].append({"day": day, "slots": slots})
    name = payload[86:].decode("ascii", "replace").rstrip("\x00 ")
    # the device stores the program index as a raw byte in the name
    # (e.g. "Program \x01" for program 1); render it as a digit
    if name and not name[-1].isprintable():
        name = name[:-1] + str(ord(name[-1])) if 0 < ord(name[-1]) < 10 else name[:-1]
    out["programName"] = name.strip() or f"Program {out['programIndex']}"
    return out


def _decode_inner(t1: int, t2: int, body: bytes) -> dict:
    """Decode one response given type bytes and its payload body."""
    key = (t1, t2)
    if key == MSG_TYPE_READ_STATE:
        return {"type": "state", **decode_state(body)}
    if key == MSG_TYPE_READ_HW:
        return {"type": "hardware", **decode_hardware(body)}
    if key == (0xC8, 0x53):
        return {"type": "hysteresis", "value": body[0] / 10.0} if body else {"type": "hysteresis"}
    if key == (0xC8, 0x4D):
        return {"type": "minMinutesStartCount", "value": body[0]} if body else {"type": "minMinutesStartCount"}
    if key == (0xD4, 0x31):
        return {"type": "moonTemp", "value": body[0] / 2.0} if body else {"type": "moonTemp"}
    if key == (0xD4, 0x32):
        return {"type": "sunTemp", "value": body[0] / 2.0} if body else {"type": "sunTemp"}
    if key == (0xD4, 0x33):
        return {"type": "partyTemp", "value": body[0] / 2.0} if body else {"type": "partyTemp"}
    if key in ((0xCB, 0x54), (0xCC, 0x54)):
        return {"type": "keyboardLockTemp", "value": (body[0] & 0x3F) / 2.0} if body else {"type": "keyboardLockTemp"}
    if key == (0xCC, 0x45):
        return {"type": "autoDst", "value": body[0] == 65} if body else {"type": "autoDst"}
    if key == (0xD0, 0x5A):
        return {"type": "pzMode", "value": body[0]} if body else {"type": "pzMode"}
    if key == (0xD7, 0x54):
        return {"type": "windowTemp", "value": body[0] / 10.0} if body else {"type": "windowTemp"}
    if key == (0x80, 0x22):
        return {"type": "operatingHours", "value": 100 * body[0] + body[1]} if len(body) >= 2 else {"type": "operatingHours"}
    if key == (0x80, 0x0D):
        return {"type": "program", **decode_program(body)}
    if key == (0x80, 0x05):
        return {"type": "ntpSettings", "raw": body.hex()}
    if key == ERROR_WRONG_DATA:
        rejected = f"0x{body[0]:02X},0x{body[1]:02X}" if len(body) >= 2 else "?"
        return {"type": "errorWrongData", "rejectedRequest": rejected}
    if key == ERROR_WRONG_PASSWORD:
        return {"type": "errorWrongPassword"}
    if key == ACK_OK:
        return {"type": "ack"}
    return {"type": f"unknown_0x{t1:02X}0x{t2:02X}", "raw": body.hex()}


def parse_message(data: bytes) -> list[dict]:
    """Parse a decoded (base64-stripped) device frame into response dicts."""
    if len(data) < HEADER_LEN:
        return []
    t1, t2 = data[0], data[1]
    if (t1, t2) == CHAIN_RESPONSE_TYPE:
        out = []
        # len_hi bit 3 flags msgId presence: the device echoes the msgId of a
        # chained request that carried one (0x48xx), a chained read sent
        # without msgId yields 0x40xx.
        start = HEADER_LEN if (data[2] & 0x08) else 4
        payload = data[start:]
        off = 0
        while off + INNER_HEADER_LEN <= len(payload):
            inner_len = payload[off + 3]
            body = payload[off + INNER_HEADER_LEN : off + INNER_HEADER_LEN + inner_len]
            out.append(_decode_inner(payload[off], payload[off + 1], body))
            off += INNER_HEADER_LEN + inner_len
        return out
    # single response: header is 6 bytes (type, len, msgId)
    return [_decode_inner(t1, t2, data[HEADER_LEN:])]


def merge_responses(responses: list[dict], into: dict) -> dict:
    """Fold decoded responses into a flat device-state dict (in place)."""
    for r in responses:
        rtype = r.get("type")
        if rtype == "state":
            into.update({k: v for k, v in r.items() if k != "type"})
        elif rtype in ("hysteresis", "minMinutesStartCount", "moonTemp", "sunTemp",
                       "partyTemp", "keyboardLockTemp", "pzMode", "windowTemp",
                       "operatingHours"):
            into[rtype] = r.get("value")
        elif rtype == "autoDst":
            into["autoDst"] = r.get("value")
        elif rtype == "hardware":
            into["fwVersion"] = r.get("fwVersion")
            into["hwDeviceType"] = r.get("deviceType")
        elif rtype == "program":
            into["programIndex"] = r.get("programIndex")
            into["programName"] = r.get("programName")
            into["programList"] = r.get("programList")
    return into
