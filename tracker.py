#!/usr/bin/env python3
import argparse
import faulthandler
import gc
import io
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

faulthandler.register(signal.SIGUSR1)

np = None
ort = None
try:
    from PIL import Image
except Exception:
    Image = None


def load_ml():
    global np, ort
    if np is None:
        import numpy as numpy
        np = numpy
    if ort is None:
        import onnxruntime as onnxruntime
        ort = onnxruntime


INPUT = 640
PAUSED = threading.Event()
PAUSED.set()
HOME_SETTING = threading.Event()
HOLD = threading.Event()
FORCE_HOME = threading.Event()
PTZ_LOCK = threading.Lock()
LOCK = threading.Lock()
WORKER = None
LABEL = ""
LAST_CMD_AT = 0.0
LATEST_FRAME = None
LATEST_FRAME_TS = 0.0
FRAME_LOCK = threading.Lock()
SNAP_LOCK = threading.Lock()
SNAP_CACHE = (0.0, None)
STATE = {
    "label": "",
    "state": "paused",
    "reason": "",
    "paused": True,
    "dry_run": False,
    "frames": 0,
    "detections": 0,
    "moves_total": 0,
    "last_target": None,
    "last_error": None,
    "last_move_at": None,
    "last_seen_at": None,
    "stream_ip": None,
    "angle": None,
    "elevation": None,
    "position_ts": None,
    "position_source": None,
    "home": None,
    "returning": False,
    "hold": False,
}


def now():
    return time.time()


def log(msg):
    prefix = f"[{LABEL}] " if LABEL else ""
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {prefix}{msg}", flush=True)


def latest_snapshot():
    global SNAP_CACHE
    if Image is None:
        return None, "pillow not installed"
    with FRAME_LOCK:
        frame, ts = LATEST_FRAME, LATEST_FRAME_TS
    if frame is None or now() - ts > 3.0:
        return None, "no frame"
    with SNAP_LOCK:
        cache_ts, cache = SNAP_CACHE
        if cache is None or cache_ts != ts:
            buf = io.BytesIO()
            try:
                Image.fromarray(frame).save(buf, format="JPEG", quality=72)
            except Exception as exc:
                return None, f"encode failed: {exc}"
            cache = buf.getvalue()
            SNAP_CACHE = (ts, cache)
    return cache, None


def set_state(state, reason=""):
    with LOCK:
        STATE["state"] = state
        STATE["reason"] = reason


class PositionFeed(threading.Thread):
    """Follow the camera's motor-event stream so STATE tracks the real position
    even when the tracker sends no PTZ command (while held, or when the camera
    is moved from the Mi Home app)."""

    def __init__(self, cfg):
        super().__init__(daemon=True)
        self.cfg = cfg

    def run(self):
        url = (
            f"{self.cfg.go2rtc_api}/api/xiaomi/motion"
            f"?src={urllib.parse.quote(self.cfg.stream_name)}"
        )
        while True:
            try:
                with urllib.request.urlopen(url, timeout=120) as resp:
                    for raw in resp:
                        line = raw.decode("utf-8", "replace").strip()
                        if line.startswith("data:"):
                            self._apply(line[5:].strip())
            except Exception:
                pass
            time.sleep(2)

    def _apply(self, payload):
        # Ignore the echo of our own command while its compensated state stands.
        if not payload or now() - LAST_CMD_AT < max(2.0, self.cfg.settle):
            return
        try:
            text = json.loads(payload).get("text") or ""
        except Exception:
            return
        match = re.search(r'"angle":\s*(-?\d+).*"elevation":\s*(-?\d+)', text)
        if not match:
            return
        with LOCK:
            STATE["angle"] = int(match.group(1))
            STATE["elevation"] = int(match.group(2))
            STATE["position_ts"] = now()
            STATE["position_source"] = "feed"


def exec_standby():
    args = [sys.executable, os.path.abspath(__file__)] + sys.argv[1:]
    if "--no-autostart" not in args:
        args.append("--no-autostart")
    os.execv(sys.executable, args)


def get_json(url):
    with urllib.request.urlopen(url, timeout=20) as resp:
        return json.loads(resp.read().decode())


def refresh_stream_ip(cfg):
    try:
        devices = get_json(
            f"{cfg.go2rtc_api}/api/xiaomi?id={urllib.parse.quote(cfg.xiaomi_user)}"
            f"&region={urllib.parse.quote(cfg.xiaomi_region)}"
        )
        ip = None
        for src in devices.get("sources", []):
            if f"did={cfg.xiaomi_did}" in src.get("url", ""):
                ip = urllib.parse.urlparse(src["url"]).hostname
                break
        if not ip:
            log("ip refresh: device not found")
            return
        with LOCK:
            STATE["stream_ip"] = ip
        streams = get_json(f"{cfg.go2rtc_api}/api/streams")
        for name, info in streams.items():
            for prod in info.get("producers") or []:
                raw = prod.get("url", "")
                if not raw.startswith("xiaomi://") or f"did={cfg.xiaomi_did}" not in raw:
                    continue
                parsed = urllib.parse.urlparse(raw)
                if parsed.hostname == ip:
                    continue
                netloc = parsed.netloc.replace(parsed.hostname, ip, 1)
                new = parsed._replace(netloc=netloc).geturl()
                url = (f"{cfg.go2rtc_api}/api/streams?name={urllib.parse.quote(name)}"
                       f"&src={urllib.parse.quote(new, safe='')}")
                urllib.request.urlopen(urllib.request.Request(url, method="PUT"), timeout=20).read()
                log(f"ip refresh: {name} -> {ip}")
    except Exception as exc:
        log(f"ip refresh failed: {exc}")


class Reader(threading.Thread):
    def __init__(self, url, fps, ffmpeg):
        super().__init__(daemon=True)
        self.url = url
        self.fps = fps
        self.ffmpeg = ffmpeg
        self.frame = None
        self.ts = 0.0
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.proc = None

    def run(self):
        global LATEST_FRAME, LATEST_FRAME_TS
        size = INPUT * INPUT * 3
        vf = (f"fps={self.fps},scale={INPUT}:{INPUT}:force_original_aspect_ratio=decrease,"
              f"pad={INPUT}:{INPUT}:(ow-iw)/2:(oh-ih)/2")
        while not self.stopped.is_set():
            if self.proc is None:
                cmd = [
                    self.ffmpeg, "-loglevel", "error", "-rtsp_transport", "tcp",
                    "-i", self.url, "-an", "-sn", "-vf", vf,
                    "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
                ]
                try:
                    self.proc = subprocess.Popen(
                        cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    )
                except Exception as exc:
                    log(f"reader start failed: {exc}")
                    time.sleep(2)
                    continue
            buf = self.proc.stdout.read(size)
            if not buf or len(buf) < size:
                self._close()
                time.sleep(1)
                continue
            frame = np.frombuffer(buf, dtype=np.uint8).reshape(INPUT, INPUT, 3)
            ts = now()
            with self.lock:
                self.frame = frame
                self.ts = ts
            with FRAME_LOCK:
                LATEST_FRAME = frame
                LATEST_FRAME_TS = ts

    def _close(self):
        if self.proc is not None:
            try:
                self.proc.kill()
            except Exception:
                pass
            self.proc = None

    def latest(self):
        with self.lock:
            return self.frame, self.ts

    def stop(self):
        self.stopped.set()
        self._close()


def iou(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    x1, y1 = max(ax, bx), max(ay, by)
    x2, y2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    union = aw * ah + bw * bh - inter
    return inter / union if union else 0.0


def nms(boxes, scores, thr=0.45):
    order = np.argsort(scores)[::-1]
    keep = []
    while order.size:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        rest = order[1:]
        overlaps = np.array([iou(boxes[i], boxes[int(j)]) for j in rest])
        order = rest[overlaps <= thr]
    return keep


class Detector:
    def __init__(self, model, conf, classes, src_width, src_height, min_area, threads):
        load_ml()
        opts = ort.SessionOptions()
        if threads:
            opts.intra_op_num_threads = threads
        self.sess = ort.InferenceSession(model, sess_options=opts, providers=["CPUExecutionProvider"])
        self.input_name = self.sess.get_inputs()[0].name
        self.conf = conf
        self.classes = set(classes)
        self.min_area = min_area
        self.src_width = src_width
        self.src_height = src_height
        self.scale = min(INPUT / src_width, INPUT / src_height)
        self.pad_x = (INPUT - src_width * self.scale) / 2.0
        self.pad_y = (INPUT - src_height * self.scale) / 2.0

    def detect(self, frame):
        x = frame.astype(np.float32) / 255.0
        x = np.ascontiguousarray(x.transpose(2, 0, 1)[None])
        out = self.sess.run(None, {self.input_name: x})[0]
        if out.ndim == 3:
            out = out[0]
        if out.shape[0] < out.shape[1]:
            out = out.T
        boxes, scores = [], []
        for row in out:
            cls = row[4:]
            cid = int(np.argmax(cls))
            score = float(cls[cid])
            if cid not in self.classes or score < self.conf:
                continue
            cx, cy, bw, bh = row[:4]
            ox = ((cx - bw / 2) - self.pad_x) / self.scale / self.src_width
            oy = ((cy - bh / 2) - self.pad_y) / self.scale / self.src_height
            ow = bw / self.scale / self.src_width
            oh = bh / self.scale / self.src_height
            ox = max(0.0, min(1.0, ox))
            oy = max(0.0, min(1.0, oy))
            ow = min(ow, 1.0 - ox)
            oh = min(oh, 1.0 - oy)
            if ow * oh < self.min_area:
                continue
            boxes.append([float(ox), float(oy), float(ow), float(oh)])
            scores.append(float(score))
        if not boxes:
            return []
        keep = nms(boxes, scores)
        return [(boxes[i], scores[i]) for i in keep]


def pick_target(dets, last):
    if not dets:
        return None
    if last is None:
        return max(dets, key=lambda d: d[0][2] * d[0][3])
    return max(dets, key=lambda d: (iou(last, d[0]), d[0][2] * d[0][3]))


class Worker(threading.Thread):
    def __init__(self, cfg):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.detector = Detector(
            cfg.model, cfg.conf, cfg.classes, cfg.src_width, cfg.src_height, cfg.min_area,
            cfg.ort_threads,
        )
        self.moves = deque()
        self.last_box = None
        self.last_ts = 0.0
        self.last_seen = 0.0
        self.ever_seen = False
        self.fail = 0
        self.home = None
        self.home_steps = 0
        self.last_home_step = 0.0
        self.is_home = False
        self._load_home()

    def _load_home(self):
        try:
            with open(self.cfg.home_file) as f:
                self.home = json.load(f)
            STATE["home"] = self.home
            log(f"home loaded: {self.home}")
        except Exception:
            self.home = None

    def run(self):
        while not PAUSED.is_set():
            try:
                self._cycle()
            except Exception:
                log("worker crashed:\n" + traceback.format_exc())
            if PAUSED.is_set():
                break
            set_state("reconnecting")
            time.sleep(self.cfg.reconnect_delay)
        set_state("paused")

    def _cycle(self):
        if self.cfg.ip_refresh:
            refresh_stream_ip(self.cfg)
        reader = Reader(self.cfg.stream, self.cfg.fps, self.cfg.ffmpeg)
        reader.start()
        started = now()
        self.last_seen = started
        self.last_ts = 0.0
        self.last_box = None
        set_state("running")
        log("stream opened")
        try:
            while not PAUSED.is_set():
                frame, ts = reader.latest()
                if frame is None:
                    if now() - started > self.cfg.stream_timeout:
                        log("stream timeout")
                        return
                    time.sleep(0.1)
                    continue
                if now() - ts > self.cfg.stream_timeout:
                    log("stream stale")
                    return
                if ts == self.last_ts:
                    time.sleep(0.03)
                    continue
                self.last_ts = ts
                dets = self.detector.detect(frame)
                with LOCK:
                    STATE["frames"] += 1
                if FORCE_HOME.is_set():
                    if self._home_step():
                        FORCE_HOME.clear()
                        with LOCK:
                            STATE["returning"] = False
                    continue
                if not dets:
                    self.last_box = None
                    with LOCK:
                        STATE["last_target"] = None
                        STATE["last_error"] = None
                        STATE["returning"] = False
                    if self.home and now() - self.last_seen > self.cfg.return_after:
                        self._home_step()
                    continue
                self.last_seen = now()
                if self.is_home:
                    self.is_home = False
                self.home_steps = 0
                with LOCK:
                    STATE["returning"] = False
                if not self.ever_seen:
                    log("target acquired")
                    self.ever_seen = True
                box, score = pick_target(dets, self.last_box)
                self.last_box = box
                with LOCK:
                    STATE["detections"] += 1
                ex = box[0] + box[2] / 2 - 0.5
                ey = box[1] + box[3] / 2 - 0.5
                with LOCK:
                    STATE["last_target"] = [round(float(v), 4) for v in box]
                    STATE["last_error"] = [round(float(ex), 3), round(float(ey), 3)]
                    STATE["last_seen_at"] = now()
                self._control(ex, ey)
        finally:
            reader.stop()
            log("stream closed")

    def _can_move(self):
        while self.moves and now() - self.moves[0] > 60:
            self.moves.popleft()
        return len(self.moves) < self.cfg.max_steps_min

    def _control(self, ex, ey):
        if HOME_SETTING.is_set() or HOLD.is_set():
            return
        if now() - (STATE["last_move_at"] or 0) < self.cfg.settle:
            return
        if abs(ex) < self.cfg.dead_zone and abs(ey) < self.cfg.dead_zone:
            return
        if not self._can_move():
            return
        if abs(ex) >= abs(ey):
            op = self.cfg.op_right if ex > 0 else self.cfg.op_left
        else:
            op = self.cfg.op_down if ey > 0 else self.cfg.op_up
        if not STATE["dry_run"]:
            if not self._send(op):
                return
        self.moves.append(now())
        with LOCK:
            STATE["moves_total"] += 1
            STATE["last_move_at"] = now()
        log(f"move op={op} ex={ex:+.2f} ey={ey:+.2f}")

    def _send(self, op):
        global LAST_CMD_AT
        data = urllib.parse.quote(json.dumps({"operation": op}))
        url = f"{self.cfg.api}?src={self.cfg.stream_name}&cmd=0x112&data={data}"
        req = urllib.request.Request(url, method="POST")
        with PTZ_LOCK:
            LAST_CMD_AT = now()
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    self.fail = 0
                    raw = resp.read().decode("utf-8", "replace")
                    try:
                        reply = json.loads(raw).get("reply", "")
                    except Exception:
                        reply = ""
                    match = re.search(r'"angle":\s*(-?\d+).*"elevation":\s*(-?\d+)', reply)
                    if match:
                        angle = int(match.group(1))
                        elevation = int(match.group(2))
                        # The camera reports the position *before* applying the
                        # step, so add the step to keep STATE at the real position.
                        if op == self.cfg.op_left:
                            angle += self.cfg.h_step
                        elif op == self.cfg.op_right:
                            angle -= self.cfg.h_step
                        elif op == self.cfg.op_up:
                            elevation += self.cfg.v_step
                        elif op == self.cfg.op_down:
                            elevation -= self.cfg.v_step
                        with LOCK:
                            STATE["angle"] = int(round(angle))
                            STATE["elevation"] = int(round(elevation))
                            STATE["position_ts"] = now()
                            STATE["position_source"] = "command"
                    return resp.status == 200
            except Exception as exc:
                self.fail += 1
                log(f"ptz command failed ({self.fail}): {exc}")
                return False

    def _home_step(self):
        """Send at most one step toward home. Return True when within tolerance."""
        if not self.home:
            return False
        if HOME_SETTING.is_set() or HOLD.is_set():
            return False
        if now() - self.last_home_step < self.cfg.home_settle:
            return False
        with LOCK:
            angle = STATE["angle"]
            elevation = STATE["elevation"]
        if angle is None or elevation is None:
            self._send(self.cfg.op_right)
            self.last_home_step = now()
            return False
        home_angle = self.home.get("angle")
        home_elevation = self.home.get("elevation")
        tolerance = self.cfg.home_tolerance
        if abs(home_angle - angle) > tolerance:
            op = self.cfg.op_left if home_angle > angle else self.cfg.op_right
        elif abs(home_elevation - elevation) > tolerance:
            op = self.cfg.op_up if home_elevation > elevation else self.cfg.op_down
        else:
            if not self.is_home:
                log("home reached")
                self.is_home = True
            with LOCK:
                STATE["returning"] = False
            return True
        self.is_home = False
        if self.home_steps >= self.cfg.home_max_steps:
            log("home: step limit reached")
            with LOCK:
                STATE["returning"] = False
            return False
        with LOCK:
            STATE["returning"] = True
        self._send(op)
        self.home_steps += 1
        self.last_home_step = now()
        log(f"home step op={op} {angle}/{elevation} -> {home_angle}/{home_elevation}")
        return False

    def _probe(self):
        with LOCK:
            STATE["returning"] = False
        self._send(self.cfg.op_right)
        time.sleep(self.cfg.home_settle)
        self._send(self.cfg.op_left)
        time.sleep(self.cfg.home_settle)
        with LOCK:
            return STATE["angle"], STATE["elevation"]

    def read_position(self):
        if not self.is_alive():
            return False, "tracker not running"
        FORCE_HOME.clear()
        HOME_SETTING.set()
        try:
            angle, elevation = self._probe()
            if angle is None or elevation is None:
                return False, "no position reply"
            return True, {"angle": int(angle), "elevation": int(elevation)}
        finally:
            HOME_SETTING.clear()

    def set_home(self):
        if not self.is_alive():
            return False, "tracker not running"
        FORCE_HOME.clear()
        HOME_SETTING.set()
        try:
            angle, elevation = self._probe()
            if angle is None or elevation is None:
                return False, "no position reply"
            home = {"angle": int(angle), "elevation": int(elevation)}
            self.home = home
            self.is_home = True
            self.home_steps = 0
            with LOCK:
                STATE["home"] = home
            with open(self.cfg.home_file, "w") as f:
                json.dump(home, f, indent=1)
            log(f"home set: angle={home['angle']} elevation={home['elevation']}")
            return True, home
        finally:
            HOME_SETTING.clear()


def start_worker(cfg):
    global WORKER
    with LOCK:
        if WORKER is not None and WORKER.is_alive():
            PAUSED.clear()
            STATE["paused"] = False
            return False
        PAUSED.clear()
        STATE["paused"] = False
        STATE["state"] = "running"
        STATE["reason"] = ""
        WORKER = Worker(cfg)
        WORKER.start()
        return True


def stop_worker():
    global WORKER
    PAUSED.set()
    with LOCK:
        STATE["paused"] = True
    if WORKER is not None:
        WORKER.join(timeout=20)
        if not WORKER.is_alive():
            WORKER = None
    with LOCK:
        STATE["state"] = "paused"
        STATE["paused"] = True
    gc.collect()
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


class Handler(BaseHTTPRequestHandler):
    cfg = None

    def log_message(self, *args):
        pass

    def _json(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self, path):
        if path == "/status":
            with LOCK:
                self._json(200, dict(STATE))
        elif path == "/snapshot":
            body, err = latest_snapshot()
            if err:
                self._json(503, {"error": err})
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/move":
            if WORKER is None or not WORKER.is_alive():
                self._json(409, {"error": "start tracker first"})
                return
            if HOME_SETTING.is_set():
                self._json(409, {"error": "busy"})
                return
            query = parse_qs(urlparse(self.path).query)
            direction = (query.get("dir") or [""])[0].lower()
            op = {
                "left": self.cfg.op_left,
                "right": self.cfg.op_right,
                "up": self.cfg.op_up,
                "down": self.cfg.op_down,
            }.get(direction)
            if op is None:
                self._json(400, {"error": "dir must be left/right/up/down"})
                return
            ok = WORKER._send(op)
            with LOCK:
                self._json(200 if ok else 502, {
                    "ok": ok,
                    "dir": direction,
                    "angle": STATE["angle"],
                    "elevation": STATE["elevation"],
                })
        elif path == "/start":
            try:
                started = start_worker(self.cfg)
            except Exception as exc:
                log(f"start failed: {exc}")
                self._json(500, {"error": str(exc)})
                return
            with LOCK:
                self._json(200, {"started": started, "status": dict(STATE)})
        elif path == "/stop":
            stop_worker()
            with LOCK:
                self._json(200, {"status": dict(STATE)})
            try:
                self.wfile.flush()
            except Exception:
                pass
            try:
                exec_standby()
            except Exception as exc:
                log(f"standby exec failed: {exc}")
        elif path == "/hold":
            HOLD.set()
            with LOCK:
                STATE["hold"] = True
            self._json(200, {"hold": True})
        elif path == "/release":
            HOLD.clear()
            with LOCK:
                STATE["hold"] = False
            self._json(200, {"hold": False})
        elif path == "/home":
            with LOCK:
                self._json(200, {
                    "angle": STATE["angle"],
                    "elevation": STATE["elevation"],
                    "home": STATE["home"],
                    "returning": STATE["returning"],
                })
        elif path == "/home/goto":
            if WORKER is None or not WORKER.is_alive():
                self._json(409, {"error": "start tracker first"})
            elif not WORKER.home:
                self._json(409, {"error": "home not set"})
            else:
                FORCE_HOME.set()
                with LOCK:
                    STATE["returning"] = True
                self._json(200, {"goto": True, "home": WORKER.home})
        elif path == "/home/read":
            if WORKER is None or not WORKER.is_alive():
                self._json(409, {"error": "start tracker first"})
            else:
                ok, info = WORKER.read_position()
                self._json(200 if ok else 500, {"ok": ok, "info": info})
        elif path == "/home/set":
            if WORKER is None or not WORKER.is_alive():
                self._json(409, {"error": "start tracker first"})
            else:
                ok, info = WORKER.set_home()
                self._json(200 if ok else 500, {"ok": ok, "info": info})
        else:
            self._json(404, {"error": "not found"})

    def do_GET(self):
        self._handle(urlparse(self.path).path)

    def do_POST(self):
        self._handle(urlparse(self.path).path)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--label", default="")
    p.add_argument("--stream", default="rtsp://127.0.0.1:8554/cam34")
    p.add_argument("--stream-name", default="cam34")
    p.add_argument("--api", default="http://127.0.0.1:1984/api/xiaomi/command")
    p.add_argument("--go2rtc-api", default="http://127.0.0.1:1984")
    p.add_argument("--xiaomi-user", default="")
    p.add_argument("--xiaomi-region", default="")
    p.add_argument("--xiaomi-did", default="")
    p.add_argument("--no-ip-refresh", action="store_true")
    p.add_argument("--model", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "yolo11n.onnx"))
    p.add_argument("--ffmpeg", default="ffmpeg")
    p.add_argument("--src-width", type=int, default=1920)
    p.add_argument("--src-height", type=int, default=1080)
    p.add_argument("--fps", type=float, default=4.0)
    p.add_argument("--conf", type=float, default=0.30)
    p.add_argument("--classes", default="0")
    p.add_argument("--min-area", type=float, default=0.01)
    p.add_argument("--ort-threads", type=int, default=0)
    p.add_argument("--home-file", default="/config/home.json")
    p.add_argument("--return-after", type=float, default=45.0)
    p.add_argument("--home-tolerance", type=float, default=5.0)
    p.add_argument("--home-settle", type=float, default=4.0)
    p.add_argument("--home-max-steps", type=int, default=80)
    p.add_argument("--h-step", type=float, default=3.0)
    p.add_argument("--v-step", type=float, default=9.0)
    p.add_argument("--dead-zone", type=float, default=0.12)
    p.add_argument("--settle", type=float, default=2.0)
    p.add_argument("--stream-timeout", type=float, default=15.0)
    p.add_argument("--reconnect-delay", type=float, default=5.0)
    p.add_argument("--max-steps-min", type=int, default=20)
    p.add_argument("--op-left", type=int, default=1)
    p.add_argument("--op-right", type=int, default=2)
    p.add_argument("--op-up", type=int, default=3)
    p.add_argument("--op-down", type=int, default=4)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-autostart", action="store_true")
    p.add_argument("--listen", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8099)
    args = p.parse_args()
    globals()["LABEL"] = args.label
    STATE["label"] = args.label
    args.classes = [int(c) for c in args.classes.split(",") if c.strip()]
    args.ip_refresh = not args.no_ip_refresh
    STATE["dry_run"] = args.dry_run
    Handler.cfg = args
    try:
        with open(args.home_file) as f:
            STATE["home"] = json.load(f)
    except Exception:
        pass
    srv = ThreadingHTTPServer((args.listen, args.port), Handler)
    PositionFeed(args).start()
    log(f"tracker control on http://{args.listen}:{args.port}")
    if not args.no_autostart:
        start_worker(args)
        log("autostart enabled")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_worker()
        srv.server_close()


if __name__ == "__main__":
    main()
