#!/usr/bin/env python3
import argparse
import os
import re
import signal
import subprocess
import sys
import time

import yaml

CONFIG_FILE = os.environ.get("CONFIG_FILE", "/config/cameras.yaml")
GO2RTC_CONFIG = "/config/go2rtc.yaml"
GO2RTC_BIN = "/usr/local/bin/go2rtc"
TRACKER = "/app/tracker.py"
WEB = "/app/web.py"
FFMPEG = "/usr/bin/ffmpeg"
MODEL = "/app/yolo11n.onnx"
API = "http://127.0.0.1:1984/api/xiaomi/command"
GO2RTC_API = "http://127.0.0.1:1984"
STOP = False
CHILDREN = {}


def log(msg):
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [supervisor] {msg}", flush=True)


def load_yaml(path):
    with open(path) as f:
        return yaml.safe_load(f) or {}


def did_from_url(url):
    match = re.search(r"[?&]did=([^&]+)", url)
    return match.group(1) if match else None


def validate(cfg, go2rtc):
    errors = []
    warnings = []
    cameras = cfg.get("cameras")
    if not isinstance(cameras, dict) or not cameras:
        errors.append("cameras must be a non-empty mapping")
        return errors, warnings
    xiaomi = cfg.get("xiaomi") or {}
    user = xiaomi.get("user")
    region = xiaomi.get("region")
    if not user or not region:
        errors.append("xiaomi.user and xiaomi.region are required")
    accounts = (go2rtc.get("xiaomi") or {})
    if user and str(user) not in accounts:
        errors.append(f"xiaomi user {user} not found in go2rtc.yaml")
    streams = go2rtc.get("streams") or {}
    ports = {}
    dids = {}
    stream_names = {}
    for label, cam in cameras.items():
        if not isinstance(label, str) or not label or any(c.isspace() for c in label):
            errors.append(f"invalid camera label: {label!r}")
            continue
        if not isinstance(cam, dict):
            errors.append(f"{label}: must be a mapping")
            continue
        for key in ("stream", "did", "port", "home_file"):
            if key not in cam:
                errors.append(f"{label}: missing {key}")
        stream = cam.get("stream")
        did = str(cam.get("did", ""))
        port = cam.get("port")
        home_file = cam.get("home_file")
        if "run_tracking" in cam and not isinstance(cam["run_tracking"], bool):
            errors.append(f"{label}: run_tracking must be true/false")
        if stream:
            if stream in stream_names:
                errors.append(f"{label}: stream {stream} already used by {stream_names[stream]}")
            stream_names[stream] = label
            entry = streams.get(stream)
            if not entry:
                errors.append(f"{label}: stream {stream} not found in go2rtc.yaml")
            else:
                url = entry[0] if isinstance(entry, list) else entry
                if isinstance(url, dict):
                    url = url.get("url", "")
                if did_from_url(str(url)) != did:
                    errors.append(f"{label}: did {did} does not match stream {stream}")
        if port is not None:
            if not isinstance(port, int) or not (1 <= port <= 65535):
                errors.append(f"{label}: invalid port {port}")
            elif port in ports:
                errors.append(f"{label}: port {port} already used by {ports[port]}")
            else:
                ports[port] = label
        if did:
            if did in dids:
                errors.append(f"{label}: did {did} already used by {dids[did]}")
            dids[did] = label
        if home_file:
            if os.path.isabs(home_file) or ".." in str(home_file).split("/"):
                errors.append(f"{label}: home_file must be relative to /config")
            else:
                path = os.path.join("/config", home_file)
                if not os.path.exists(path):
                    warnings.append(f"{label}: home file {path} does not exist yet")
    web = cfg.get("web") or {}
    wport = web.get("port")
    if wport is not None:
        if not isinstance(wport, int) or not (1 <= wport <= 65535):
            errors.append(f"web: invalid port {wport}")
        elif wport in ports:
            errors.append(f"web: port {wport} already used by {ports[wport]}")
    return errors, warnings


def opt(cfg, cam, key, default):
    if key in cam:
        return cam[key]
    defaults = cfg.get("defaults") or {}
    if key in defaults:
        return defaults[key]
    return default


def tracker_args(cfg, label, cam):
    xiaomi = cfg.get("xiaomi") or {}
    stream = cam["stream"]
    home_file = cam["home_file"]
    home_path = home_file if os.path.isabs(home_file) else os.path.join("/config", home_file)
    args = [
        sys.executable, TRACKER,
        "--label", label,
        "--ffmpeg", FFMPEG,
        "--model", MODEL,
        "--stream", f"rtsp://127.0.0.1:8554/{stream}",
        "--stream-name", stream,
        "--api", API,
        "--go2rtc-api", GO2RTC_API,
        "--xiaomi-user", str(xiaomi["user"]),
        "--xiaomi-region", str(xiaomi["region"]),
        "--xiaomi-did", str(cam["did"]),
        "--home-file", home_path,
        "--ort-threads", str(opt(cfg, cam, "ort_threads", 2)),
        "--return-after", str(opt(cfg, cam, "return_after", 45)),
        "--home-tolerance", str(opt(cfg, cam, "home_tolerance", 5)),
        "--home-settle", str(opt(cfg, cam, "home_settle", 4)),
        "--listen", "127.0.0.1",
        "--port", str(cam["port"]),
    ]
    for key, flag in (
        ("fps", "--fps"),
        ("dead_zone", "--dead-zone"),
        ("min_area", "--min-area"),
        ("conf", "--conf"),
        ("max_steps_min", "--max-steps-min"),
        ("h_step", "--h-step"),
        ("v_step", "--v-step"),
    ):
        value = opt(cfg, cam, key, None)
        if value is not None:
            args.extend([flag, str(value)])
    if not cam.get("run_tracking"):
        args.append("--no-autostart")
    return args


def spawn_tracker(cfg, label, cam):
    args = tracker_args(cfg, label, cam)
    mode = "tracking" if cam.get("run_tracking") else "standby"
    log(f"starting tracker {label} port {cam['port']} stream {cam['stream']} ({mode})")
    return subprocess.Popen(args)


def spawn_go2rtc():
    log("starting go2rtc")
    return subprocess.Popen([GO2RTC_BIN, "-config", GO2RTC_CONFIG])


def spawn_web(cfg):
    web = cfg.get("web") or {}
    listen = web.get("listen", "0.0.0.0")
    port = int(web.get("port", 31456))
    log(f"starting web ui on http://{listen}:{port}")
    return subprocess.Popen([
        sys.executable, WEB,
        "--config", CONFIG_FILE,
        "--listen", str(listen),
        "--port", str(port),
    ])


def stop_child(proc, name):
    if proc is None or proc.poll() is not None:
        return
    log(f"stopping {name}")
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def handle_signal(signum, frame):
    global STOP
    STOP = True


def check():
    cfg = load_yaml(CONFIG_FILE)
    go2rtc = load_yaml(GO2RTC_CONFIG)
    errors, warnings = validate(cfg, go2rtc)
    for warning in warnings:
        log(f"warning: {warning}")
    for error in errors:
        log(f"error: {error}")
    cameras = cfg.get("cameras") or {}
    log(f"config: {CONFIG_FILE}")
    for label, cam in cameras.items():
        mode = "tracking" if cam.get("run_tracking") else "standby"
        log(f"{label}: port={cam.get('port')} stream={cam.get('stream')} startup={mode}")
    web = cfg.get("web") or {}
    log(f"web: listen={web.get('listen', '0.0.0.0')} port={web.get('port', 31456)}")
    return 0 if not errors else 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check:
        return check()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    cfg = load_yaml(CONFIG_FILE)
    go2rtc_cfg = load_yaml(GO2RTC_CONFIG)
    errors, warnings = validate(cfg, go2rtc_cfg)
    for warning in warnings:
        log(f"warning: {warning}")
    if errors:
        for error in errors:
            log(f"error: {error}")
        return 1

    cameras = cfg.get("cameras") or {}
    go = spawn_go2rtc()
    CHILDREN["go2rtc"] = {"proc": go, "backoff": 5, "next": 0.0, "started": time.time()}

    for label, cam in cameras.items():
        proc = spawn_tracker(cfg, label, cam)
        CHILDREN[label] = {"proc": proc, "backoff": 5, "next": 0.0, "started": time.time()}

    web = spawn_web(cfg)
    CHILDREN["web"] = {"proc": web, "backoff": 5, "next": 0.0, "started": time.time()}

    try:
        while not STOP:
            time.sleep(1)
            now = time.time()
            for name, info in list(CHILDREN.items()):
                proc = info["proc"]
                if proc is None:
                    continue
                if proc.poll() is None:
                    continue
                runtime = now - info["started"]
                log(f"{name} exited with code {proc.returncode} after {runtime:.0f}s")
                if runtime < 60:
                    info["backoff"] = min(info["backoff"] * 2, 60)
                else:
                    info["backoff"] = 5
                info["next"] = now + info["backoff"]
                info["proc"] = None
            now = time.time()
            for name, info in list(CHILDREN.items()):
                if info["proc"] is not None:
                    continue
                if now < info["next"]:
                    continue
                if name == "go2rtc":
                    info["proc"] = spawn_go2rtc()
                elif name == "web":
                    info["proc"] = spawn_web(cfg)
                else:
                    info["proc"] = spawn_tracker(cfg, name, cameras[name])
                info["started"] = time.time()
    finally:
        for name, info in CHILDREN.items():
            stop_child(info["proc"], name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
