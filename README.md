# Mi Camera Object Tracking

A self-hosted object-tracking service for Xiaomi PTZ cameras, running on **stock firmware** with no flashing. The camera is discovered and streamed through a patched `go2rtc`, a YOLO11 detector decides where the person is, and relative PTZ commands keep the subject centred. When nobody is in view for a configurable period, the camera returns to a saved default position.

The service runs in Docker, is configured entirely from YAML, and supports multiple cameras with per-camera APIs.

---

## Table of contents

- [Overview](#overview)
- [Features](#features)
- [How it works](#how-it-works)
- [Hardware and software requirements](#hardware-and-software-requirements)
- [Repository layout](#repository-layout)
- [Quick start](#quick-start)
- [Configuration reference](#configuration-reference)
- [API specification](#api-specification)
- [Operations](#operations)
- [Storage and retention](#storage-and-retention)
- [Security](#security)
- [Troubleshooting](#troubleshooting)
- [References and credits](#references-and-credits)
- [Licensing](#licensing)

---

## Overview

Mi Camera Object Tracking turns a Xiaomi PTZ camera into a local, closed-loop tracking camera:

```
Xiaomi camera
    │  encrypted Xiaomi P2P / MISS over the LAN
    ▼
go2rtc (patched Xiaomi build)
    │  RTSP (127.0.0.1)
    ▼
tracker
    ├─ ffmpeg: decode frames
    ├─ YOLO11n: detect people
    ├─ controller: dead zone + settle time
    └─ HTTP: POST /api/xiaomi/command (MISS 0x112)
             │
             ▼
        go2rtc → camera motors
```

Key properties:

- **No flashing, no firmware changes.** The stock camera protocol is used.
- **Video stays on the LAN.** The Xiaomi cloud is used only for the initial key exchange.
- **No frame storage.** Frames live in RAM; nothing is written to disk.
- **Per-camera APIs** for status, start/stop, and default-position management.
- **Standby by default** for cameras that do not start tracking at boot: no model loaded, no stream, no CPU usage beyond the API server.

The reference hardware is a **Xiaomi 360° Home Security Camera 1080p 2i** (model `MJSXJ10CM`, internal model `chuangmi.camera.026c05`). Other Xiaomi PTZ models supported by `go2rtc` may work, but PTZ direction and step-size behaviour should be verified.

---

## Features

- Stock-firmware Xiaomi RTSP/PTZ integration.
- Person detection with YOLO11n (COCO class `person`).
- Tracks the largest / nearest person with IoU continuity.
- Configurable dead zone, settle time, and movement budget.
- Returns to a saved default PTZ position after 30–60 seconds without a person (default: 45 s).
- Per-camera `run_tracking` startup policy.
- API start/stop; `/stop` releases the model and returns to standby.
- Automatic camera-IP refresh after DHCP changes.
- Multi-camera supervisor with restart-on-crash.
- Docker deployment with log rotation and a mounted config directory.
- Secrets are never baked into the image or committed to git.

---

## How it works

### 1. Stream acquisition

`go2rtc` logs into the Xiaomi account once, uses the Xiaomi cloud to exchange keys, and then pulls the camera's encrypted P2P stream locally. It exposes the result as standard RTSP:

```
rtsp://127.0.0.1:8554/<stream>
```

The cloud is not in the video path after the key exchange.

### 2. Detection

The tracker runs `ffmpeg` as a subprocess and reads letterboxed 640×640 RGB frames at a configurable frame rate (default 4 fps). YOLO11n runs through ONNX Runtime.

Only the `person` class is considered. Detections smaller than `min_area` are ignored so distant background people do not move the camera. The largest matching person is preferred; once a target exists, the detector prefers the detection with the highest IoU with the previous box.

### 3. Control loop

For the selected target, the tracker computes the normalised offset from frame centre:

- `ex = centre_x - 0.5`
- `ey = centre_y - 0.5`

If either absolute offset exceeds `dead_zone` (default `0.12`), the controller sends one PTZ step in the axis with the larger error. After every command it waits `settle` seconds (default `2.0`) before deciding again.

PTZ commands use MISS opcode `0x112`:

| Operation | Direction |
|---|---|
| `1` | left |
| `2` | right |
| `3` | up |
| `4` | down |

The camera replies with `{"ret":0,"angle":N,"elevation":M}`. Those values are the position feedback used by the default-position logic.

There is **no absolute-goto command** in the Xiaomi protocol. The default position is reached by stepping until the reported angle/elevation are within `home_tolerance` (default `5°`).

A movement budget limits how many steps can be sent per minute (default `20`).

### 4. Default position / home

- The user positions the camera (for example in Mi Home), freezes tracking with `POST /hold`, and calls `POST /home/set`.
- The tracker probes the current position with a small right/left step pair, saves the resulting angle/elevation into the camera's JSON file, and then `/release` resumes tracking.
- When no person is detected for `return_after` seconds (default `45`), the tracker steps back to the stored angle/elevation.
- If a person appears during the return, normal tracking resumes.
- `POST /home/goto` forces a return even while people are present.
- `POST /home/read` returns the current coordinates without changing the saved default.

The default position is stored per camera in `/config/<home_file>` (for example `livingroom.json`). These JSON files are runtime state and are ignored by git.

### 5. Camera IP changes

Cameras on DHCP can change IP. At the start of every stream cycle (startup and each reconnect), the tracker:

1. asks the local `go2rtc` API for the account's device list;
2. finds the camera's current IP by its `did`;
3. rewrites every `go2rtc` stream carrying that `did` (preserving query parameters such as `subtype=1`);
4. persists the change to the mounted `config/go2rtc.yaml`.

Recovery after an IP change is typically 15–20 seconds (stream timeout + reconnect delay). If the cloud lookup fails, the tracker logs the failure, keeps the existing URL, and retries on the next cycle.

### 6. Startup, standby, and API toggling

The supervisor starts one tracker process per camera defined in `cameras.yaml`:

- `run_tracking: true` → the tracker starts tracking immediately.
- `run_tracking: false` → the tracker starts with `--no-autostart`: the HTTP API is available, but no model is loaded and no stream is opened.

A standby process uses roughly **26 MB** of RAM and no CPU beyond the API server.

`POST /start` loads the model, opens the stream, and begins tracking. `POST /stop` stops the worker and **re-executes the tracker into a fresh standby process**, releasing the model and native libraries. Measured memory returns to ~26 MB.

`run_tracking` is only the startup decision. After startup, use the API to start or stop each camera.

---

## Hardware and software requirements

- Linux host on the same LAN as the camera.
- Docker Engine with Docker Compose.
- A Xiaomi account with the camera paired in Mi Home.
- A Xiaomi cloud token for `go2rtc` (see [Secrets](#secrets)).
- Open network access to the Xiaomi cloud for the initial key exchange.
- Host networking (the compose file uses `network_mode: host`) for Xiaomi P2P and localhost RTSP.

Tested on an x86_64 host with 4 cores and 7.7 GB RAM, running two trackers alongside other containers. Expect roughly 2 CPU cores per actively tracking camera at the default settings.

---

## Repository layout

```
.
├── Dockerfile
├── docker-compose.yml
├── entrypoint.sh           # execs supervisor.py
├── supervisor.py           # validates config, starts go2rtc + trackers, restarts crashes
├── tracker.py              # detector, controller, per-camera HTTP API
├── go2rtc                  # patched go2rtc binary (linux/amd64)
├── yolo11n.onnx            # YOLO11n detection model
├── .dockerignore
├── .gitignore
└── config/
    ├── cameras.example.yaml # template (tracked)
    ├── cameras.yaml        # local registry (gitignored)
    ├── go2rtc.example.yaml # template (tracked)
    ├── go2rtc.yaml         # real config with Xiaomi token (gitignored)
    ├── livingroom.json     # runtime home position (gitignored)
    └── bedroom.json        # runtime home position (gitignored)
```

The Docker image contains the tracker, model, and `go2rtc` binary. The `config/` directory is mounted at runtime and is excluded from the image, so the Xiaomi token never enters an image layer.

---

## Quick start

### 1. Prepare the go2rtc config (secret)

The real `config/go2rtc.yaml` contains the Xiaomi cloud token and is **not committed**.

Copy the template:

```bash
cp config/go2rtc.example.yaml config/go2rtc.yaml
```

Fill in:

- your Xiaomi account ID and cloud token under `xiaomi:`;
- each camera stream URL (`xiaomi://<user>:<region>@<camera-ip>?did=<did>&model=<model>`);
- optional `subtype=1` variants for lower-resolution streams.

You can obtain the token by running the patched `go2rtc` locally and using its WebUI:

```
Add → Xiaomi → log in with the Xiaomi account
```

The patched build writes the token into its config. Alternatively use the token-extractor tool referenced below.

### 2. Configure cameras

Copy the template and edit the local copy:

```bash
cp config/cameras.example.yaml config/cameras.yaml
```

`config/cameras.yaml` is gitignored. Fill in your account and camera values:

```yaml
xiaomi:
  user: "<XIAOMI_USER_ID>"
  region: "<REGION>"

defaults:
  ort_threads: 2
  return_after: 45
  home_tolerance: 5
  home_settle: 4

cameras:
  livingroom:
    run_tracking: true
    stream: cam34
    did: "<CAMERA_DID>"
    port: 8099
    home_file: livingroom.json
  bedroom:
    run_tracking: false
    stream: cam35
    did: "<CAMERA_DID>"
    port: 8100
    home_file: bedroom.json
```

- `stream` must exist in `go2rtc.yaml`, and its `did=` must match this entry.
- `port` is the local API port for this camera.
- `run_tracking` only controls startup; the API can start/stop later.

### 3. Run

```bash
docker compose up -d --build
docker compose logs -f
```

### 4. Set default positions

For each camera:

```bash
# Freeze tracking while you position the camera in Mi Home
curl -X POST http://127.0.0.1:8099/hold

# Optional: read the current coordinates
curl -X POST http://127.0.0.1:8099/home/read

# Save the current position as the default
curl -X POST http://127.0.0.1:8099/home/set

# Resume tracking
curl -X POST http://127.0.0.1:8099/release
```

Use the corresponding port for each camera (`8099`, `8100`, …).

---

## Live view

The cameras stream **HEVC (H.265)**. Most browsers cannot play HEVC over WebRTC/MSE, which shows up as a black player even though the stream is healthy.

go2rtc is configured with H.264 transcode streams for browser playback:

- Living room: `http://127.0.0.1:1984/stream.html?src=cam34_h264`
- Bedroom: `http://127.0.0.1:1984/stream.html?src=cam35_h264`

These transcode on demand (CPU cost while someone is watching) and work in normal desktop/mobile browsers. The underlying go2rtc API and WebUI are documented in the [go2rtc API reference](https://github.com/AlexxIT/go2rtc#api).

Native HEVC:

```
rtsp://127.0.0.1:8554/cam34
rtsp://127.0.0.1:8554/cam35
```

Use VLC, ffplay, or another HEVC-capable player:

```bash
ffplay -rtsp_transport tcp rtsp://127.0.0.1:8554/cam34
```

Single snapshot:

```bash
curl -o snap.jpg "http://127.0.0.1:1984/api/frame.jpeg?src=cam34"
```

The API, WebUI, and RTSP are bound to `127.0.0.1`. For viewing from another machine, tunnel the ports:

```bash
ssh -L 1984:127.0.0.1:1984 -L 8554:127.0.0.1:8554 user@host
```

`cam34_h264` / `cam35_h264` are defined in `config/go2rtc.yaml` (and the example).

## Configuration reference

### `config/cameras.yaml` (local, gitignored)

Copy from `config/cameras.example.yaml`; the real file is never committed.

| Key | Type | Required | Description |
|---|---|---|---|
| `xiaomi.user` | string | yes | Xiaomi account ID used by `go2rtc`. |
| `xiaomi.region` | string | yes | Xiaomi cloud region (`i2` for India, `sg`, `us`, `de`, `ru`, …). |
| `defaults.ort_threads` | int | no | ONNX Runtime intra-op threads per tracker (default `2`). |
| `defaults.return_after` | seconds | no | No-person time before returning home (default `45`). |
| `defaults.home_tolerance` | degrees | no | Acceptable angle/elevation error for "home" (default `5`). |
| `defaults.home_settle` | seconds | no | Wait after each home probe/step (default `4`). |
| `cameras.<label>` | mapping | yes | One entry per camera. The key is the label used in logs and status. |
| `run_tracking` | bool | no | Start tracking at process startup (default `false`). |
| `stream` | string | yes | `go2rtc` stream name. |
| `did` | string | yes | Xiaomi device ID; must match the stream URL. |
| `port` | int | yes | Local API port. Must be unique. |
| `home_file` | string | yes | JSON file under `/config` for the saved default. |
| `ort_threads` | int | no | Per-camera override of `defaults.ort_threads`. |
| `return_after` | seconds | no | Per-camera override. |
| `home_tolerance` | degrees | no | Per-camera override. |
| `home_settle` | seconds | no | Per-camera override. |
| `fps` | float | no | Frame rate for the tracker's ffmpeg reader (default `4`). |
| `dead_zone` | float | no | Normalised centre dead zone (default `0.12`). |
| `min_area` | float | no | Minimum person box area as a fraction of the frame (default `0.01`). |
| `conf` | float | no | Detection confidence threshold (default `0.30`). |
| `max_steps_min` | int | no | Maximum PTZ steps per minute (default `20`). |

Validation performed by the supervisor:

- required fields present;
- unique ports, DIDs, and stream names;
- `port` in range;
- `home_file` is relative to `/config` and cannot traverse;
- `stream` exists in `go2rtc.yaml`;
- the stream URL's `did=` matches the camera's `did`;
- `xiaomi.user` exists in `go2rtc.yaml`'s `xiaomi:` block.

Unknown top-level fields are ignored. A missing `run_tracking` means `false`.

### `config/go2rtc.yaml`

This file is gitignored because it contains the Xiaomi cloud token. A template is provided at `config/go2rtc.example.yaml`.

Minimal shape:

```yaml
api:
  listen: "127.0.0.1:1984"
rtsp:
  listen: "127.0.0.1:8554"
webrtc:
  listen: ":8555"
log:
  level: info

xiaomi:
  "<XIAOMI_USER_ID>": "<XIAOMI_CLOUD_TOKEN>"

streams:
  cam34:
    - xiaomi://<XIAOMI_USER_ID>:<REGION>@<CAMERA_IP>?did=<CAMERA_DID>&model=<CAMERA_MODEL>
  cam34sub:
    - xiaomi://<XIAOMI_USER_ID>:<REGION>@<CAMERA_IP>?did=<CAMERA_DID>&model=<CAMERA_MODEL>&subtype=1
```

---

## API specification

Each camera exposes its own HTTP API on `127.0.0.1:<port>` (ports come from `cameras.yaml`).

This section documents the tracker API. For the underlying go2rtc HTTP API (streams, frame snapshots, WebUI, WebRTC), see the [go2rtc API documentation](https://github.com/AlexxIT/go2rtc#api).

All endpoints accept both `GET` and `POST`. Use `POST` for actions.

The API is **not authenticated** and is bound to `127.0.0.1`. Access it from another machine with an SSH tunnel:

```bash
ssh -L 8099:127.0.0.1:8099 user@host
```

### Status object

`GET /status` returns:

```json
{
  "label": "livingroom",
  "state": "running",
  "reason": "",
  "paused": false,
  "dry_run": false,
  "frames": 1234,
  "detections": 890,
  "moves_total": 42,
  "last_target": [0.42, 0.31, 0.15, 0.38],
  "last_error": [0.03, -0.02],
  "last_move_at": 1793725111.6,
  "last_seen_at": 1793725178.2,
  "stream_ip": "192.168.1.41",
  "angle": 74,
  "elevation": 47,
  "home": {"angle": 74, "elevation": 47},
  "returning": false,
  "hold": false
}
```

| Field | Meaning |
|---|---|
| `state` | `running`, `paused`, `reconnecting`, or `stopping`. |
| `reason` | Last stop reason, when applicable. |
| `paused` | `true` when the tracker is on standby. |
| `last_target` | Last person box as normalised `[x, y, w, h]` in the camera frame. |
| `last_error` | Last normalised centre error `[ex, ey]`. |
| `last_move_at`, `last_seen_at` | Unix epoch seconds. |
| `stream_ip` | Camera IP last resolved by the IP refresh. |
| `angle`, `elevation` | Last known PTZ position (degrees), or `null`. |
| `home` | Saved default position, or `null`. |
| `returning` | A return-to-home sequence is in progress. |
| `hold` | Tracking moves are frozen by `/hold`. |

### Endpoints

| Method | Path | Description |
|---|---|---|
| `GET` | `/status` | Current status object. |
| `POST` | `/start` | Start tracking. Loads the model if on standby. |
| `POST` | `/stop` | Stop tracking and return to standby. Releases the model and libraries by re-execing the tracker. |
| `POST` | `/hold` | Freeze PTZ moves; detection continues. |
| `POST` | `/release` | Resume PTZ moves. |
| `GET` | `/home` | Current coordinates and saved default. |
| `POST` | `/home/read` | Probe and return the current `angle`/`elevation` without saving. |
| `POST` | `/home/set` | Probe and save the current position as the default. |
| `POST` | `/home/goto` | Force a return to the saved default, even if people are present. |

#### `POST /start`

Loads the model (first start), opens the RTSP stream, and enables the control loop.

```bash
curl -X POST http://127.0.0.1:8099/start
```

Response:

```json
{"started": true, "status": { ... }}
```

`started` is `false` if the tracker was already running; the request still clears a pause.

#### `POST /stop`

Stops the worker, closes the stream, and re-execs the process into standby. The same PID is kept, so the supervisor does not treat this as a crash.

```bash
curl -X POST http://127.0.0.1:8099/stop
```

Response: `{"status": { ... }}` with `state: "paused"`.

The API is briefly unavailable (under one second) while the process re-execs.

#### `POST /hold` and `POST /release`

```bash
curl -X POST http://127.0.0.1:8099/hold
# position the camera in Mi Home
curl -X POST http://127.0.0.1:8099/home/set
curl -X POST http://127.0.0.1:8099/release
```

#### `GET /home`

```json
{"angle": 74, "elevation": 47, "home": {"angle": 74, "elevation": 47}, "returning": false}
```

#### `POST /home/read`

Probes with a small right/left step pair and returns the current position. The camera moves briefly (a few degrees) and returns.

```bash
curl -X POST http://127.0.0.1:8099/home/read
```

```json
{"ok": true, "info": {"angle": 74, "elevation": 47}}
```

#### `POST /home/set`

Same probe, then saves the resulting position to the camera's `home_file`. Requires the tracker process to be running (not standby).

```json
{"ok": true, "info": {"angle": 74, "elevation": 47}}
```

#### `POST /home/goto`

Forces a return to the saved default even while people are present. Returns `409` if no home is set.

```json
{"goto": true, "home": {"angle": 74, "elevation": 47}}
```

### Errors

| Code | Meaning |
|---|---|
| `409` | `/home/*` called while the tracker is on standby, or `/home/goto` without a saved home. |
| `500` | PTZ command failed or the model could not be loaded. |

---

## Operations

### Logs

```bash
docker compose logs -f
```

Each tracker prefixes log lines with its label:

```
[livingroom] move op=2 ex=+0.24 ey=-0.03
[bedroom] home reached
```

The supervisor logs starts, exits, restarts, and config validation:

```
[supervisor] starting tracker livingroom port 8099 stream cam34 (tracking)
[supervisor] starting tracker bedroom port 8100 stream cam35 (standby)
```

### Validate configuration without starting

```bash
docker compose run --rm --entrypoint python3 tracker /app/supervisor.py --check
```

### Change startup behavior

Edit `run_tracking` in `config/cameras.yaml`, then:

```bash
docker compose up -d
```

### Memory and CPU

| State | Approx. RSS |
|---|---|
| Standby (API only) | ~26 MB |
| Tracking | ~170 MB per camera |

A standby process has no model, no ffmpeg, and no stream. CPU is effectively idle.

### Restart behavior

- The supervisor restarts a crashed tracker with exponential backoff (5–60 s).
- If `go2rtc` exits, it is restarted; trackers reconnect.
- A manually stopped (`/stop`) camera stays on standby until `/start`.
- On a crash restart, the supervisor reapplies the YAML `run_tracking` startup value.

### Camera IP changes

Handled automatically at each cycle. To force a refresh, restart the container or stop/start the camera tracker.

### Publishing

The repository is initialized on `main`. To publish:

```bash
git add .
git commit -m "Initial commit"
git remote add origin <repository-url>
git push -u origin main
```

---

## Storage and retention

The tracker writes **no frames to disk**:

- ffmpeg writes raw frames to a pipe;
- the tracker keeps only the latest frame in RAM;
- tensors are transient.

Persistent files:

| Path | Purpose | Growth |
|---|---|---|
| `config/go2rtc.yaml` | Xiaomi streams/token; rewritten on IP change | Tiny |
| `config/<camera>.json` | Saved default position | Tiny |
| Docker logs | stdout/stderr | Capped at 10 MB × 3 files by compose |

The camera's own SMB/NAS recordings are managed by the camera and are separate from this service.

---

## Security

- The Xiaomi cloud token lives only in `config/go2rtc.yaml`, which is **gitignored** and mounted at runtime.
- `config/` is excluded from the Docker build context, so the token is never baked into an image.
- The tracking APIs bind to `127.0.0.1`; use SSH tunnels for remote access.
- The Xiaomi cloud is used only for the initial key exchange; video stays on the LAN.
- The patched `go2rtc` build is unofficial. See the upstream and fork repositories below.
- `config/cameras.yaml` contains the Xiaomi account ID, region, camera DIDs, labels, and ports. It is **gitignored**; the tracked `config/cameras.example.yaml` contains placeholders only. Never commit the real file.

### Git credentials

This repository resets any global credential helper and then uses an in-memory cache:

```bash
git config --local credential.helper ""
git config --local --add credential.helper "cache --timeout=3600"
```

The empty value clears a global `store`/manager helper for this repository only. Git then prompts for your username and token/password and caches them for one hour. For HTTPS remotes, use a personal access token as the password.

To force a prompt on every operation, keep only the empty helper:

```bash
git config --local credential.helper ""
```

Ignored secrets and runtime state:

- `config/go2rtc.yaml` — Xiaomi cloud token.
- `config/cameras.yaml` — account/device identifiers.
- `config/*.json` — saved home positions.
- `.env`, logs, Python caches.

---

## Troubleshooting

### Camera not connecting

- Verify the token in `config/go2rtc.yaml`.
- Check `docker compose logs` for `go2rtc` errors.
- Confirm the camera IP and `did` in `go2rtc.yaml` and `cameras.yaml`.
- The IP refresh runs on each reconnect; if the cloud lookup fails, the old URL is kept.

### Token expired or invalid

Re-authenticate with the patched `go2rtc` WebUI or the token extractor, then update `config/go2rtc.yaml` and restart.

### Camera detected but does not move

- Check `/status` for `last_target` and `last_error`.
- Confirm `dead_zone`; small offsets are intentionally ignored.
- Confirm PTZ direction mapping for your model (the 2i uses `1` left, `2` right, `3` up, `4` down).
- Verify the camera is not being held by another client.

### Tracking is slow

- Lower `fps` or increase `dead_zone`.
- The phone-class CPU used in early development ran ~1.5 fps; a desktop host is faster.
- `ort_threads` controls inference parallelism.

### `/stop` briefly refuses connections

The tracker re-execs into standby to release the model; the API is unavailable for under a second. Retry after a moment.

### High host load

Each tracking camera decodes 1080p HEVC and runs YOLO11n. Reduce `fps`, run fewer cameras, or increase host CPU. Standby cameras cost almost nothing.

### Port already in use

Each camera needs a unique `port`. Ports `1984`, `8554`, and `8555` are used internally by `go2rtc`.

---

## References and credits

- **go2rtc** — https://github.com/AlexxIT/go2rtc
  - HTTP API documentation — https://github.com/AlexxIT/go2rtc#api
  - Xiaomi source documentation — https://go2rtc.org/internal/xiaomi/
- **Patched Xiaomi control build** — https://github.com/moguennouni/homebridge-xiaomi-go2rtc
  (`go2rtc-xiaomi-control`, MISS command endpoint and reply handling)
  - Control API documentation — https://github.com/moguennouni/homebridge-xiaomi-go2rtc/blob/main/go2rtc-xiaomi-control/README.md
- **YOLO11 / Ultralytics** — https://github.com/ultralytics/ultralytics
  (`yolo11n.onnx` from the v8.3.0 assets release)
- **Xiaomi cloud token extractor** — https://github.com/PiotrMachowski/Xiaomi-cloud-tokens-extractor
  (alternative to the go2rtc WebUI login)
- **Reference build and measurements** — https://blog.shravanrevanna.me/reverse-engineering-a-xiaomi-camera-into-a-self-tracking-robot
  (stock-firmware RTSP, relative PTZ, 0.5 Hz control, dead zone / settle reasoning)
- **go2rtc Xiaomi camera support list** — https://github.com/AlexxIT/go2rtc/issues/1982

### Why relative PTZ

The Xiaomi MISS protocol exposes relative motor steps, not an absolute goto. The tracker therefore uses the camera's own angle/elevation replies as feedback and steps toward the saved default. Step size differs by axis (pan is smaller than tilt on the reference model).

### Why a supervisor

The supervisor validates the registry, starts `go2rtc` and one tracker per camera, and restarts only the failed child. It also keeps standby cameras alive with their APIs available while the model is unloaded.

---

## Licensing

- `go2rtc` is MIT licensed; see the upstream repository and the license shipped with the binary.
- The patched `go2rtc-xiaomi-control` build is an unofficial fork; see its repository for notices.
- YOLO11 and the exported model are subject to Ultralytics' licensing terms. Review them before redistribution or commercial use.
- The tracker, supervisor, and documentation in this repository are provided as-is for personal/self-hosted use.
