"""Standalone tests for pt14_protocol using frames captured from a real
PT14-P WiFi (deviceType 14, fw 17.05) on 2026-12-13.

Run: python3 tests/test_pt14_protocol.py
(no pytest dependency, plain asserts)
"""
from __future__ import annotations

import base64
import importlib.util
import sys
from pathlib import Path

_mod_path = Path(__file__).resolve().parent.parent / "custom_components" / "eob_wifi" / "pt14_protocol.py"
_spec = importlib.util.spec_from_file_location("pt14_protocol", _mod_path)
pt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pt)


def test_roundtrip_frame() -> None:
    frame = pt.build_frame(0x80, 0x02, b"", 0x13C4)
    assert frame == bytes.fromhex("8002080213c4"), frame.hex()
    wire = pt.encode_b64(frame)
    assert wire == b"gAIIAhPE", wire  # exact bytes observed on the wire
    decoded = pt.decode_b64(wire)
    assert decoded == frame


def test_frame_len_flag() -> None:
    frame = pt.build_frame(0x00, 0x02, bytes([1, 0, 52]), 1)
    # len = payload(3) + 2(msgId) = 5, bit3 of len_hi set
    assert frame[2] == 0x08 and frame[3] == 0x05
    assert frame[4:6] == b"\x00\x01"


def test_chained_request_matches_app() -> None:
    frame = pt.build_read_all(0x1234)
    assert frame[0] == 0x7F and frame[1] == 0xFF
    assert frame[2] & 0x08, "outer chained request must carry the msgId flag"
    # first inner frame: hysteresis read (0xC8,0x53), empty payload
    assert frame[6:10] == bytes.fromhex("c8530000")


def test_state_payload() -> None:
    # captured: 22.7 C actual, 26.0 C desired, auto, output on, NTP
    st = pt.decode_state(bytes.fromhex("16000701013440200009"))
    assert st["actualTemp"] == 22.7
    assert st["desiredTemp"] == 26.0
    assert st["isAuto"] is True
    assert st["isOutputOn"] is True
    assert st["isOffMode"] is False
    assert st["isTimeManagedByNtp"] is True
    assert st["isWindowMode"] is False
    assert st["selectedProgram"] == 1
    # negative temp flag (bit 7 of byte 4)
    neg = pt.decode_state(bytes.fromhex("16000701813440200009"))
    assert neg["actualTemp"] == -22.7


def test_hardware_payload() -> None:
    hw = pt.decode_hardware(bytes.fromhex("11050ea000"))
    assert hw["fwVersion"] == "11.05"  # app-style hex string
    assert hw["fwMajorMinor"] == (17, 5)  # decimal interpretation
    assert hw["deviceType"] == 14


def test_program_payload() -> None:
    raw = bytes.fromhex(
        "012b0140009002b000bd80bd802b0140009002b000bd80bd802b0140009002b000bd80"
        "bd802b0140009002b000bd80bd802b0140009002b000bd80bd802b014000bd80bd80bd"
        "80bd802b0140009002b000bd80bd800350726f6772616d203120202020202020"
    )
    prog = pt.decode_program(raw)
    assert prog["programIndex"] == 1
    assert prog["programName"] == "Program 1"
    mon = prog["programList"][0]
    assert mon["slots"] == [
        {"time": "05:30", "mode": "sun"},
        {"time": "08:00", "mode": "moon"},
        {"time": "18:00", "mode": "party"},
        {"time": "22:00", "mode": "moon"},
    ]
    sat = prog["programList"][5]
    assert sat["slots"] == [
        {"time": "05:30", "mode": "sun"},
        {"time": "08:00", "mode": "moon"},
    ]


def test_parse_full_chained_response() -> None:
    # exact chained response captured from the real device (2026-12-13)
    data = bytes.fromhex(
        "ffff40d5c85340010537dd4002d052cc45400141c84d400101d05a400101d431400128"
        "37dd4002cc54d433400134d432400130cb544001648003400511050ea0008002400a16"
        "000701013440200009d7544001008005401081637a2e706f6f6c2e6e74702e6f726780"
        "224003184e02800d4066012b0140009002b000bd80bd802b0140009002b000bd80bd80"
        "2b0140009002b000bd80bd802b0140009002b000bd80bd802b0140009002b000bd80bd"
        "802b014000bd80bd80bd80bd802b0140009002b000bd80bd800350726f6772616d2031"
        "20202020202020"
    )
    assert data[0] == 0xFF and data[1] == 0xFF
    responses = pt.parse_message(data)
    types = [r["type"] for r in responses]
    assert types.count("state") == 1
    assert types.count("hardware") == 1
    # fw 17.05 must reject exactly the two fw>=17.17 reads
    rejected = [r["rejectedRequest"] for r in responses if r["type"] == "errorWrongData"]
    assert rejected == ["0xD0,0x52", "0xCC,0x54"], rejected
    merged = pt.merge_responses(responses, {})
    assert merged["actualTemp"] == 22.7
    assert merged["desiredTemp"] == 26.0
    assert merged["hysteresis"] == 0.5
    assert merged["moonTemp"] == 20.0
    assert merged["sunTemp"] == 24.0
    assert merged["partyTemp"] == 26.0
    assert merged["autoDst"] is True
    assert merged["windowTemp"] == 0.0
    assert merged["operatingHours"] == 2478
    assert merged["fwVersion"] == "11.05"
    assert len(merged["programList"]) == 7
    assert merged["programName"] == "Program 1"


def test_parse_chained_response_with_msgid() -> None:
    # captured from HA: chained request WITH msgId -> response echoes it
    # (len_hi = 0x48), header is 6 bytes; the probe's msgId-less request got
    # len_hi = 0x40 (4-byte header)
    data = bytes.fromhex(
        "ffff48cb7b41c853400105cc45400141c84d400101d05a400101d431400128d43340"
        "0134d432400130cb544001648003400511050ea0008002400a1700000101344020000"
        "9d7544001008005401081637a2e706f6f6c2e6e74702e6f726780224003184e12800d"
        "4066012b0140009002b000bd80bd802b0140009002b000bd80bd802b0140009002b00"
        "0bd80bd802b0140009002b000bd80bd802b0140009002b000bd80bd802b014000bd80"
        "bd80bd80bd802b0140009002b000bd80bd800350726f6772616d203120202020202020"
    )
    responses = pt.parse_message(data)
    types = [r["type"] for r in responses]
    assert "state" in types and "hardware" in types and "program" in types, types
    assert "unknown" not in "".join(types)
    merged = pt.merge_responses(responses, {})
    assert merged["actualTemp"] == 23.0  # device warmed up vs the earlier capture
    assert merged["hysteresis"] == 0.5
    assert merged["fwVersion"] == "11.05"
    assert merged["programName"] == "Program 1"
    assert len(merged["programList"]) == 7


def test_parse_single_state_response() -> None:
    # captured: gAJIDBPEFgAJAQE0QCAACQ==
    data = pt.decode_b64(b"gAJIDBPEFgAJAQE0QCAACQ==")
    responses = pt.parse_message(data)
    assert len(responses) == 1
    st = responses[0]
    assert st["type"] == "state"
    assert st["actualTemp"] == 22.1
    assert st["isOutputOn"] is True


def test_non_base64_returns_none() -> None:
    assert pt.decode_b64(b"\xff\xfe\x00\x01") is None


def main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"PASS {t.__name__}")
    print(f"\n{len(tests)} tests passed")


if __name__ == "__main__":
    main()
