# PT14 WiFi — MQTT protocol notes

Reverse-engineered from the official web app `https://eobwifi.elektrobock.cz`
(Angular bundle, chunks `main.js`, `3697`, `3766`, `3153`, `common`) and
verified against a real PT14-P WiFi (deviceType 14, fw 17.05) in December 2026.

## Transport

- Broker: `mqtts://mqtt.elbock.cz:8081/wss` (TLS websockets)
- Username: `<TOPIC_BASE>_<uid 6 digits>`, password: `mqttPass` from cloud API
- Subscribe: `PTWIFI/O/<uid>` (device → app), publish: `PTWIFI/I/<uid>` (app → device)
- **PT14 is the only device type whose MQTT payload is Base64-encoded ASCII.**
  TS11/U2 use raw binary. Send: `base64(frame)`; receive: `b64decode(payload)`.

## Frame format (differs from TS11!)

```
type1, type2, len_hi|0x08, len_lo, msgId_hi, msgId_lo, payload...
```

- `len` = len(payload) + 2 (it includes the msgId bytes)
- bit 3 of `len_hi` flags msgId presence (set on normal frames, clear inside chains)
- msgId is a 16-bit counter; the device echoes it in the response

### Chained request (read-all)

Outer frame type `(0x7F, 0xFF)`, normal framing (with msgId), payload =
concatenation of inner read requests, each with 4-byte header and no msgId:

```
type1, type2, len_hi, len_lo, payload...     (len = len(payload), no +2)
```

### Chained response

Outer type `(0xFF, 0xFF)`, header `ff ff 40 xx` (bit 6 of len_hi set, no
msgId — payload length is the low byte here). Payload = sequence of inner
response frames, each `[t1, t2, 0x40, len, payload...]` (len = payload length,
bit 6 of the length high byte marks chained responses).

### Error responses

| Type | Meaning | Payload |
|---|---|---|
| `(0x37,0xDC)` | OK | — |
| `(0x37,0xDD)` | wrong data | echoes rejected request's type bytes |
| `(0x37,0xDE)` | wrong password | — |

## Message types

Response `type1 = request type1 | 0x80` — the device always answers with the
0x80-set form. Requests with type1 ≥ 0x80 (`0xC8/0xCC/0xD0/0xD4/...`) are only
accepted on firmware ≥ 17.17; older firmware rejects them with `(0x37,0xDD)`.
Firmware is read from the hardware-ID response.

Verified against fw 17.05 (✓ = works, ✗ = rejected as "wrong data"):

| Request | Response | Meaning | Payload (response) |
|---|---|---|---|
| `(0x80,0x02)` ✓ | same | read full state | 10 bytes, see below |
| `(0x80,0x03)` ✓ | same | hw/fw id | fw = hex(b0).hex(b1), deviceType = b2 |
| `(0xC8,0x53)` ✓ | same | hysteresis | b0 / 10 °C |
| `(0xC8,0x4D)` ✓ | same | min on-minutes (hysteresis start) | b0 |
| `(0xCB,0x54)` ✓ | same | keyboard-lock allowed temp (old fw) | bits 0–6 of b0 / 2 °C |
| `(0xCC,0x54)` ✗ | — | keyboard-lock allowed temp (fw ≥ 17.17) | — |
| `(0xCC,0x45)` ✓ | same | auto summer/winter change | enabled iff b0 == 65 |
| `(0xD0,0x52)` ✗ | — | freeze protection (fw ≥ 17.17) | 200 = disabled else (b0-100)/10 |
| `(0xD0,0x5A)` ✓ | same | PZ mode | mode index b0 |
| `(0xD4,0x31)` ✓ | same | moon (eco) temp | b0 / 2 °C |
| `(0xD4,0x32)` ✓ | same | sun (comfort) temp | b0 / 2 °C |
| `(0xD4,0x33)` ✓ | same | party temp | b0 / 2 °C |
| `(0xD7,0x54)` ✓ | same | window temp | b0 / 10 °C |
| `(0x80,0x05)` ✓ | same | NTP + time settings | b0 bits0-3 tz index, bit6 auto-DST, bit7 summer-only; URL string from b1 |
| `(0x80,0x22)` ✓ | same | operating hours | hours = 100*b0 + b1 |
| `(0x80,0x0D)` ✓ | same | weekly program (b0 = program index in request) | 102 bytes, see below |
| `(0x00,0x07)` ✓ | `(0x80,0x07)` | NTP time sync write | y%100, m, d, h, min, s |

Only on PT14WifOnly (type 20): `(0x80,0x96)` NTP control, `(0x80,0x97)`,
`(0x80,0x98)` ESP time settings / NTP URL.

### State — `(0x80,0x02)`, 10 bytes

| Byte | Meaning |
|---|---|
| b0 | actual temp, integer °C (3–40) |
| b1 | unused (0) |
| b2 | bits 0–2: actual temp fraction ×0.1; bits 4–7: external sensor fraction |
| b3 | selected program number |
| b4 | bit0 isAutoMode, bit1 holiday, bit3 isWirelessVersion, bit7 negative temp |
| b5 | desired temp ×2 (3–39 °C → 6–78) |
| b6 | bit0 lowBattery, bit1 commError, bit2 isOffMode, bit3 freezeProtection, bit6 isOutputOn, bit7 tempMeasureError |
| b7 | bit0 holidayPlan, bit1 summerMode, bit2 earlyStart, bit5/6 geofence, bit7 isTemporaryAuto |
| b8 | unused (0) |
| b9 | bit0 timeManagedByNtp, bit1 keyboardLocked, bit2 windowMode |

### Weekly program — `(0x80,0x0D)`, 102 bytes

`[programIndex] + 7 days × 6 slots × (timeByte, modeByte) + name (from offset 86)`

- timeByte: hours = b/8, minutes = (b%8)×10 (10-minute resolution)
- modeByte: 0 = moon/eco, 1 = sun/comfort, 2 = party, 0x80 = slot unused
  (default filler time = 23:50)

### Writes (verified from app code, NOT yet tested against the device)

- Temperature / mode: `(0x00,0x02)` payload `[outputIndex=1, modeByte, desired×2]`
  - modeByte: bit0 = auto (temporary auto if `isTemporaryAutoTemp`), bit2 =
    ignore-desired ("permanently off"); payload `[1, 0x04, 38]` = permanent off
- Temp correction: response `(0xCB?/0xCC?...)` — read `(203,84)` gives
  `(b0-100)/10` correction; write classes live in app chunk 3153
- Program write: `(0x00,0x0D)`; hysteresis write: old fw letter types
  (`HM` = 0x48 0x4D etc.), new fw 0x80|letter — chunk 3153 gates by fw ≥ 17.17

## Real device sample (2026-12-13, "Koupelna", PT14 type 14, fw 17.05)

- hysteresis 0.5 °C, eco 20.0, comfort 24.0, party 26.0
- auto DST on, NTP `cz.pool.ntp.org`, window mode 0.0 (off)
- min on-minutes 1, PZ mode 1, keyboard-lock temp 18.0, 2478 operating hours
- program "Program 1": Mon–Fri & Sun 05:30 comfort / 08:00 eco / 18:00 party /
  22:00 eco; Sat 05:30 comfort / 08:00 eco
- fw 17.05 rejects the two fw≥17.17 reads with `(0x37,0xDD)` echoing the type

## Probe tool

`tools/probe_pt14.py` — credentials in `.env` (`EOB_USERNAME`, `EOB_PASSWORD`
= EOB WiFi app login). Read-only by default:

```sh
uv run tools/probe_pt14.py list      # devices from cloud API
uv run tools/probe_pt14.py state     # (0x80,0x02) state read, decoded
uv run tools/probe_pt14.py readall   # chained read-all, everything decoded
```
