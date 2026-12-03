"""POST /api/device-action/<id>: stream.html's remote control, relayed to the
Mobile Controller's POST /devices/<id>/actions (fake controller here)."""
import os
import unittest
from unittest.mock import patch

import app
import viewer_auth as auth
from tests import fake_mobile_controller
from tests.test_app_api import TEST_COOKIE, ServerCase, request

PHONE = "ZA2235GDS8"
IPHONE = "00008030-000C50D42EE3802E"


class DeviceActionValidationTests(unittest.TestCase):
    def test_allowed_actions_keep_only_their_known_keys(self):
        cases = [
            ({"action": "tap", "x": 10, "y": 20, "platform": "ios", "bundle_id": "x"},
             {"action": "tap", "x": 10, "y": 20}),
            ({"action": "swipe", "x1": 0, "y1": 1, "x2": 2, "y2": 3, "duration_ms": 300, "extra": 1},
             {"action": "swipe", "x1": 0, "y1": 1, "x2": 2, "y2": 3, "duration_ms": 300}),
            ({"action": "swipe", "x1": 0, "y1": 1, "x2": 2, "y2": 3},
             {"action": "swipe", "x1": 0, "y1": 1, "x2": 2, "y2": 3}),
            ({"action": "long-press", "x": 5, "y": 6, "duration_ms": 800},
             {"action": "long-press", "x": 5, "y": 6, "duration_ms": 800}),
            ({"action": "text", "text": "hello", "x": 1}, {"action": "text", "text": "hello"}),
            ({"action": "keyevent", "code": 3}, {"action": "keyevent", "code": 3}),
            ({"action": "keyevent", "code": 4}, {"action": "keyevent", "code": 4}),
            ({"action": "keyevent", "code": 187}, {"action": "keyevent", "code": 187}),
            ({"action": "swipe-back", "x1": 5}, {"action": "swipe-back"}),
        ]
        for data, expected in cases:
            self.assertEqual(app.validate_device_action(data), expected, data)

    def test_rejects(self):
        bad = [
            {}, {"action": "launch", "bundle_id": "com.x"}, {"action": "terminate"},
            {"action": "unlock"}, {"action": "dismiss-keyboard"}, {"action": ["tap"]},
            {"action": "tap", "x": 1}, {"action": "tap", "x": -1, "y": 1},
            {"action": "tap", "x": 1, "y": app.DEVICE_ACTION_MAX_COORD + 1},
            {"action": "tap", "x": 1.5, "y": 1}, {"action": "tap", "x": True, "y": 1},
            {"action": "tap", "x": "10", "y": 1},
            {"action": "swipe", "x1": 0, "y1": 0, "x2": 1},
            {"action": "swipe", "x1": 0, "y1": 0, "x2": 1, "y2": 1, "duration_ms": 0},
            {"action": "long-press", "x": 1, "y": 1,
             "duration_ms": app.DEVICE_ACTION_MAX_DURATION_MS + 1},
            {"action": "keyevent", "code": 66}, {"action": "keyevent", "code": 26},
            {"action": "keyevent", "code": "3"}, {"action": "keyevent"},
            {"action": "text"}, {"action": "text", "text": ""}, {"action": "text", "text": 5},
            {"action": "text", "text": "a" * (app.DEVICE_ACTION_MAX_TEXT + 1)},
        ]
        for data in bad:
            with self.assertRaises(ValueError, msg=data):
                app.validate_device_action(data)
        self.assertEqual(app.validate_device_action(
            {"action": "text", "text": "a" * app.DEVICE_ACTION_MAX_TEXT})["text"],
            "a" * app.DEVICE_ACTION_MAX_TEXT)


class DeviceActionRouteTests(ServerCase):
    def setUp(self):
        super().setUp()
        self.controller, url = fake_mobile_controller.start()
        self.addCleanup(self.controller.server_close)
        self.addCleanup(self.controller.shutdown)
        self.fake = self.controller.RequestHandlerClass
        patcher = patch.dict(os.environ, {"CONTROLLER_URL": url})
        patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, device, body, **kw):
        return request(self.port, "POST", f"/api/device-action/{device}", body, **kw)

    def test_tap_is_forwarded_with_the_controller_token(self):
        auth.set_service_token("controller", "ctl-token")
        status, _, body = self.post(PHONE, {"action": "tap", "x": 540, "y": 1200, "junk": 1})
        self.assertEqual((status, body), (200, {"ok": True, "value": None}))
        self.assertEqual(self.fake.actions, [(PHONE, {"action": "tap", "x": 540, "y": 1200}, "ctl-token")])

    def test_every_allowed_action_reaches_the_controller(self):
        bodies = [{"action": "swipe", "x1": 10, "y1": 900, "x2": 10, "y2": 100, "duration_ms": 400},
                  {"action": "long-press", "x": 300, "y": 300, "duration_ms": 900},
                  {"action": "text", "text": "héllo wörld"},
                  {"action": "keyevent", "code": 187}]
        self.fake.action_reply = (200, {"ok": True, "value": {"skipped": "keyevent 187"}})
        for body in bodies:
            status, _, out = self.post(IPHONE, body)
            self.assertEqual(status, 200, body)
            self.assertTrue(out["ok"])
        self.assertEqual([(d, p) for d, p, _ in self.fake.actions], [(IPHONE, b) for b in bodies])
        self.assertEqual(out["value"], {"skipped": "keyevent 187"})

    def test_swipe_back_becomes_the_runner_edge_swipe(self):
        status, _, out = self.post(PHONE, {"action": "swipe-back"})
        self.assertEqual(status, 200, out)
        # 1080x2388 screen: x=2 at mid-height to 70% of the width, like SYSTEM: SWIPE_BACK.
        self.assertEqual([(d, p) for d, p, _ in self.fake.actions],
                         [(PHONE, {"action": "swipe", "x1": 2, "y1": 1194, "x2": 756, "y2": 1194,
                                   "duration_ms": 300})])

    def test_swipe_back_without_a_screen_size_is_502(self):
        status, _, out = self.post("UNKNOWN123", {"action": "swipe-back"})
        self.assertEqual(status, 502, out)
        self.assertEqual(self.fake.actions, [])

    def test_bad_requests_are_refused_before_the_controller(self):
        for device, body in ((PHONE, {"action": "launch", "bundle_id": "com.evil"}),
                             (PHONE, {"action": "keyevent", "code": 26}),
                             (PHONE, {"action": "tap", "x": 99999, "y": 1}),
                             (PHONE, {"action": "text", "text": "x" * 501}),
                             ("ab", {"action": "tap", "x": 1, "y": 1}),
                             ("bad%20id", {"action": "tap", "x": 1, "y": 1}),
                             ("-dash-first", {"action": "tap", "x": 1, "y": 1})):
            status, _, out = self.post(device, body)
            self.assertEqual(status, 400, (device, body))
            self.assertIn("error", out)
        status, _, out = request(self.port, "POST", f"/api/device-action/{PHONE}", None,
                                 headers={"Content-Type": "application/json", "Content-Length": "0"})
        self.assertEqual(status, 400)
        self.assertEqual(self.fake.actions, [])

    def test_sign_in_and_same_origin_are_required(self):
        body = {"action": "tap", "x": 1, "y": 1}
        self.assertEqual(self.post(PHONE, body, auth=False)[0], 401)
        self.assertEqual(self.post(PHONE, body, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.post(PHONE, body, headers={"Cookie": TEST_COOKIE,
                                                         "Referer": "http://evil.example/x"},
                                   auth=False)[0], 403)
        # Signed in but neither Origin nor Referer: refused too.
        self.assertEqual(self.post(PHONE, body, headers={"Cookie": TEST_COOKIE}, auth=False)[0], 403)
        self.assertEqual(self.fake.actions, [])

    def test_controller_errors_come_back_as_json(self):
        status, _, out = self.post("UNKNOWN123", {"action": "tap", "x": 1, "y": 1})
        self.assertEqual(status, 404)
        self.assertEqual((out["error"], out["code"]), ("no device UNKNOWN123", "unknown_device"))
        self.fake.action_reply = (400, {"error": {"code": "bad_request", "message": "x out of range"}})
        status, _, out = self.post(PHONE, {"action": "tap", "x": 1, "y": 1})
        self.assertEqual((status, out["error"], out["code"]), (400, "x out of range", "bad_request"))
        self.fake.action_reply = (500, {"error": {"code": "appium", "message": "session died"}})
        status, _, out = self.post(PHONE, {"action": "tap", "x": 1, "y": 1})
        self.assertEqual((status, out["error"], out["controller_status"]), (502, "session died", 500))
        self.fake.action_reply = (401, {"error": {"code": "unauthorized", "message": "bad token"}})
        self.assertEqual(self.post(PHONE, {"action": "tap", "x": 1, "y": 1})[0], 502)

    def test_unreachable_or_unset_controller_is_502(self):
        with patch.dict(os.environ, {"CONTROLLER_URL": "http://127.0.0.1:1"}):
            status, _, out = self.post(PHONE, {"action": "tap", "x": 1, "y": 1})
        self.assertEqual(status, 502)
        self.assertIn("unreachable", out["error"])
        with patch.dict(os.environ, {"CONTROLLER_URL": ""}):
            status, _, out = self.post(PHONE, {"action": "tap", "x": 1, "y": 1})
        self.assertEqual(status, 502)
        self.assertIn("CONTROLLER_URL is not set", out["error"])

    def test_screen_size_is_proxied(self):
        status, _, out = request(self.port, "GET", f"/api/device-screen/{PHONE}")
        self.assertEqual((status, out), (200, {"width": 1080, "height": 2388, "scale": 1}))
        self.assertEqual(request(self.port, "GET", "/api/device-screen/UNKNOWN123")[0], 502)
        self.assertEqual(request(self.port, "GET", "/api/device-screen/x")[0], 400)
        self.assertEqual(request(self.port, "GET", f"/api/device-screen/{PHONE}", auth=False)[0], 401)


class RemoteControlPageTests(ServerCase):
    def test_stream_page_has_the_remote_controls(self):
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/stream.html", timeout=10) as resp:
            page = resp.read().decode()
        for needle in ("/api/device-action/", "/api/device-screen/", 'id="btn-home"', 'id="btn-back"',
                       'id="btn-recents"', 'id="btn-swipe-back"', 'id="text-input"', 'id="btn-screenshot"',
                       "pointerdown", "naturalWidth"):
            self.assertIn(needle, page)


if __name__ == "__main__":
    unittest.main()
