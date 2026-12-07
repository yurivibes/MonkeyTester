"""Test helper: a stdlib fake of the Mobile Controller's device listing.

Answers GET /health (api_version 2), GET /devices and GET /devices/events
(one SSE `devices` event, then keepalives) from DEVICES, a mix of phones,
simulators and emulators in the shape of the controller's API.md, and
POST /devices/<id>/actions and POST /devices/<id>/apps (both recorded; see
do_POST), and GET /devices/<id>/frame (a tiny 1080x2388 PNG, FRAME; counted
in `frames`). Every other route is 404. Not a test module (no test_
prefix). Also runnable on its own for a scratch viewer:
`python3 tests/fake_mobile_controller.py <port> [--error-device]` (loopback
only). Available/booted entries carry the controller's state `check`
({status: ok|locked|error, reason}); shut down ones don't.
"""
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEVICES = [
    {"id": "ZA2235GDS8", "platform": "android", "kind": "physical", "model": "moto g power",
     "name": None, "state": "available", "check": {"status": "ok", "reason": ""}},
    {"id": "avd-MT_Pixel_9_API_36", "platform": "android", "kind": "emulator",
     "model": "sdk_gphone64_arm64", "name": "MT_Pixel_9_API_36", "state": "shutdown"},
    {"id": "00008030-000C50D42EE3802E", "platform": "ios", "kind": "physical",
     "model": "iPhone SE (iPhone12,8)", "name": "Server\u2019s iPhone", "state": "available",
     "check": {"status": "locked", "reason": "passcode lock"}},
    {"id": "5A1C0F7E-2B3D-4E5F-8A9B-0C1D2E3F4A5B", "platform": "ios", "kind": "simulator",
     "model": "iPhone 16", "name": "iPhone 16", "state": "booted", "check": {"status": "ok", "reason": ""}},
    {"id": "6B2D1A8F-3C4E-4F60-9BAC-1D2E3F4A5B6C", "platform": "ios", "kind": "simulator",
     "model": "iPhone SE (3rd generation)", "name": "iPhone SE (3rd generation)", "state": "shutdown"},
]

# A phone whose state check failed (`check` error). Not in DEVICES (tests
# count those); `python3 tests/fake_mobile_controller.py <port> --error-device`
# adds it for a scratch viewer.
ERROR_DEVICE = {"id": "1A2B3C4D5E", "platform": "android", "kind": "physical", "model": "Pixel 7",
                "name": None, "state": "available",
                "check": {"status": "error", "reason": "adb: device offline"}}


def _png(width, height):
    """A valid 1x1-pixel-data PNG whose IHDR claims width x height (the
    viewer only reads the header)."""
    import struct
    import zlib

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00\x00")) + chunk(b"IEND", b""))


FRAME = _png(1080, 2388)
APP_ID = "com.example.app"  # what POST /devices/<id>/apps reports by default
APP_NAME = "Example"


class FakeMobileController(BaseHTTPRequestHandler):
    devices = list(DEVICES)
    actions = []         # POST /devices/<id>/actions as (id, payload, token)
    action_reply = None  # (status, body) to answer actions with; None = ok
    installs = []        # POST /devices/<id>/apps as (id, body bytes, content type, token)
    frames = []          # device ids of GET /devices/<id>/frame
    app_reply = None     # (status, body) to answer installs with; None = ok + APP_ID/APP_NAME

    def log_message(self, *args):
        pass

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            return self.reply(200, {"ok": True, "service": "mobile-controller", "api_version": 2,
                                    "appium": False, "adb": True, "simctl": True, "emulator": True})
        if self.path == "/devices":
            return self.reply(200, {"devices": type(self).devices, "errors": {}})
        if self.path == "/devices/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                payload = json.dumps({"devices": type(self).devices, "errors": {}})
                self.wfile.write(f"event: devices\ndata: {payload}\n\n".encode())
                self.wfile.flush()
                while True:
                    time.sleep(15)
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
            except OSError:
                return
        parts = self.path.split("/")
        if len(parts) == 4 and parts[1] == "devices" and parts[3] == "frame" \
                and any(d["id"] == parts[2] for d in type(self).devices):
            type(self).frames.append(parts[2])
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(FRAME)))
            self.end_headers()
            self.wfile.write(FRAME)
            return
        if len(parts) == 4 and parts[1] == "devices" and parts[3] == "screen" \
                and any(d["id"] == parts[2] for d in type(self).devices):
            return self.reply(200, {"width": 1080, "height": 2388, "scale": 1})
        return self.reply(404, {"error": {"code": "not_found", "message": "no such route"}})

    def do_POST(self):
        # POST /devices/<id>/actions: recorded in `actions` as
        # (id, payload, X-Controller-Token), answered with `action_reply`
        # ((status, body); default {ok, value: null}). Unknown ids are 404.
        parts = self.path.split("/")
        if len(parts) == 4 and parts[1] == "devices" and parts[3] == "actions":
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
            type(self).actions.append((parts[2], payload, self.headers.get("X-Controller-Token")))
            if not any(d["id"] == parts[2] for d in type(self).devices):
                return self.reply(404, {"error": {"code": "unknown_device",
                                                  "message": f"no device {parts[2]}"}})
            status, body = type(self).action_reply or (200, {"ok": True, "value": None})
            return self.reply(status, body)
        # POST /devices/<id>/apps (install, raw body): recorded in `installs`
        # as (id, body, Content-Type, X-Controller-Token), answered with
        # `app_reply` ((status, body); default {ok, platform, app_id: APP_ID,
        # app_name: APP_NAME}). Unknown ids are 404.
        if len(parts) == 4 and parts[1] == "devices" and parts[3] == "apps":
            length = int(self.headers.get("Content-Length") or 0)
            data = self.rfile.read(length)
            type(self).installs.append((parts[2], data, self.headers.get("Content-Type"),
                                        self.headers.get("X-Controller-Token")))
            device = next((d for d in type(self).devices if d["id"] == parts[2]), None)
            if device is None:
                return self.reply(404, {"error": {"code": "unknown_device",
                                                  "message": f"no device {parts[2]}"}})
            status, body = type(self).app_reply or (200, {"ok": True, "platform": device["platform"],
                                                          "app_id": APP_ID, "app_name": APP_NAME})
            return self.reply(status, body)
        return self.reply(404, {"error": {"code": "not_found", "message": "no such route"}})


def start(devices=None):
    """Serve on a free loopback port in a thread. Returns (server, url).
    The handler class (server.RequestHandlerClass) has its own `actions`
    and `installs` lists and `action_reply`/`app_reply`, so tests can read
    and steer device actions and app installs."""
    handler = type("Fake", (FakeMobileController,), {"devices": list(devices if devices is not None else DEVICES),
                                                     "actions": [], "action_reply": None,
                                                     "installs": [], "app_reply": None,
                                                     "frames": []})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    port = int(args[0]) if args else 8095
    if "--error-device" in sys.argv:
        FakeMobileController.devices = DEVICES + [ERROR_DEVICE]
    httpd = ThreadingHTTPServer(("127.0.0.1", port), FakeMobileController)
    httpd.daemon_threads = True
    print(f"fake Mobile Controller on http://127.0.0.1:{port}", flush=True)
    httpd.serve_forever()
