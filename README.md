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
  - Home Assistant MQTT Discovery: **27 entities** (sensors, binary sensors,
    feed-portion number in cups, Feed now / Prime / Refresh schedule buttons,
    Quiet IR switch, **Bowl ROI detection** switch, **Night vision mode**
    select: Auto / On / Off);
  - local web dashboard + JSON API (controls, schedule editor, events, uploads,
    live camera, recordings, notifications, diagnostics), a **settings cog**
    (themes — default black with purple accent, green kept for active/ON
    states — plus a debug overlay drawing the active ROI/full-frame detection
    zone on the live camera), and an embeddable `/schedule` editor for Home
    Assistant dashboard cards;
  - **web login** for port 8099 (salted scrypt password hash stored server-side,
    HttpOnly session cookies, CSRF protection, login rate limiting, signed
    feeder upload links, IP-restricted feeder poll, read-only HTTP Basic auth
    for the HA camera);
  - **one-shot meal skipping** in the schedule editors: toggle **Skip** next to
    a meal to omit it from the feeder's weekly schedule once; the skip revokes
    cleanly before then and auto-clears/restores the meal after its scheduled
    time passes;
  - optional Discord webhook notifications: jam, tipped over, food low/empty,
    AC power loss/restore, low battery, plus finished cat recordings uploaded
    as MP4 (large clips are transcoded to a compact 480p preview).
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
- **Event recording (rolling clips)**:
  - YOLOX ONNX cat-presence ensemble (Apache-2.0 models fetched separately, not
    bundled);
  - records H.264 packets unmodified to MP4 while a cat is detected after PIR,
    dispense, or stock cat-detect image triggers; starts at the next keyframe,
    stops after a no-cat grace period, and splits long visits;
  - **Bowl ROI detection** (default ON, toggleable): only detections whose box
    overlaps the bowl area count toward the cat score; turn it OFF for the
    default full-frame detection. The ROI box is editable by dragging/resizing
    it in the dashboard debug overlay (saved server-side, reset to
    `RECORD_ROI`/default);
  - dashcam-style retention: clips older than `RECORD_RETENTION_DAYS` (default
    7) or beyond `RECORD_MAX_CLIPS` (default 100) are removed oldest-first;
  - inline playback in the dashboard Recordings panel and HTTP Range serving.
- **Feeder-side polish** (all via the preload shim; no binary file patches):
  - **Quiet IR** switch (default ON): suppresses the IR-cut filter's redundant
    day/night solenoid pulses and close-time reset so the camera only clicks
    when the ambient day/night mode actually changes;
  - **Night vision mode** (Auto / On / Off): overrides the feeder's own
    day/night decision (Auto = stock light sensor, On = force night/IR, Off =
    force day/color) through the stock camera-manager pipeline;
  - camera LED (green) fades in/out while a recording is active;
  - higher-quality H.264 encoder profile (VBR 1200 kbps instead of 360 kbps,
    tighter QP limits, same 1280×720 / 24 fps), configurable via
    `video_kbps` in `/userdata/feeder_ctrl.conf`.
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
    fetch-detector.sh        fetch + sha256-verify YOLOX ONNX detector models
  backend/
    Dockerfile, requirements.txt (paho-mqtt, av, pillow, numpy, opencv-headless)
    petivity_proto.py        MQTT/JWT/schedule/upload helpers + portion units
    petivity_state.py        persisted state + next-feed calculation
    petivity_ha.py           HA MQTT Discovery + state payloads
    petivity_live.py         on-demand MJPEG + native TS view accounting
    petivity_record.py       YOLOX cat detector + MP4 event recorder + retention
    petivity_notify.py       Discord webhook notifier + feeder alert rules
    petivity_auth.py         scrypt hashing, sessions, rate limit, account CLI
    petivity_backend.py      MQTT bridge, upload server, HTTP dashboard/API
    petivity_cli.py          ping / prime / dispense / schedule CLI
    schedule.sample.json     fictional 7-day sample schedule (UTC)
    web/index.html           local dashboard (vanilla JS/CSS, no external assets)
    web/schedule.html        compact schedule editor for HA iframe cards (/schedule)
    web/login.html           sign-in page template
  tests/selftest.py          offline tests (paho MQTT stubbed), no hardware needed
feeder-tools/                build/apply tools for the feeder side
  libfeeder_ctrl.c           preloaded uClibc shim (RTSP poll, GPIO quiet-IR hook,
                             day/night override hook, recording LED fade,
                             encoder profile override)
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
   bash scripts/fetch-detector.sh # downloads YOLOX models to /srv/docker/data/petivity/models (Apache-2.0)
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
   `adb shell 'echo 192.0.2.50:8099 > /userdata/feeder_ctrl.conf'`). Optional
   second line `video_kbps=1200` tunes the encoder profile (400–4000 kbps).
   The shim also hooks the feeder's own GPIO helper and day/night decision
   function in memory to implement Quiet IR, the recording LED fade and the
   Night vision mode override; no binary file patch is made.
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

### Web login (port 8099)

The dashboard, API and live media are protected by a login page. Create the
single admin account on the server — only a salted **scrypt** hash
(`N=32768, r=8, p=1`) is written to `/data/auth.json` (mode 0600); the password
is never stored in plaintext anywhere:

```bash
cd serverfiles
docker compose exec petivity-local python petivity_auth.py set-password
docker compose exec petivity-local python petivity_auth.py status
```

- Sessions use a random 256-bit token in an `HttpOnly; SameSite=Lax` cookie
  (`Secure` when HTTPS) with a 7-day absolute / 24-hour idle lifetime;
  changing the password invalidates existing sessions. Logout is in the
  dashboard header.
- Cookie-authenticated `POST`s require the `X-CSRF-Token` header (the UI does
  this automatically). Failed logins are rate limited per IP (10 / 15 min).
- `GET`/`HEAD` also accept **HTTP Basic auth** with the same credentials (used
  by Home Assistant cameras and `curl -u`); Basic auth cannot POST.
- The feeder keeps working without a browser login: `/feeder/rtsp/poll` is
  accepted only from the feeder's IP (host in `FEEDER_RTSP_URL`, plus
  loopback; override with `FEEDER_ALLOWED_IPS`), and object-upload links are
  HMAC-signed (`/u/<token>/...`) so the upload endpoint rejects anything else.
- No account configured = fail closed (login page shows the setup command).
- HTTPS: the built-in listener is plain HTTP. Put HTTPS in front (reverse
  proxy or TLS listener with a trusted local certificate) if credentials/cookies
  must be protected on the wire; cookies become `Secure` automatically for
  HTTPS requests (`X-Forwarded-Proto: https` is honored).
- After enabling login, set **Username/Password** in the Home Assistant camera
  integration (below) or it will receive 401 for still images/streams. The
  `/schedule` iframe also uses the login (see below).

### MQTT entities

Add the **MQTT** integration pointing at `<server-ip>:1883` with
`MQTT_USER` / `MQTT_PASS` from `.env` (MQTT 3.1.1 or 5.x both work with
Mosquitto). Discovery prefix `homeassistant`. One device appears with 27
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
- 2 switches:
  - **Quiet IR (no camera click)** (`state`/`cmd` topic
    `petivity/<DEVICE_MID>/{state,cmd}/quiet_ir`, `ON`/`OFF`, default `ON`).
    When ON the shim suppresses redundant IR-cut filter solenoid pulses (the
    clicking on camera wake/close); the filter still switches on a real
    day/night change. Turning it OFF restores stock pulsing.
  - **Bowl ROI detection** (`petivity/<DEVICE_MID>/{state,cmd}/bowl_roi`,
    `ON`/`OFF`, default `ON`). ON counts only cat detections overlapping the
    bowl area (at least 25% of the box); OFF uses default full-frame
    detection.
- 1 select: **Night vision mode** (`petivity/<DEVICE_MID>/{state,cmd}/night_vision`,
  options `Auto` / `On` / `Off`, default `Auto`). Auto follows the stock light
  sensor; On forces night/IR mode; Off forces day/color mode. The stock camera
  manager applies changes automatically.

State topics: `petivity/<DEVICE_MID>/state/<key>` (e.g. `battery`, `bowl`,
`shadow`, `last_dispense`, `next_feed`, `feed_portion`, `quiet_ir`,
`night_vision`, `bowl_roi`); availability: `petivity/<DEVICE_MID>/availability`;
commands: `petivity/<DEVICE_MID>/cmd/<key>`.

### Live camera (native 24 fps)

Home Assistant 2026.6+ includes a built-in go2rtc WebRTC provider. Add a
**Generic Camera** integration:

- **Username / Password**: your port-8099 login (required; HA sends HTTP Basic
  auth for snapshots and the stream source)
- **Still Image URL**: `http://<server-ip>:8099/api/live/snapshot.jpg`
  (optional; served from the cached still for up to 300 s so HA thumbnail
  refreshes don't keep the camera awake; `?fresh=1` forces a real capture)
- **Stream Source**: `http://<server-ip>:8099/api/live/native.ts`
- Verify SSL off (plain HTTP is fine on the LAN); leave framerate at default.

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

### Schedule editor in HA views

Add a Webpage card (Lovelace `iframe`) to any view:

```yaml
type: iframe
url: http://<server-ip>:8099/schedule
aspect_ratio: 75%
```

`/schedule` is a compact standalone version of the dashboard editor (7 days +
timezone, add/remove meals, per-meal **Skip** toggle, 1/8-3/4 cup portion
selects, save/discard/refresh, waits for feeder shadow confirmation). Skip
omits that meal from the feeder's weekly schedule once (shown as `Skipped` in
the editor); saving with Skip off revokes it, and after the meal's scheduled
time passes the backend auto-clears the skip and restores the meal. No HA login
or custom component needed.
It uses the same web login: with a valid session cookie for the server it
loads directly in the iframe; otherwise it shows the sign-in page and returns
to `/schedule` afterwards. An HTTPS HA dashboard will block an HTTP iframe
(mixed content); use local HTTP HA access or put HTTPS in front of
`petivity-local`.

### Event recordings

Recordings are viewed in the dashboard **Recordings** panel (inline MP4 player)
or via `GET /api/recordings` / `GET /recordings/<timestamp>.mp4` (HTTP Range
supported). They are not exposed as HA MQTT entities.

Recorder behavior: PIR motion, dispense, or image-upload triggers open a short
watch window; the backend holds the RTSP stream, decodes/scores frames with the
YOLOX cat ensemble, and copies H.264 packets into an MP4 while a cat is detected.
With **Bowl ROI detection** ON (default) only detections whose box overlaps the
bowl ROI by at least 25% of the box area count; the ROI is normalized
`x0,y0,x1,y1` in `RECORD_ROI` (default `0.18,0.32,0.62,1.0` of the frame).
Toggle detection from the dashboard, the HA switch, or `POST /api/bowl_roi`;
OFF restores default full-frame detection. Edit the ROI box itself by dragging/
resizing it in the camera debug overlay (`POST /api/roi`, persisted in
`state.json` `record_roi`; `{"reset":true}` restores `RECORD_ROI`/default). It
only gates the backend recorder's triggers — PIR still wakes the stock camera.
Stops after 6 s with no cat; long visits split at 300 s; retention removes clips
older than 7 days or beyond 100 clips, oldest first.

While a recording is active, the feeder's green camera LED fades in/out
repeatedly (software PWM via the shim) and returns to its normal steady state
when the clip ends.

### Discord notifications

Set `DISCORD_WEBHOOK_URL` (incoming webhook for a Discord channel) in
`serverfiles/.env` and restart `petivity-local`; optionally set
`DISCORD_RECORDINGS_WEBHOOK_URL` to send clips to a different channel, plus
`DISCORD_BATTERY_LOW_PCT` (default 20) and `DISCORD_ALERT_COOLDOWN` (default
300 s). Leave the URL empty to disable. The server needs outbound HTTPS to
`discord.com`; the feeder itself stays WAN-blocked (notifications are sent
by the backend).

- Alerts on status transitions: **jam**, **tipped over**, **food low/empty**,
  **AC power lost / restored**, **battery low** (while on battery power), and
  dispense fault/failure statuses when reported. Baselines are not alerted and
  repeats are throttled by the cooldown.
- Finished recordings are uploaded to the recordings webhook as MP4
  attachments with duration/size/triggers/cat score. Discord's upload limit is
  10 MB; clips above `DISCORD_MAX_UPLOAD_MB` (default 9) are re-encoded to a
  compact 480p preview that fits, with a note showing the original size.
- Deliveries run on a background thread. `GET /api/state` exposes
  `notifications` status/counters (never the webhook URL); the dashboard has a
  **Notifications** panel with **Send Discord test** (`POST
  /api/notifications/test`).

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

The minimum stock unit is one 1/8-cup copy (≈12 g). A half-size snack of
1/16 cup (≈6 g) is **not** supported by the stock protocol/firmware: the T=15
`num` and `DispenseNow` `portion` fields are parsed as integer counts, zero is
rejected, and the feeder→MCU feed command sends a 16-bit copy count with no
fractional unit. Offering 1/16 cup would require MCU/firmware changes.

## HTTP API / dashboard (`petivity-local` on port 8099)

Open `http://<server-ip>:8099/` for the dashboard:

- Status cards, Live camera (Watch live MJPEG, Stop, Snapshot, Quiet IR
  toggle, Night vision select Auto / On / Off, Bowl ROI detection toggle),
  Recordings gallery, Notifications (Discord status + test), Feed portion
  select in cups, Feed now / Prime / Refresh schedule, 7-day schedule editor,
  recent events, uploads gallery, raw diagnostics.
- **Display settings (⚙ top-right)**: theme picker — **Midnight Purple**
  default (black background with purple accent; green stays for active/ON
  states such as live streaming and toggles ON), plus **Classic Blue**,
  **Ember** and **Ocean** — and a debug checkbox **Show detection zone
  overlay** that draws the active detection zone on the Live camera frame:
  the bowl ROI rectangle when Bowl ROI detection is ON, or a dashed full-frame
  outline when it is OFF. With Bowl ROI detection ON, drag the ROI box to move
  it and drag a corner handle to resize it (normalized, min 5%); releasing
  saves automatically (`POST /api/roi`), applies to the recorder immediately
  and persists in `state.json` (`record_roi`). **Reset ROI to default**
  restores `RECORD_ROI` / the built-in default. Theme/debug preferences persist
  in the browser (`localStorage`); the ROI box is stored server-side.

All routes except `/login`, `/favicon.ico`, minimal `/healthz`,
`/feeder/rtsp/poll` (feeder IPs only) and signed `PUT` upload links require a
session cookie or (GET/HEAD only) HTTP Basic auth; cookie `POST`s also need the
`X-CSRF-Token` header. `PUT /u/<token>/<b>/d2c/<mid>/<ot>/<file>` uploads use
the signed links the backend returns for T=24 requests.

| Method | Path | Purpose |
|---|---|---|
| GET/POST | `/login` | sign-in page; POST verifies credentials and sets session + CSRF cookies |
| POST | `/logout` | end session / clear cookies (CSRF required) |
| GET | `/` | local dashboard |
| GET | `/schedule` | compact schedule editor (embeddable in HA iframe card) |
| GET | `/healthz` | liveness; minimal without auth, details with session/Basic auth |
| GET | `/api/state` | persisted state + live/recorder status + recent recordings |
| GET | `/api/live/status` | live state, MJPEG/native viewers, shim state, fps/errors |
| GET | `/api/live/stream.mjpg` | MJPEG (`multipart/x-mixed-replace`) |
| GET | `/api/live/native.ts` | H.264 passthrough as HTTP MPEG-TS (no re-encode) |
| GET | `/api/live/snapshot.jpg[?fresh=1&timeout=15]` | one JPEG frame; cached up to 300 s unless `fresh=1` forces an RTSP wake |
| GET | `/api/recordings` | recorder status + clip metadata list |
| GET | `/recordings/<file>.mp4` | recorded clip (Range / seeking supported) |
| GET | `/feeder/rtsp/poll?cur=0\|1&ret=N` | feeder shim poll; returns `<rtsp> <quiet_ir> <recording> <night_vision>` e.g. `0 1 0 0` (first int: start/stop RTSP; 4th int 0 auto / 1 on-night / 2 off-day; older shims read only the first integer) |
| GET | `/uploads/<OT>/<file>` | stored uploads |
| POST | `/api/feed` `{"cups": 0.125..0.75}` or `{"portion": 1..6}` | DispenseNow |
| POST | `/api/prime` | Priming |
| POST | `/api/request_shadow` | request schedule shadow |
| POST | `/api/schedule` `{V,TZN,SCH}` or `SCH` | replace whole-week schedule; optional `"skip":true` per entry omits that meal from the feeder payload once (`state.json` `schedule_skips` with `expires_ts` = next occurrence + 60 s in `TZN`); expired skips move to `schedule_pending_restore` and are auto-restored on heartbeat (cleared when the feeder shadow confirms) |
| POST | `/api/notifications/test` | queue a Discord test notification (400 if disabled) |
| POST | `/api/quiet_ir` `{"enabled":true\|false}` | toggle Quiet IR (same setting as the HA switch) |
| POST | `/api/night_vision` `{"mode":"auto"\|"on"\|"off"}` | set Night vision mode (same setting as the HA select) |
| POST | `/api/bowl_roi` `{"enabled":true\|false}` | toggle Bowl ROI detection (ON = bowl area, OFF = default full-frame) |
| POST | `/api/roi` `{"roi":[x0,y0,x1,y1]}` or `{"reset":true}` | update/reset the recorder bowl ROI box (normalized 0..1; persisted in `state.json` `record_roi`; reset falls back to `RECORD_ROI`/default) |

Environment variables (defaults shown): `ENABLE_LIVE_VIDEO=true`,
`FEEDER_RTSP_URL=rtsp://192.0.2.20:554/live/0`, `LIVE_IDLE_STOP=8`,
`LIVE_FPS=24` (1–30), `LIVE_JPEG_QUALITY=76`, `LIVE_MAX_WIDTH=0`,
`LIVE_SHIM_TIMEOUT=5`, `LIVE_SNAPSHOT_CACHE_SECONDS=300`,
`ENABLE_UPLOAD_RESPONDER=true`,
`ENABLE_RECORDING=true`,
`RECORD_MODEL_SPECS=/data/models/yolox_nano.onnx@416,/data/models/yolox_tiny.onnx@416,/data/models/yolox_s.onnx@640`,
`RECORD_CAT_CONFIDENCE=0.06`, `RECORD_DETECT_FPS=2`, `RECORD_STOP_GRACE=6`,
`RECORD_PIR_WATCH=30`, `RECORD_DISPENSE_WATCH=90`,
`RECORD_MIN_CLIP_SECONDS=2`, `RECORD_MAX_CLIP_SECONDS=300`,
`RECORD_RETENTION_DAYS=7`, `RECORD_MAX_CLIPS=100`,
`RECORD_ROI=0.18,0.32,0.62,1.0` (normalized bowl ROI `x0,y0,x1,y1` default/
fallback; manual debug-overlay edits persist in `state.json` `record_roi`),
`DISCORD_WEBHOOK_URL=` (empty = disabled), `DISCORD_RECORDINGS_WEBHOOK_URL=`,
`DISCORD_BATTERY_LOW_PCT=20`, `DISCORD_ALERT_COOLDOWN=300`,
`DISCORD_MAX_UPLOAD_MB=9`, `AUTH_ENABLED=true`, `AUTH_SESSION_HOURS=168`,
`AUTH_IDLE_HOURS=24`, `FEEDER_ALLOWED_IPS=` (defaults to the host in
`FEEDER_RTSP_URL` + loopback), `UPLOAD_TOKEN_SECRET=` (else generated into
`/data/upload_secret`).

## Testing

```bash
python serverfiles/tests/selftest.py
```

Offline self-test (stdlib + paho-mqtt stubbed): JWT/SRF and schedule/portion
validation, upload links, state persistence and next-feed logic, HA discovery
payloads (including the Quiet IR and Bowl ROI switches and Night vision select),
live demand accounting (MJPEG/native/snapshot), recorder trigger/ROI/retention
bookkeeping, one-shot meal skip expiry/restore lifecycle, Discord alert rules +
JSON/multipart webhook delivery against a local test server, password
hashing/sessions/rate limiting/CLI, login/logout/CSRF/Basic auth, signed upload
links and protected-route behavior, and the HTTP API/schedule/recordings/
notifications serving. No feeder or network required.

## Security and privacy

- **Never commit** `.env`, `certs/`, `feeder-push/`, `mosquitto/config/passwd`,
  logs, `state.json`, `live_last.jpg`, uploads, recordings, detector model files,
  device backups or the vendor `feeder` binary.
  The shipped `.gitignore` covers the usual generated paths.
- The feeder's ADB shell is an unauthenticated root vulnerability on the stock
  device — keep it on an isolated IoT VLAN, never forward ADB/RTSP/MQTT ports
  to the internet. Block the feeder's WAN access in your firewall once local
  operation is verified.
- `petivity-local` has a built-in login (scrypt-hashed password in
  `/data/auth.json`, session cookies + CSRF, rate-limited login, signed feeder
  upload links). Keep port 8099 on the LAN only and add HTTPS (reverse proxy or
  TLS listener) if credentials/cookies must be protected on the wire. Port 8883
  accepts anonymous TLS clients inside the tunnel by design (the local broker
  cannot validate the feeder's cloud client certificate); restrict it to the
  feeder's IP.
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
Pillow, OpenCV, NumPy, Mosquitto, Home Assistant, etc.) are not bundled here and
remain under their respective licenses. The YOLOX ONNX detector models fetched
by `scripts/fetch-detector.sh` are from Megvii YOLOX (Apache-2.0) and are not
stored in this repository.

See `docs/PROTOCOL.md` for protocol and reverse-engineering notes.
