#!/usr/bin/env python3
"""Small web UI for the camera trackers.

Serves one page, lists cameras from cameras.yaml, aggregates each tracker's
/status, and proxies control calls to the per-camera tracker APIs on loopback.
No third-party web framework: only the standard library plus PyYAML.
"""
import argparse
import json
import os
import select
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
INDEX = os.path.join(HERE, "web", "index.html")
CAMERAS = {}
TRACKER_HOST = "127.0.0.1"
GO2RTC_HOST = "127.0.0.1"
GO2RTC_PORT = 1984
GO2RTC_ALLOWED = {"/stream.html", "/video-stream.js", "/video-rtc.js", "/api/ws"}


def log(msg):
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [web] {msg}", flush=True)


def load_config(path):
    global CAMERAS
    with open(path) as f:
        cfg = yaml.safe_load(f) or {}
    cameras = cfg.get("cameras") or {}
    loaded = {}
    for label, cam in cameras.items():
        if not isinstance(cam, dict) or "port" not in cam:
            continue
        loaded[label] = {
            "label": label,
            "port": int(cam["port"]),
            "stream": cam.get("stream"),
            "preview_stream": cam.get("preview_stream") or (
                f"{cam['stream']}_h264" if cam.get("stream") else None
            ),
            "home_file": cam.get("home_file"),
            "run_tracking": bool(cam.get("run_tracking")),
        }
    CAMERAS = loaded
    return cfg


def tracker_base(label):
    return f"http://{TRACKER_HOST}:{CAMERAS[label]['port']}"


def fetch_status(cam):
    try:
        with urllib.request.urlopen(f"{tracker_base(cam['label'])}/status", timeout=2) as resp:
            return json.loads(resp.read().decode())
    except Exception:
        return None


class Handler(BaseHTTPRequestHandler):
    server_version = "camera-ui"

    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _proxy(self, label, rest, method):
        url = f"{tracker_base(label)}/{rest}"
        length = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(length) if length else None
        req = urllib.request.Request(url, data=data, method=method)
        timeout = 30 if "home" in rest else 10
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                self._send(resp.status, resp.read(), resp.headers.get("Content-Type", "application/json"))
        except urllib.error.HTTPError as exc:
            self._send(exc.code, exc.read(), exc.headers.get("Content-Type", "application/json"))
        except Exception as exc:
            self._send(502, {"error": f"tracker unavailable: {exc}"})

    def _index(self):
        try:
            with open(INDEX, "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        except Exception as exc:
            self._send(500, {"error": f"ui missing: {exc}"})

    def _go2rtc_allowed(self):
        path = urllib.parse.urlparse(self.path).path
        if not path.startswith("/go2rtc/"):
            return False
        return path[len("/go2rtc"):] in GO2RTC_ALLOWED

    def _proxy_go2rtc(self, parsed):
        if not self._go2rtc_allowed():
            self._send(404, {"error": "not found"})
            return
        path = parsed.path[len("/go2rtc"):] or "/"
        url = f"http://{GO2RTC_HOST}:{GO2RTC_PORT}{path}"
        if parsed.query:
            url += f"?{parsed.query}"
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                self._send(resp.status, resp.read(), resp.headers.get("Content-Type", "application/octet-stream"))
        except urllib.error.HTTPError as exc:
            self._send(exc.code, exc.read(), exc.headers.get("Content-Type", "text/plain"))
        except Exception as exc:
            self._send(502, {"error": f"go2rtc unavailable: {exc}"})

    def _proxy_ws(self):
        upstream_path = self.path[len("/go2rtc"):]
        try:
            upstream = socket.create_connection((GO2RTC_HOST, GO2RTC_PORT), timeout=10)
        except Exception as exc:
            self._send(502, {"error": f"go2rtc unavailable: {exc}"})
            return
        client = self.connection
        self.close_connection = True
        try:
            lines = [
                f"GET {upstream_path} HTTP/1.1",
                f"Host: {GO2RTC_HOST}:{GO2RTC_PORT}",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {self.headers.get('Sec-WebSocket-Key', '')}",
                "Sec-WebSocket-Version: 13",
            ]
            protocol = self.headers.get("Sec-WebSocket-Protocol")
            if protocol:
                lines.append(f"Sec-WebSocket-Protocol: {protocol}")
            upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = upstream.recv(4096)
                if not chunk:
                    return
                buf += chunk
            head, _, rest = buf.partition(b"\r\n\r\n")
            self.wfile.write(head + b"\r\n\r\n")
            self.wfile.flush()
            if not head.startswith(b"HTTP/1.1 101"):
                return
            if rest:
                client.sendall(rest)
            while True:
                ready, _, _ = select.select([client, upstream], [], [], 60)
                for sock in ready:
                    data = sock.recv(65536)
                    if not data:
                        return
                    (upstream if sock is client else client).sendall(data)
        except Exception:
            pass
        finally:
            try:
                upstream.close()
            except Exception:
                pass

    def _handle(self, method):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path.startswith("/go2rtc/"):
            self._proxy_go2rtc(parsed)
        elif path in ("/", "/index.html"):
            self._index()
        elif path == "/healthz":
            self._send(200, {"ok": True, "cameras": list(CAMERAS)})
        elif path == "/api/cameras":
            cameras = []
            for label, cam in CAMERAS.items():
                item = dict(cam)
                item["status"] = fetch_status(cam)
                cameras.append(item)
            self._send(200, {"cameras": cameras})
        elif path.startswith("/api/cameras/"):
            rest = path[len("/api/cameras/"):]
            label, _, sub = rest.partition("/")
            if label not in CAMERAS:
                self._send(404, {"error": "unknown camera"})
                return
            if not sub:
                self._send(400, {"error": "missing endpoint"})
                return
            if parsed.query:
                sub = f"{sub}?{parsed.query}"
            self._proxy(label, sub, method)
        else:
            self._send(404, {"error": "not found"})

    def do_GET(self):
        if self.headers.get("Upgrade", "").lower() == "websocket":
            if self._go2rtc_allowed():
                self._proxy_ws()
            else:
                self._send(404, {"error": "not found"})
        else:
            self._handle("GET")

    def do_POST(self):
        self._handle("POST")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=os.environ.get("CONFIG_FILE", "/config/cameras.yaml"))
    parser.add_argument("--listen", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=31456)
    args = parser.parse_args()
    try:
        load_config(args.config)
    except Exception as exc:
        log(f"failed to load {args.config}: {exc}")
        return 1
    log(f"control panel on http://{args.listen}:{args.port} ({', '.join(CAMERAS)})")
    server = ThreadingHTTPServer((args.listen, args.port), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
