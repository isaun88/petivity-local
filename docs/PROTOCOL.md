# Protocol and reverse-engineering notes

These are sanitized interoperability notes from observing a stock **Petivity
Smart Feeder for Cats (CF1A)** firmware and its MQTT traffic. No device
identifiers, account values, credentials, schedules, logs or vendor binaries are
included. Everything here is unofficial and firmware-version dependent.

## MQTT

- **Feeder connection**: MQTT over TLS on port `8883` (protocol 3.1.1 in the
  stock Paho client). The client validates the broker certificate against
  **embedded AmazonRootCA1 PEM slots compiled into the `feeder` binary** (two
  identical 1192-byte slots); replacing `/oem/usr/lib/AmazonRootCA1.pem` alone
  is not sufficient. A compact ECDSA P-256 local CA PEM (~631 bytes) fits the
  slots; `feeder-tools/patch_builtin_ca.py` replaces all embedded PEMs in a
  copy of the binary without changing the stock binary on device.
- **Hostname**: the feeder connects to `purina-catfeeder.niotp.com`; redirect it
  with `/etc/hosts` to the local server.
- **Topics**:
  - `messages/<B>/<T>/<topic_id>/c2d` (cloud → device)
  - `messages/<B>/<T>/<topic_id>/d2c` (device → cloud)
  - `<B>` is the numeric account/brand id from the feeder's own traffic;
    `<topic_id>` is typically `<B>_<device_id>`; `<T>` selects the message type.
- **Port/payload common fields**: `P` (protocol version/path, usually 1), `B`
  (numeric account id), `MID` (device id), `MK` (region/market), `T` (type),
  `M` (body).
- The phone-app → cloud protocol uses CBOR-over-BLE for setup; only the MQTT
  side is replaced by this project. Keep the stock feeder app out of the setup
  after redirecting.

## Message types observed

| T | Direction | Purpose |
|---|---|---|
| 1 | d2c | device info (`M: {DVI: {...}}`) |
| 4 | c2d/d2c | OTA request/response (unused locally) |
| 15 | both | schedule/timezone shadow (`M: {V, TZN, SCH}`); empty `M` requests a report |
| 16 | d2c | network error |
| 22 | d2c | nonce |
| 23 | both | secure remote functions (JWT in `M.SM`); responses are signed JWTs |
| 24 | d2c req / c2d resp | object ingestion request/response (upload link) |
| 29 | d2c | status (`SUB:3`), dispense event (`SUB:4`) |

### T=15 schedule shadow

```json
{"V":"1.1.0","TZN":"UTC","SCH":{"Monday":[{"time":"0800","num":1}],"Tuesday":[]}}
```

- `SCH` maps weekday names (`Sunday`..`Saturday`) to lists of `{time:"HHMM",
  num:int}`; replacing the week replaces every day (omitted/empty days have no
  meals). Times are sorted/validated `00:00`–`23:59`.
- `TZN` is an IANA timezone name.
- `num` is the number of 1/8-cup units per meal, integer **1..6**
  (1/8 cup ≈ 12 g up to 3/4 cup ≈ 72 g). The published product guidance gives
  this same 1/8–3/4 cup range.
- The feeder echoes the accepted shadow as a d2c T=15 message.

### T=23 secure remote functions

`M.SM` is a compact JWT. The stock feeder accepts an **unsigned JWT**
(`{"alg":"none","typ":"JWT"}`, empty signature segment / trailing dot).
Observed claims include `iss`, `aud` (`<B>_<device id>`), `sub`, `exp`, `iat`,
`rid`, `n`, `fpar`. `fpar.v` is required (`1.0.0`). Supported `sub` values
observed in the binary / traffic:

| `sub` | `fpar` | Effect |
|---|---|---|
| `Ping` | `{v}` | liveness response |
| `Priming` | `{v}` | priming cycle (checks bowl/tip state) |
| `DispenseNow` | `{v, portion}` | manual feed; `portion` = 1..6 units of 1/8 cup |
| `LiveStream` | action + AWS KVS credentials/times | stock cloud live view over AWS Kinesis Video Streams WebRTC; **not used** by this project |

The device's T=23 responses are signed JWTs; `petivity_state.decode_jwt_payload`
only decodes their claims for logging.

### T=24 object ingestion / uploads

- d2c: `M: {"OT":"Image"|"LoadCell"|"Log", "CRON": <epoch>}`
- c2d response: `M: {"ST":"OK","LNK":"<http-url>"}`
- The feeder then HTTP PUTs the bytes to `LNK`. The second-to-last URL path
  segment must equal `OT` (e.g. `/<B>/d2c/<device>/Image/<filename>`), so the
  local `make_upload_link()` emits that shape. `petivity-local` stores files
  under `uploads/<OT>/`.

### T=29 status / dispense events

- `SUB: 3` — status `PL` fields observed: `Battery`, `Power`, `Bowl`, `Kibble`,
  `Jam`, `Tip`, `Camera`, `PIR`, `IR`, `RSSI`, `Wifi`, `MN` (last cat name),
  `V`, `DVI {HWR, MCU-FWR, SOC-FWR, TZ, UTCF}`, `CRON`, `FRC`, `BN`, `BLE`,
  `SC`, `SCT`, `TLA`, `Resets`.
- `SUB: 4` — dispense event `PL`: `Status`, `Portion` (1/8-cup units), `Weight`
  (absolute load-cell reading), `EC`, `Mode`, `Intended` (HHMM), `CRON`, `V`.

## On-demand RTSP / live video

The stock `feeder` binary contains a complete Rockchip `rtsp_demo` server and
H.264 encode path (normally intended for local live preview), unused while the
cloud path uses AWS KVS WebRTC:

- RTSP server listens on port **554**, session path **`/live/0`** (H.264
  Constrained Baseline 1280×720; SDP includes `sprop-parameter-sets`;
  OPTIONS/DESCRIBE/SETUP/PLAY/PAUSE/TEARDOWN; RTP over TCP or UDP).
- Source frame cadence: mostly ~33 ms (30 fps) with periodic ~67 ms gaps
  (encoder frame drops) → ~24 fps average; IDR with inline SPS/PPS about once
  per second. Video only when audio is not requested.
- Two internal functions on the device start/stop it (called from a preloaded
  shim in `feeder-local`; offsets are **ELF virtual addresses** and are
  firmware-build specific):

  | role | offset | arguments |
  |---|---|---|
  | `rtsp_start(video, audio)` | `0xd0614` | `(1, 0)` = video only |
  | `rtsp_stop()` | `0xd0cf8` | — |

  They lock/initialize the camera + VENC, create the `rtsp_demo` server, and
  tear it down (destroying the VENC channel and releasing the camera).
- The preload shim (`feeder-tools/libfeeder_ctrl.c`, uClibc ARMv7 hard-float,
  freestanding + `pthread_create` from libc) polls the backend over HTTP
  (`GET /feeder/rtsp/poll?cur=<0|1>&ret=<last>`; reply
  `<rtsp> <quiet_ir> <recording> <night_vision>`, e.g. `0 1 0 0`; older shims
  read only the first integer) and calls the two functions; it stops RTSP after
  10 failed polls (~20–40 s) if the backend disappears while streaming.
- The shim also hooks feeder functions in memory (relocated-prologue RWX
  trampoline, no binary file patch): `FUN_00084498(gpio, value)` (PIE + `0x74498`)
  for Quiet IR / camera-LED tracking, and `FUN_00039ff0() -> bool` (PIE +
  `0x29ff0`, 1 = day / 0 = night) for the manual Night vision override applied
  by the stock camera manager. Encoder profile 0 is patched in RAM at PIE +
  `0x21f074`.
- While RTSP is active, the feeder's stock PIR/event monitoring waits for the
  camera; stopping RTSP releases it and normal monitoring resumes.
- Control flow is entirely feeder → server (HTTP poll on 8099), no extra
  inbound server → feeder firewall rule required.

## Portion sizing

- T=15 `num` and T=23 `DispenseNow fpar.portion` are integer counts of
  **1/8-cup units**.
- Petivity's public product documentation lists a per-meal range from
  1/8 cup (about 12 g) up to 3/4 cup (about 72 g), in 1/8-cup steps.
- Valid range: 1..6 units (1/8, 1/4, 3/8, 1/2, 5/8, 3/4 cup). Mechanism is
  volumetric; gram values are nominal and depend on kibble density.
- `petivity_proto.py` centralizes validation/conversion; HA number entity
  publishes cups (`0.125`..`0.75`, step `0.125`); command topic accepts decimal
  cups or legacy integer units.

## Notes / caveats

- Addresses and CA slot layout apply to the firmware build this was tested on.
  Verify with your own binary before patching (`patch_builtin_ca.py` finds the
  embedded PEMs dynamically).
- The stock feeder's root ADB and unauthenticated TLS listener are serious
  exposure risks; keep everything on a restricted LAN/IoT VLAN and block WAN
  access to the feeder.
