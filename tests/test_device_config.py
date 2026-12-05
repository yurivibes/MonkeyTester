"""Device config (PLUGIN_API.md "Device config"): a device plugin whose GET
/config says device_config: true (the ESP32-SERVER plugin) gets ONE
device-config section in its Configure panel on /plugins (board picker, the
running values, Build & Flash). The viewer relays GET
/api/config/plugins/<row>/device-config to the plugin's GET /config (POST is
405) and POST .../device-job + GET .../device-job/<id> to its job API, with
the saved pairing token, admin only, only the action flash, and never a
password value back to the browser."""
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import app
import viewer_auth as auth
from tests.test_app_api import ServerCase, request

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "esp-server-token-9876"
MAC = "7c:df:a1:a4:8f:44"
MAC2 = "7c:df:a1:00:aa:11"


def plugin_client():
    return app._plugin_client()


def sample_config():
    """The spec's GET /config sample (one readable board, one that doesn't
    answer), plus a password a buggy plugin might leak (the viewer must drop
    it)."""
    return {
        "device_config": True,
        "settings": ["wifi_ssid", "wifi_password", "ip", "netmask", "gateway", "dns"],
        "variants": ["release-test", "release"],
        "boards": [{"mac": MAC, "device": "tsserver-a48f44", "chip": "ESP32-C3",
                    "port": "/dev/serial/by-id/usb-a48f44", "fake": False,
                    "config": {"wifi_ssid": "HoneyPot", "ip": "192.168.125.20",
                               "netmask": "255.255.255.0", "gateway": "192.168.125.1",
                               "dns": "192.168.125.9", "wifi_password": "LEAKED-secret"},
                    "password_set": True, "error": None},
                   {"mac": MAC2, "device": "tsserver-00aa11", "chip": "ESP32-C3",
                    "port": "/dev/ttyUSB1", "fake": False,
                    "config": None, "password_set": None, "error": "no_answer"}],
    }


class ServerPlugin(BaseHTTPRequestHandler):
    """A fake ESP32-SERVER plugin that ENFORCES its pairing token on every
    route but /health, answers GET /config (device_config; POST /config is
    405 as in the plugin) and fakes the job API (flash only)."""
    state = {}
    calls = []

    @staticmethod
    def reset(**kw):
        ServerPlugin.state = {"token": TOKEN, "config": sample_config(), "device_config": True,
                              "jobs": {}, "next": 1, "job_action_override": None}
        ServerPlugin.state.update(kw)
        ServerPlugin.calls = []

    def log_message(self, *args):
        pass

    def _send(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self):
        if self.path == "/health":
            return True
        want = ServerPlugin.state["token"]
        if not want or self.headers.get("X-Plugin-Token") == want:
            return True
        self._send(401, {"error": "pairing token required", "code": "unauthorized"})
        return False

    def do_GET(self):
        url = urlparse(self.path)
        ServerPlugin.calls.append(("GET", self.path, None, self.headers.get("X-Plugin-Token")))
        if not self._authorized():
            return
        st = ServerPlugin.state
        if url.path == "/health":
            self._send(200, {"ok": True, "contract": "monkeytester-plugin", "contract_version": 1,
                             "plugin": {"name": "ESP32-SERVER", "version": "1.0"},
                             "capabilities": []})
        elif url.path == "/devices":
            self._send(200, {"devices": [{"id": MAC, "kind": "esp32", "state": "ready"}]})
        elif url.path == "/config":
            body = dict(st["config"])
            body["device_config"] = st["device_config"]
            if not st["device_config"]:
                body = {"name": "ESP32-SERVER"}
            self._send(200, body)
        elif url.path.startswith("/jobs/"):
            job = st["jobs"].get(url.path[len("/jobs/"):])
            if not job:
                self._send(404, {"error": "no such job", "code": "not_found"})
                return
            done = dict(job, state="passed", result={"message": "flashed release-test"})
            if st["job_action_override"]:
                done["action"] = st["job_action_override"]
            self._send(200, done)
        else:
            self._send(404, {"error": "not found", "code": "not_found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        ServerPlugin.calls.append(("POST", self.path, body, self.headers.get("X-Plugin-Token")))
        if not self._authorized():
            return
        st = ServerPlugin.state
        if self.path == "/config":
            self._send(405, {"error": "method_not_allowed",
                             "message": "the stored values change only by a flash"})
        elif self.path == "/jobs":
            if body.get("action") != "flash":
                self._send(400, {"error": f"unknown action {body.get('action')}",
                                 "code": "unknown_action"})
                return
            if body.get("device") not in (MAC, MAC2):
                self._send(404, {"error": f"unknown device {body.get('device')}",
                                 "code": "unknown_device"})
                return
            job_id = f"j{st['next']}"
            st["next"] += 1
            job = {"id": job_id, "action": body["action"], "device": body["device"],
                   "params": body.get("params") or {}, "state": "running", "log": []}
            st["jobs"][job_id] = job
            self._send(202, {"job": job})
        else:
            self._send(404, {"error": "not found", "code": "not_found"})


class DeviceConfigCase(ServerCase):
    def setUp(self):
        super().setUp()
        ServerPlugin.reset()
        env = patch.dict(os.environ, {"MT_PLUGINS": ""})
        env.start()
        self.addCleanup(env.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), ServerPlugin)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        self.url = f"http://127.0.0.1:{server.server_address[1]}"
        (self.runs / "config.json").write_text(json.dumps({"plugins": {
            "ESP32-SERVER": self.url, "BUILDER": {"url": "http://127.0.0.1:9", "token": ""}}}))
        auth.set_service_token("plugin:ESP32-SERVER", TOKEN)

    def get(self, path, **kw):
        return request(self.port, "GET", path, **kw)

    def post(self, path, body, **kw):
        return request(self.port, "POST", path, body, **kw)

    def plugin_calls(self, method=None, path=None):
        return [c for c in ServerPlugin.calls
                if (method is None or c[0] == method) and (path is None or c[1].startswith(path))]

    def as_plain_user(self):
        data = auth.load_auth()
        user = next(iter(data["users"]))
        data["users"]["plain"] = {"password_hash": data["users"][user]["password_hash"],
                                  "role": "user", "created_at": 1}
        data["sessions"][auth._session_key("plain-session")] = {"user": "plain", "created": 1}
        auth.save_auth(data)
        return {"Cookie": f"{auth.LEGACY_COOKIE_NAME}=plain-session"}


class PluginsRowTests(DeviceConfigCase):
    def test_row_says_device_config_and_hides_nothing_else(self):
        rows = {p["name"]: p for p in self.get("/api/plugins")[2]["plugins"]}
        row = rows["ESP32-SERVER"]
        self.assertIs(row["device_config"], True)
        self.assertIsNone(row["config"])  # not the AI's model/token shape
        # The row probe used the saved token (the fake refuses without it).
        self.assertTrue(all(c[3] == TOKEN for c in self.plugin_calls("GET", "/config")))
        self.assertNotIn("LEAKED", json.dumps(rows))

    def test_plugin_without_device_config_has_no_flag(self):
        ServerPlugin.state["device_config"] = False
        row = {p["name"]: p for p in self.get("/api/plugins")[2]["plugins"]}["ESP32-SERVER"]
        self.assertIs(row["device_config"], False)


class DeviceConfigRelayTests(DeviceConfigCase):
    def test_get_relays_with_the_token_and_drops_the_password(self):
        status, _, body = self.get("/api/config/plugins/ESP32-SERVER/device-config")
        self.assertEqual(status, 200, body)
        self.assertIs(body["device_config"], True)
        self.assertEqual([b["mac"] for b in body["boards"]], [MAC, MAC2])
        self.assertEqual(body["boards"][0]["config"]["ip"], "192.168.125.20")
        self.assertIs(body["boards"][0]["password_set"], True)
        self.assertNotIn("wifi_password", body["boards"][0]["config"])
        self.assertEqual((body["boards"][1]["config"], body["boards"][1]["error"]),
                         (None, "no_answer"))
        self.assertNotIn("build_defaults", body)
        self.assertNotIn("LEAKED", json.dumps(body))
        self.assertEqual(self.plugin_calls("GET", "/config")[-1][3], TOKEN)

    def test_wrong_token_is_502_unauthorized(self):
        auth.set_service_token("plugin:ESP32-SERVER", "wrong-token")
        status, _, body = self.get("/api/config/plugins/ESP32-SERVER/device-config")
        self.assertEqual(status, 502, body)
        self.assertEqual((body["code"], body["plugin_status"]), ("unauthorized", 401))

    def test_plugin_without_device_config_is_400(self):
        ServerPlugin.state["device_config"] = False
        status, _, body = self.get("/api/config/plugins/ESP32-SERVER/device-config")
        self.assertEqual(status, 400, body)
        self.assertEqual(body["code"], "not_device_config")

    def test_post_device_config_is_405_and_never_reaches_the_plugin(self):
        for body in ({"build_defaults": {"ip": "192.168.125.40"}}, {}):
            status, headers, out = self.post("/api/config/plugins/ESP32-SERVER/device-config", body)
            self.assertEqual(status, 405, out)
            self.assertEqual(out["code"], "method_not_allowed")
            self.assertEqual(headers.get("Allow"), "GET")
        self.assertEqual(self.plugin_calls("POST"), [])
        # GET on the same route still relays.
        self.assertEqual(self.get("/api/config/plugins/ESP32-SERVER/device-config")[0], 200)

    def test_no_save_helper_left(self):
        self.assertFalse(hasattr(plugin_client(), "device_config_save"))
        self.assertFalse(hasattr(app.TestViewerHandler, "handle_device_config_post"))


class DeviceJobRelayTests(DeviceConfigCase):
    def start(self, body, **kw):
        return self.post("/api/config/plugins/ESP32-SERVER/device-job", body, **kw)

    def test_flash_is_relayed_with_all_values_then_polled_with_wait_20(self):
        params = {"variant": "release-test", "wifi_ssid": "HoneyPot", "ip": "192.168.125.21",
                  "netmask": "255.255.255.0", "gateway": "192.168.125.1",
                  "dns": "192.168.125.9", "wifi_password": "s3cret-pass"}
        status, _, body = self.start({"device": MAC, "action": "flash", "timeout_ms": 900000,
                                      "params": params})
        self.assertEqual(status, 200, body)
        job = body["job"]
        self.assertEqual((job["action"], job["state"]), ("flash", "running"))
        post = self.plugin_calls("POST", "/jobs")[-1]
        self.assertEqual(post[2], {"action": "flash", "device": MAC, "params": params,
                                   "timeout_ms": 900000})
        self.assertEqual(post[3], TOKEN)
        self.assertNotIn("s3cret", json.dumps(body))  # sent to the plugin, never back
        status, _, done = self.get(f"/api/config/plugins/ESP32-SERVER/device-job/{job['id']}")
        self.assertEqual(status, 200, done)
        self.assertEqual(done["state"], "passed")
        self.assertNotIn("s3cret", json.dumps(done))
        get = self.plugin_calls("GET", "/jobs/")[-1]
        self.assertEqual(parse_qs(urlparse(get[1]).query)["wait"], ["20"])
        self.assertEqual(get[3], TOKEN)

    def test_open_network_and_kept_password_are_relayed_as_sent(self):
        self.start({"device": MAC, "action": "flash",
                    "params": {"variant": "release", "wifi_ssid": "Open", "wifi_password": ""}})
        self.assertEqual(self.plugin_calls("POST", "/jobs")[-1][2]["params"]["wifi_password"], "")
        self.start({"device": MAC2, "action": "flash",
                    "params": {"variant": "release", "wifi_ssid": "HoneyPot"}})
        post = self.plugin_calls("POST", "/jobs")[-1][2]
        self.assertEqual(post["device"], MAC2)
        self.assertNotIn("wifi_password", post["params"])

    def test_only_flash_is_relayed(self):
        for bad in ({"device": MAC, "action": "config", "params": {"ip": "192.168.125.30"}},
                    {"device": MAC, "action": "config", "params": {"reset": True}},
                    {"device": MAC, "action": "reboot", "params": {}},
                    {"device": MAC, "action": "expect"},
                    {"device": MAC, "action": "factory-reset"},
                    {"device": MAC},
                    {"device": MAC, "action": "flash", "params": {"firmware_dir": "/tmp/x"}},
                    {"device": MAC, "action": "flash", "params": "ip=1.2.3.4"},
                    {"device": MAC, "action": "flash", "params": {"ip": None}},
                    {"device": MAC, "action": "flash", "script": "x"},
                    {"device": "", "action": "flash"},
                    {"device": MAC, "action": "flash", "timeout_ms": 10},
                    {"device": MAC, "action": "flash", "timeout_ms": "900000"}):
            status, _, body = self.start(bad)
            self.assertEqual(status, 400, (bad, body))
            self.assertEqual(body["code"], "bad_request")
        self.assertEqual(self.plugin_calls("POST", "/jobs"), [])

    def test_plugin_404_unknown_device_keeps_its_status(self):
        status, _, body = self.start({"device": "aa:bb:cc:dd:ee:ff", "action": "flash"})
        self.assertEqual(status, 404, body)
        self.assertEqual(body["code"], "unknown_device")

    def test_wrong_token_job_is_502(self):
        auth.set_service_token("plugin:ESP32-SERVER", "wrong-token")
        status, _, body = self.start({"device": MAC, "action": "flash"})
        self.assertEqual(status, 502, body)
        self.assertEqual(body["plugin_status"], 401)

    def test_poll_refuses_a_job_of_another_action(self):
        _, _, body = self.start({"device": MAC, "action": "flash"})
        for other in ("expect", "config", "reboot"):
            ServerPlugin.state["job_action_override"] = other
            status, _, out = self.get(
                f"/api/config/plugins/ESP32-SERVER/device-job/{body['job']['id']}")
            self.assertEqual(status, 404, (other, out))

    def test_bad_job_id(self):
        status, _, out = self.get("/api/config/plugins/ESP32-SERVER/device-job/%20x")
        self.assertEqual(status, 400, out)


class DeviceConfigGateTests(DeviceConfigCase):
    ROUTES = (("GET", "/api/config/plugins/ESP32-SERVER/device-config", None),
              ("POST", "/api/config/plugins/ESP32-SERVER/device-job",
               {"device": MAC, "action": "flash"}),
              ("GET", "/api/config/plugins/ESP32-SERVER/device-job/j1", None))

    def test_admin_only(self):
        headers = self.as_plain_user()
        for method, path, body in self.ROUTES:
            status, _, out = request(self.port, method, path, body, headers=dict(
                headers, Origin=f"http://127.0.0.1:{self.port}"))
            self.assertEqual(status, 403, (path, out))
        self.assertEqual(self.plugin_calls("POST"), [])

    def test_signed_out_is_401_and_cross_site_post_403(self):
        for method, path, body in self.ROUTES + (
                ("POST", "/api/config/plugins/ESP32-SERVER/device-config", {}),):
            status, _, _ = request(self.port, method, path, body, auth=False)
            self.assertEqual(status, 401, path)
        status, _, _ = request(self.port, "POST", self.ROUTES[1][1], self.ROUTES[1][2],
                               headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.plugin_calls("POST"), [])

    def test_unknown_ai_and_build_rows(self):
        self.assertEqual(self.get("/api/config/plugins/NOPE/device-config")[0], 404)
        self.assertEqual(self.get("/api/config/plugins/AI/device-config")[0], 400)
        self.assertEqual(self.get("/api/config/plugins/BUILDER/device-config")[0], 400)
        status, _, _ = self.post("/api/config/plugins/NOPE/device-job",
                                 {"device": MAC, "action": "flash"})
        self.assertEqual(status, 404)


class ClientHelperTests(unittest.TestCase):
    def test_scrub_drops_passwords_at_any_depth(self):
        pc = plugin_client()
        out = pc.scrub_device_secrets({"a": [{"wifi_password": "x", "password_set": True}],
                                       "password": "y", "b": {"wifi_password": "z", "ip": "1"}})
        self.assertEqual(out, {"a": [{"password_set": True}], "b": {"ip": "1"}})

    def test_validate_device_job_normalises(self):
        pc = plugin_client()
        self.assertEqual(pc.validate_device_job({"device": MAC, "action": "flash"}),
                         {"device": MAC, "action": "flash", "params": {}})
        self.assertEqual(pc.DEVICE_JOB_ACTIONS, ("flash",))
        for bad in ({"device": MAC, "action": "flash", "timeout_ms": True},
                    {"device": MAC, "action": "config"}, {"device": MAC, "action": "reboot"}):
            with self.assertRaises(pc.PluginError):
                pc.validate_device_job(bad)


class PanelSourceTests(unittest.TestCase):
    """plugins.html: ONE device-config section (board picker, the fields,
    Build & Flash + variant), the viewer routes, the password write-only,
    and everything of the old two-part UI gone."""

    def setUp(self):
        self.src = (ROOT / "plugins.html").read_text()
        start = self.src.index("// \u2500\u2500 Device-config section")
        self.block = self.src[start:self.src.index("function managedPluginSection(")]

    def test_routes_and_controls(self):
        for needle in ('"/device-config"', '"/device-job"', '"/device-job/"', "p.device_config",
                       'id: "dcBoard"', 'id: "dcVariant"', 'id: "dcFlash"', 'id: "dcStatus"',
                       'text: "Build & Flash"', "Open network (no password)",
                       "blank = keep the password from the last flash",
                       'action: "flash"', "FLASH_TIMEOUT_MS = 900000"):
            self.assertIn(needle, self.src, needle)

    def test_old_ui_is_gone(self):
        for gone in ("Save build defaults", "build_defaults", "Build defaults", "Save to board",
                     "Reset to flashed", '"Reboot"', "set on board", "reboot pending",
                     "pending_reboot", "dc-tag", "dc-badge", "dc-board-head", "buildDefaultsForm",
                     "boardCard", "Clear password", 'action: "config"', '"reboot"'):
            self.assertNotIn(gone, self.src, gone)

    def test_busy_disables_every_control(self):
        busy = self.block[self.block.index("function setDeviceBusy("):]
        busy = busy[:busy.index("\n}\n")]
        self.assertIn('querySelectorAll("input, select, button")', busy)
        self.assertIn("el.disabled = !!busy", busy)

    def test_password_field_is_never_filled(self):
        fill = self.block[self.block.index("function fillBoardFields("):]
        fill = fill[:fill.index("\n}\n")]
        self.assertIn('if (inp.type === "password") { inp.value = ""; continue; }', fill)
        params = self.block[self.block.index("function flashParams("):]
        params = params[:params.index("\n}\n")]
        self.assertIn('params.wifi_password = ""', params)      # Open network ticked
        self.assertIn("else if (pw && pw.value)", params)       # blank = left out
        self.assertNotIn("firmware_dir", params)
        # No values through HTML strings in the section.
        self.assertNotIn("innerHTML", self.block)


if __name__ == "__main__":
    unittest.main()
