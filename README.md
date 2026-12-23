# Petivity Smart Feeder — local control, Home Assistant, live video

An independent, cloud-free local stack for the **Purina Petivity Smart Feeder
for Cats (CF1A)** family: keep the stock feeder in control, redirect its MQTT
and upload traffic to your own LAN, expose everything through Home Assistant,
and get on-demand native 24 fps live video plus a local web dashboard.

> **Status:** personal reverse-engineering / interoperability project.
> Not affiliated with or endorsed by Purina or Petivity. Use only on hardware
> you own. Firmware updates can break the binary offsets and protocol details
> described here; back up your device first. No vendor firmware, binaries,
> certificates, app assets, logs, uploads or personal configuration are
> included in this repository.

## Features

- **Local MQTT cloud replacement**: Mosquitto with a TLS listener for the
  feeder (signed by a local compact ECDSA P-256 CA) and a LAN listener for
  services / Home Assistant.
- **`petivity-local` bridge** (Python + Docker):
  - logs feeder telemetry, persists state (`state.json`): status, schedule
    shadow, next feeding time, dispense/activity events, uploads;
  - answers the feeder's object-ingestion requests with local HTTP upload URLs
    and stores files locally;
  - Home Assistant MQTT Discovery: **24 entities** (sensors, binary sensors,
    feed-portion number in cups, Feed now / Prime / Refresh schedule buttons);
  - local web dashboard + JSON API (controls, schedule editor, events, uploads,
    live camera, diagnostics).
- **On-demand live video**:
  - reuses the stock feeder's built-in RTSP server (H.264 1280×720, ~24 fps),
    started/stopped with a tiny feeder-side preload shim;
  - **native H.264 passthrough** as HTTP MPEG-TS for Home Assistant (works with
    HA's built-in go2rtc WebRTC provider or HLS fallback, source frame rate,
    almost no server CPU);
  - MJPEG proxy (~22 fps at 720p) for the local dashboard and legacy MJPEG IP
    Camera integrations;
  - auto-stops when nobody is watching so stock PIR / cat-visit camera
    monitoring resumes.
- **Accurate portion sizes**: 1/8-cup units (official 1/8 cup ≈ 12 g up to
  3/4 cup ≈ 72 g per meal), surfaced in cups/grams in the dashboard and HA.

## Architecture

```
                     LAN / IoT VLAN (keep ports LAN-only!)
  ┌──────────────────────────────┐        ┌─────────────────────────────────────────┐
  │ Feeder (stock app, CF1A)     │        │ Ubuntu server + Docker                  │
  │  /userdata/feeder-local      │  MQTT  │  Mosquitto :8883 TLS (feeder)           │
  │   + libfeeder_ctrl.so        │◄──────►│           :1883 user/pass (LAN/HA)     │
  │   (patched CA + RTSP start)  │  HTTP  │  petivity-local :8099                   │
  │  built-in RTSP :554 /live/0  │◄──────►│   • MQTT bridge / state / uploads      │
  └──────────────────────────────┘  upload│   • HA discovery + local dashboard/API │
                 ▲  RTSP on demand         │   • live manager (MJPEG + MPEG-TS)      │
                 └─────────────────────────│                                         │
                                           └─────────────────────────────────────────┘
                                                           ▲
                                        Home Assistant (MQTT + Generic Camera)
                                        browser dashboard • MJPEG IP Camera
```

- The stock feeder application (`feeder-local`) is **not modified by this
  repository at runtime**: the setup patches only its two embedded CA PEM slots
  and preloads a small shim library into the process.
- The shim calls the feeder's own internal `rtsp_start()` / `rtsp_stop()`
  functions when `petivity-local` asks (polling over the feeder → server HTTP
  path). No extra inbound rule from server to feeder is needed for control.
- The backend pulls the feeder's RTSP stream when a viewer is active. Native
  passthrough is a packet copy (no decode/encode); MJPEG decodes/re-encodes.

## Repository layout

```
serverfiles/                 server stack (copy/deploy as needed)
  docker-compose.yml         mosquitto + petivity-local
  .env.example               placeholders for your device/account/server
  mosquitto/config/          mosquitto.conf (TLS 8883 + LAN 1883)
  scripts/
    setup.sh                 generate .env, certs, mosquitto passwd
    gen-certs.sh             compact local EC CA + server certificate
  backend/
    Dockerfile, requirements.txt
    petivity_proto.py        MQTT/JWT/schedule/upload helpers + portion units
    petivity_state.py        persisted state + next-feed calculation
    petivity_ha.py           HA MQTT Discovery + state payloads
    petivity_live.py         on-demand MJPEG + native TS view accounting
    petivity_backend.py      MQTT bridge, upload server, HTTP dashboard/API
    petivity_cli.py          ping / prime / dispense / schedule CLI
    schedule.sample.json     fictional 7-day sample schedule (UTC)
    web/index.html           local dashboard (vanilla JS/CSS, no external assets)
  tests/selftest.py          offline tests (paho MQTT stubbed), no hardware needed
feeder-tools/                build/apply tools for the feeder side
  libfeeder_ctrl.c           preloaded uClibc shim (RTSP control polling)
  build-feeder-ctrl.ps1      cross-compile shim (clang/lld, armv7 hard-float)
  arm_call.c, build-arm-call.ps1  small ARM ptrace function-call debug helper
  preload_test.c             LD_PRELOAD + pthread sanity test
  patch_builtin_ca.py        replace embedded CA PEM slots in stock feeder copy
docs/
  PROTOCOL.md                protocol / reverse-engineering summary
```

## Quick start (server)

Prerequisites: Docker Engine + Compose v2, `openssl`, Python 3.10+ locally for
tests. Run on a server reachable from your feeder on the IoT VLAN.

1. **Collect your feeder's protocol values** (not included here):
   - `ACCOUNT_ID`, `DEVICE_MID`, `DEVICE_TOPIC_ID` (topic id seen in
     `messages/<account>/<T>/<topic-id>/...`), `DEVICE_MK` if not `US`.
   - The feeder's LAN IP for `FEEDER_RTSP_URL` and `PUBLIC_BASE_URL`.
   - Optional: isolate the feeder on an IoT VLAN and block its WAN access
     (recommended once local operation works; the stock app's NTP/cloud calls
     will fail, which is expected).
2. Copy `serverfiles/.env.example` to `serverfiles/.env` and fill in all
   values (including `PUBLIC_BASE_URL` and `FEEDER_RTSP_URL`). Set the host bind
   mount in `docker-compose.yml` if you don't want `/srv/docker/data/petivity`.
3. Run setup and start the stack:
   ```bash
   cd serverfiles
   bash scripts/setup.sh          # generates .env defaults, local CA/server cert, Mosquitto passwd
   docker compose up -d --build
   curl http://<server-ip>:8099/healthz
   ```
   `setup.sh` creates `certs/`, `feeder-push/AmazonRootCA1.pem`,
   `mosquitto/config/certs/` and `mosquitto/config/passwd` locally — never
   commit or share these.

## Feeder-side setup (root ADB; back up first)

The feeder's ADB shell is typically unauthenticated root. **Make a full backup
before changing anything** (`/oem`, `/userdata`, `/etc`, MTD partitions) and
keep it private (it contains Wi-Fi credentials, device keys, logs and personal
data). The exact binary offsets are firmware-build-specific.

1. **Redirect MQTT host**: add `<server-ip> purina-catfeeder.niotp.com` to
   `/etc/hosts` on the feeder.
2. **Local TLS CA**: copy the generated compact CA PEM (`feeder-push/AmazonRootCA1.pem`,
   ~631 bytes) to `/oem/usr/lib/AmazonRootCA1.pem`. The stock MQTT client's
   trust store is compiled into the binary, so this alone is not enough.
3. **Patch the embedded CA slots**: pull `/oem/usr/bin/feeder` from the feeder
   (never share it) and patch both embedded PEM slots into a copy:
   ```bash
   python3 feeder-tools/patch_builtin_ca.py /path/to/stock-feeder \
       serverfiles/feeder-push/AmazonRootCA1.pem /path/to/feeder-local
   adb push /path/to/feeder-local /userdata/feeder-local && adb shell chmod 755 /userdata/feeder-local
   ```
   Leave the stock `/oem/usr/bin/feeder` untouched.
4. **Build and install the live-video shim** (LLVM/clang + lld with an
   `armv7a-linux-gnueabihf` target; set `LLVM_BIN` to your LLVM `bin` directory
   if it is not in `C:\Program Files\LLVM\bin`):
   ```powershell
   powershell -File feeder-tools/build-feeder-ctrl.ps1
   adb push feeder-tools/libfeeder_ctrl.so /userdata/libfeeder_ctrl.so
   ```
   The shim's built-in default backend is a documentation IP (`192.0.2.10:8099`);
   write your real backend to `/userdata/feeder_ctrl.conf` as `IP:PORT` (e.g.
   `adb shell 'echo 192.0.2.50:8099 > /userdata/feeder_ctrl.conf'`).
5. **Start `feeder-local` with the shim** from the stock startup script (e.g.
   `/oem/usr/bin/RkLunch.sh`), replacing the stock feeder launch line:
   ```sh
   LD_PRELOAD=/userdata/libfeeder_ctrl.so /userdata/feeder-local &
   ```
   The shim checks `/proc/self/exe` and activates only in `feeder-local`; it
   ignores non-feeder child processes that inherit `LD_PRELOAD`.
6. Reboot and verify: feeder connects to local Mosquitto on `8883`, publishes
   `d2c` telemetry, uploads succeed into `uploads/`, and the dashboard shows the
   feeder online.

To revert: restore your backup and remove `/userdata/libfeeder_ctrl.so`,
`/userdata/feeder_ctrl.conf` and `/userdata/feeder-local`.

## Home Assistant

### MQTT entities

Add the **MQTT** integration pointing at `<server-ip>:1883` with
`MQTT_USER` / `MQTT_PASS` from `.env` (MQTT 3.1.1 or 5.x both work with
Mosquitto). Discovery prefix `homeassistant`. One device appears with 24
entities:

- 14 sensors: Battery, Power source, Kibble level, Last cat, Wi-Fi signal
  (`dBm`), Wi-Fi network, Timezone, SoC firmware, MCU firmware, Hardware
  revision, Controller software, Last status update, Next feeding, Last
  dispense (last two carry JSON attributes).
- 6 binary sensors: Bowl present, Jam, Tip detected, Camera active, PIR motion,
  IR LED.
- 1 number: Feed portion, in cups (`min 0.125`, `max 0.75`, `step 0.125`,
  unit `cup`). State/command topic also accept legacy 1/8-cup integer units
  (1–6).
- 3 buttons: Feed now, Prime, Refresh schedule.

State topics: `petivity/<DEVICE_MID>/state/<key>` (e.g. `battery`, `bowl`,
`shadow`, `last_dispense`, `next_feed`, `feed_portion`); availability:
`petivity/<DEVICE_MID>/availability`; commands:
`petivity/<DEVICE_MID>/cmd/<key>`.

### Live camera (native 24 fps)

Home Assistant 2026.6+ includes a built-in go2rtc WebRTC provider. Add a
**Generic Camera** integration:

- **Still Image URL**: `http://<server-ip>:8099/api/live/snapshot.jpg`
  (optional; fetched on demand for thumbnails/snapshots)
- **Stream Source**: `http://<server-ip>:8099/api/live/native.ts`
- No username/password; verify SSL off; leave framerate at default.

HA passes a Generic Camera source to go2rtc as `ffmpeg:<url>` (WebRTC relay) or
uses its HLS/PyAV stream worker on the same URL; both carry the untouched H.264
stream (~24 fps measured, 1280×720). To use the MJPEG path instead, add
**MJPEG IP Camera** with `/api/live/stream.mjpg` and `/api/live/snapshot.jpg`
(~22 fps in the current build). Use one or the other to avoid duplicate camera
entities.

While a live viewer is connected, the feeder's camera is held by the RTSP
stream (stock live-view behaviour). MJPEG/snapshot viewers stop it ~8 s after
the last viewer leaves; HA's stream worker/go2rtc can keep its source open up
to ~30 s extra, after which RTSP stops and stock PIR/cat-visit monitoring
resumes automatically.

## Portion sizes

The feeder protocol only carries integer portion counts. Petivity's published
product information lists a per-meal range of **1/8 cup (about 12 g)** up to
**3/4 cup (about 72 g)** in 1/8-cup steps, so each integer unit is **1/8 cup**
(valid range 1–6):

| Units | Cups | Approx. grams |
|---|---|---|
| 1 | 1/8 | 12 |
| 2 | 1/4 | 24 |
| 3 | 3/8 | 36 |
| 4 | 1/2 | 48 |
| 5 | 5/8 | 60 |
| 6 | 3/4 | 72 |

The dashboard, HA number entity (`0.125`–`0.75` cups) and API enforce this
range. Gram values are nominal — the portion mechanism is volumetric, so actual
mass varies with kibble density (roughly 12 g per 1/8 cup at the published
reference).

## HTTP API / dashboard (`petivity-local` on port 8099)

Open `http://<server-ip>:8099/` for the dashboard:

- Status cards, Live camera (Watch live MJPEG, Stop, Snapshot), Feed portion
  select in cups, Feed now / Prime / Refresh schedule, 7-day schedule editor,
  recent events, uploads gallery, raw diagnostics.

| Method | Path | Purpose |
|---|---|---|
| GET | `/healthz` | liveness, counters, feeder online |
| GET | `/api/state` | persisted state + live status |
| GET | `/api/live/status` | live state, MJPEG/native viewers, shim state, fps/errors |
| GET | `/api/live/stream.mjpg` | MJPEG (`multipart/x-mixed-replace`) |
| GET | `/api/live/native.ts` | H.264 passthrough as HTTP MPEG-TS (no re-encode) |
| GET | `/api/live/snapshot.jpg[?timeout=15]` | one JPEG frame |
| GET | `/feeder/rtsp/poll?cur=0\|1&ret=N` | feeder shim poll; returns `0`/`1` |
| GET | `/uploads/<OT>/<file>` | stored uploads |
| POST | `/api/feed` `{"cups": 0.125..0.75}` or `{"portion": 1..6}` | DispenseNow |
| POST | `/api/prime` | Priming |
| POST | `/api/request_shadow` | request schedule shadow |
| POST | `/api/schedule` `{V,TZN,SCH}` or `SCH` | replace whole-week schedule |

Environment variables (defaults shown): `ENABLE_LIVE_VIDEO=true`,
`FEEDER_RTSP_URL=rtsp://192.0.2.20:554/live/0`, `LIVE_IDLE_STOP=8`,
`LIVE_FPS=24` (1–30), `LIVE_JPEG_QUALITY=76`, `LIVE_MAX_WIDTH=0`,
`LIVE_SHIM_TIMEOUT=5`, `ENABLE_UPLOAD_RESPONDER=true`.

## Testing

```bash
python serverfiles/tests/selftest.py
```

Offline self-test (stdlib + paho-mqtt stubbed): JWT/SRF and schedule/portion
validation, upload links, state persistence and next-feed logic, HA discovery
payloads, live demand accounting (MJPEG/native/snapshot), and the HTTP API with
upload handling. No feeder or network required.

## Security and privacy

- **Never commit** `.env`, `certs/`, `feeder-push/`, `mosquitto/config/passwd`,
  logs, `state.json`, uploads, device backups or the vendor `feeder` binary.
  The shipped `.gitignore` covers the usual generated paths.
- The feeder's ADB shell is an unauthenticated root vulnerability on the stock
  device — keep it on an isolated IoT VLAN, never forward ADB/RTSP/MQTT ports
  to the internet. Block the feeder's WAN access in your firewall once local
  operation is verified.
- `petivity-local` has no web authentication; keep port 8099 on the LAN only.
  Port 8883 accepts anonymous TLS clients inside the tunnel by design (the
  local broker cannot validate the feeder's cloud client certificate); restrict
  it to the feeder's IP.
- The generated local CA private key (`certs/ca.key`) and server key must stay
  private. Do not regenerate certificates after patching the feeder without
  re-patching its embedded CA slots.
- Use only on devices you own; check local laws and warranty implications.

## Limitations / notes

- Built and tested on a specific stock firmware build; function offsets, CA
  slots and protocol details may differ on other firmware versions.
- Live video is **video-only** (audio disabled); cat identification / health
  insights are not implemented.
- While live view is active the stock feeder camera is held by the stream;
  event capture resumes after RTSP stops.
- Native passthrough opens one feeder RTSP connection per native client
  (MJPEG shares one decode across viewers).
- No cloud dependency after setup, though stock NTP/OTA lookups may log
  timeouts when WAN is blocked.
- The local dashboard itself uses the MJPEG path (~22 fps); native ~24 fps
  H.264 is intended for Home Assistant (WebRTC/HLS) or direct RTSP clients.

## License

MIT — see [`LICENSE`](LICENSE). Third-party dependencies (PyAV, paho-mqtt,
Pillow, Mosquitto, Home Assistant, etc.) are not bundled here and remain under
their respective licenses.

See `docs/PROTOCOL.md` for protocol and reverse-engineering notes.
