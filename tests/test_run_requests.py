"""POST /api/v1/test-runs and GET /api/v1/test-runs/<id>: an integration
(n8n, a script) starts a Build & Test run by project + branch with the API
token, and every problem is an error answer before anything is built.

The viewer's real HTTP server talks to the fake build plugin and the fake
Mobile Controller.
"""
import json
import os
import urllib.error
import urllib.request
from unittest.mock import patch

import builds
import run_requests
import viewer_auth as auth
from tests import fake_mobile_controller
from tests.fake_build_plugin import REPO, FakeBuildPlugin
from tests.test_builds import BuildCase

ANDROID_PHONE = "ZA2235GDS8"
LOCKED_IPHONE = "00008030-000C50D42EE3802E"
BOOTED_SIM = "5A1C0F7E-2B3D-4E5F-8A9B-0C1D2E3F4A5B"
ROUTE = run_requests.ROUTE


class RunRequestCase(BuildCase):
    devices = None  # controller devices; None = fake_mobile_controller.DEVICES

    def setUp(self):
        super().setUp()
        self.register()
        self.controller, url = fake_mobile_controller.start(self.devices)
        self.addCleanup(self.controller.server_close)
        self.addCleanup(self.controller.shutdown)
        p = patch.dict(os.environ, {"CONTROLLER_URL": url})
        p.start()
        self.addCleanup(p.stop)
        self.token = auth.generate_api_token()

    def api(self, method, path, body=None, token="default"):
        """A request with the API token and no session cookie."""
        token = self.token if token == "default" else token
        headers = {"Content-Type": "application/json", "Cookie": "none=1"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method,
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read() or b"{}")

    def start_run(self, **body):
        return self.api("POST", ROUTE, {"repo": REPO, "branch": "feat/x", **body})

    def set_device_lines(self, lines):
        FakeBuildPlugin.repos[REPO]["devices"] = lines

    def assert_nothing_started(self):
        self.assertEqual(FakeBuildPlugin.started, [])
        self.assertEqual(builds.list_builds(lambda run: {}), [])


class AuthTests(RunRequestCase):
    def test_without_token_or_session_is_401(self):
        status, body = self.api("POST", ROUTE, {"repo": REPO, "branch": "feat/x"}, token=None)
        self.assertEqual(status, 401, body)
        self.assert_nothing_started()

    def test_wrong_token_is_401(self):
        status, body = self.api("POST", ROUTE, {"repo": REPO, "branch": "feat/x"}, token="nope")
        self.assertEqual((status, body["code"]), (401, "unauthorized"))
        self.assert_nothing_started()

    def test_api_token_opens_nothing_else(self):
        for method, path in (("GET", "/api/builds"), ("POST", "/api/builds"), ("GET", "/api/runs"),
                             ("GET", "/api/runs/run_1/result"), ("POST", "/api/run-test")):
            status, _ = self.api(method, path, {} if method == "POST" else None)
            self.assertEqual(status, 401, (method, path))

    def test_ci_token_does_not_open_test_runs(self):
        ci = auth.generate_ci_token()
        status, _ = self.api("POST", ROUTE, {"repo": REPO, "branch": "feat/x"}, token=ci)
        self.assertEqual(status, 401)

    def test_a_removed_token_stops_working(self):
        auth.remove_api_token()
        self.assertEqual(self.start_run()[0], 401)

    def test_admin_generates_and_removes_the_token(self):
        status, body = self.call("POST", "/api/config/api-token", {"generate": True})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["configured"])
        self.assertEqual(body["last4"], body["token"][-4:])
        self.assertEqual(self.api("POST", ROUTE, {"repo": REPO, "branch": "feat/x"}, token=self.token)[0], 401)
        self.token = body["token"]
        self.assertEqual(self.start_run()[0], 202)
        status, info = self.call("GET", "/api/config/api-token")
        self.assertNotIn("token", info)
        self.assertEqual(self.call("POST", "/api/config/api-token", {"remove": True})[1]["configured"], False)
        self.assertEqual(self.start_run()[0], 401)

    def test_a_session_works_too(self):
        status, body = self.call("POST", ROUTE, {"repo": REPO, "branch": "feat/x"})
        self.assertEqual(status, 202, body)
        self.assertNotEqual(builds.load_build(body["id"])["user"], "api")


class StartTests(RunRequestCase):
    def test_defaults_are_everything_on_the_branch(self):
        status, body = self.start_run()
        self.assertEqual(status, 202, body)
        self.assertEqual((body["state"], body["done"]), ("queued", False))
        self.assertEqual(body["cases"], ["eula", "ios-eula"])
        self.assertEqual(body["platforms"], ["android", "ios"])
        self.assertEqual(body["status_url"], f"{ROUTE}/{body['id']}")
        self.assertEqual(FakeBuildPlugin.started[-1], {
            "repo": REPO, "branch": "feat/x", "platforms": ["android", "ios"],
            "cases": ["eula", "ios-eula"], "request_id": body["id"]})
        self.assertEqual(builds.load_build(body["id"])["user"], "api")

    def test_default_platforms_follow_the_cases_device_lines(self):
        self.set_device_lines({"eula": ["android, physical"], "ios-eula": ["ios, virtual"]})
        status, body = self.start_run(cases=["eula"])
        self.assertEqual((status, body["platforms"]), (202, ["android"]), body)
        status, body = self.start_run()
        self.assertEqual((status, body["platforms"]), (202, ["android", "ios"]), body)

    def test_named_devices_pick_the_platforms_and_are_kept(self):
        status, body = self.start_run(devices=[BOOTED_SIM])
        self.assertEqual(status, 202, body)
        self.assertEqual((body["platforms"], body["devices"]), (["ios"], [BOOTED_SIM]))
        self.assertEqual(builds.load_build(body["id"])["devices"], [BOOTED_SIM])

    def test_a_locked_phone_runs_with_a_warning(self):
        status, body = self.start_run(devices=[LOCKED_IPHONE])
        self.assertEqual(status, 202, body)
        self.assertEqual(len(body["warnings"]), 1)
        self.assertIn("locked", body["warnings"][0])

    def test_a_shut_down_simulator_is_runnable(self):
        self.set_device_lines({"eula": ["android, virtual = MT_Pixel_9_API_36"], "ios-eula": ["ios, virtual"]})
        status, body = self.start_run(cases=["eula"])
        self.assertEqual(status, 202, body)

    def test_status_route_reports_the_build_and_its_runs(self):
        _, body = self.start_run()
        status, view = self.api("GET", body["status_url"])
        self.assertEqual(status, 200, view)
        self.assertEqual((view["id"], view["state"], view["runs"]), (body["id"], "queued", []))
        record = builds.load_build(body["id"])
        record["runs"] = [{"run_id": "run_1", "case": "", "platforms": ["android"], "attached": 0,
                           "status": "running"}]
        record["state"] = "testing"
        builds.save_build(record)
        status, view = self.api("GET", body["status_url"])
        self.assertEqual(view["runs"][0]["run_id"], "run_1")
        self.assertTrue(view["runs"][0]["url"].endswith("/test?run=1"))
        self.assertIn(view["runs"][0]["status"], ("running", "failed"))

    def test_unknown_run_id_is_404(self):
        status, body = self.api("GET", f"{ROUTE}/build_000000000000")
        self.assertEqual((status, body["code"]), (404, "not_found"))
        status, body = self.api("GET", f"{ROUTE}/../etc")
        self.assertIn(status, (400, 404))

    def test_a_start_the_plugin_refuses_is_502_dispatch_failed(self):
        FakeBuildPlugin.start_status = (409, "not_configured", "no viewer URL saved")
        status, body = self.start_run()
        self.assertEqual((status, body["code"], body["state"]), (502, "dispatch_failed", "dispatch_failed"))
        self.assertIn("no viewer URL saved", body["error"])


class DetailErrorTests(RunRequestCase):
    def test_bad_bodies_are_400(self):
        for body in ({"branch": "feat/x"}, {"repo": REPO}, {"repo": "nope", "branch": "x"},
                     {"repo": REPO, "branch": "a..b"}, {"repo": REPO, "branch": "x", "platforms": ["web"]},
                     {"repo": REPO, "branch": "x", "cases": []}, {"repo": REPO, "branch": "x", "devices": "abc"},
                     {"repo": REPO, "branch": "x", "apk": "file"}):
            status, answer = self.api("POST", ROUTE, body)
            self.assertEqual((status, answer.get("code")), (400, "bad_request"), body)
        self.assert_nothing_started()

    def test_unknown_project_lists_the_projects(self):
        status, body = self.api("POST", ROUTE, {"repo": "someone/else", "branch": "main"})
        self.assertEqual((status, body["code"], body["projects"]), (404, "unknown_project", [REPO]))
        self.assert_nothing_started()

    def test_unknown_branch(self):
        status, body = self.start_run(branch="feat/missing")
        self.assertEqual((status, body["code"]), (404, "unknown_branch"), body)
        self.assert_nothing_started()

    def test_unknown_case_lists_the_cases(self):
        status, body = self.start_run(cases=["eula", "nope"])
        self.assertEqual((status, body["code"]), (404, "unknown_case"), body)
        self.assertEqual((body["cases"], body["available_cases"]), (["nope"], ["eula", "ios-eula"]))
        self.assert_nothing_started()

    def test_a_branch_without_cases(self):
        FakeBuildPlugin.repos[REPO]["cases"] = []
        status, body = self.start_run()
        self.assertEqual((status, body["code"]), (422, "no_cases"), body)

    def test_missing_build_script(self):
        FakeBuildPlugin.repos[REPO]["recipes"]["feat/x"] = {"ios": False}
        status, body = self.start_run(platforms=["ios"])
        self.assertEqual((status, body["code"], body["path"]), (422, "no_build_script", ".monkeytester/build-ios.sh"))
        # The default skips the platform the branch can't build.
        status, body = self.start_run()
        self.assertEqual((status, body["platforms"]), (202, ["android"]), body)

    def test_a_case_needing_a_platform_without_build_script(self):
        FakeBuildPlugin.repos[REPO]["recipes"]["feat/x"] = {"ios": False}
        self.set_device_lines({"eula": ["android, physical"], "ios-eula": ["ios, virtual"]})
        status, body = self.start_run(cases=["ios-eula"])
        self.assertEqual((status, body["code"]), (422, "no_build_script"), body)
        self.assert_nothing_started()

    def test_platform_the_host_cannot_build(self):
        FakeBuildPlugin.platforms = ["android"]
        status, body = self.start_run(platforms=["ios"])
        self.assertEqual((status, body["code"]), (422, "platform_unsupported"), body)

    def test_missing_or_malformed_device_line(self):
        self.set_device_lines({"eula": [], "ios-eula": ["ios, tablet"]})
        status, body = self.start_run()
        self.assertEqual((status, body["code"]), (422, "invalid_device_line"), body)
        self.assertEqual([p["case"] for p in body["problems"]], ["eula", "ios-eula"])

    def test_unreachable_build_plugin(self):
        builds.merge_registry({"build-local": {"url": "http://127.0.0.1:9", "token": ""}})
        status, body = self.start_run()
        self.assertEqual((status, body["code"]), (502, "plugin_unavailable"), body)


class DeviceErrorTests(RunRequestCase):
    devices = fake_mobile_controller.DEVICES + [fake_mobile_controller.ERROR_DEVICE]

    def ids(self, body):
        return sorted(d["id"] for d in body["available_devices"])

    def test_unknown_device_lists_the_runnable_devices(self):
        status, body = self.start_run(devices=["NOPE1234", ANDROID_PHONE])
        self.assertEqual((status, body["code"]), (409, "devices_unavailable"), body)
        self.assertEqual(body["problems"], [{"device": "NOPE1234", "reason": "not found on the Mobile Controller"}])
        # Every listed device but the one whose state check failed.
        self.assertEqual(self.ids(body), sorted(d["id"] for d in fake_mobile_controller.DEVICES))
        self.assertNotIn(fake_mobile_controller.ERROR_DEVICE["id"], self.ids(body))
        self.assert_nothing_started()

    def test_a_device_that_cannot_run(self):
        status, body = self.start_run(devices=[fake_mobile_controller.ERROR_DEVICE["id"]])
        self.assertEqual((status, body["code"]), (409, "devices_unavailable"), body)
        self.assertIn("adb: device offline", body["problems"][0]["reason"])

    def test_a_device_of_a_platform_not_built(self):
        status, body = self.start_run(platforms=["android"], devices=[BOOTED_SIM])
        self.assertEqual((status, body["code"]), (409, "devices_unavailable"), body)
        self.assertIn("builds only android", body["problems"][0]["reason"])

    def test_device_line_nothing_meets(self):
        self.set_device_lines({"eula": ["android, physical = Pixel 99"], "ios-eula": ["ios, virtual"]})
        status, body = self.start_run()
        self.assertEqual((status, body["code"]), (409, "devices_unavailable"), body)
        self.assertEqual(body["problems"], [{"case": "eula", "line": "android, physical = Pixel 99",
                                             "reason": "not found on the Mobile Controller"}])
        self.assertIn(ANDROID_PHONE, self.ids(body))
        self.assert_nothing_started()

    def test_device_line_naming_a_device_that_cannot_run(self):
        self.set_device_lines({"eula": ["android, physical = 1A2B3C4D5E"], "ios-eula": ["ios, virtual"]})
        status, body = self.start_run(cases=["eula"])
        self.assertEqual((status, body["code"]), (409, "devices_unavailable"), body)
        self.assertIn("can't run", body["problems"][0]["reason"])

    def test_no_device_of_a_platform_without_device_lines(self):
        self.controller.RequestHandlerClass.devices = [d for d in self.devices if d["platform"] == "android"]
        status, body = self.start_run()
        self.assertEqual((status, body["code"]), (409, "devices_unavailable"), body)
        self.assertEqual(body["problems"][0]["platform"], "ios")

    def test_controller_unreachable(self):
        with patch.dict(os.environ, {"CONTROLLER_URL": "http://127.0.0.1:9"}):
            status, body = self.start_run()
        self.assertEqual((status, body["code"]), (503, "controller_unavailable"), body)
        self.assert_nothing_started()


class RunnableTests(RunRequestCase):
    def test_runnable_rules(self):
        D = {d["id"]: d for d in fake_mobile_controller.DEVICES}
        self.assertIsNone(run_requests.not_runnable(D[ANDROID_PHONE]))
        self.assertIsNone(run_requests.not_runnable(D[LOCKED_IPHONE]))
        self.assertIsNone(run_requests.not_runnable(D["avd-MT_Pixel_9_API_36"]))  # shut down: booted on use
        self.assertIn("check failed", run_requests.not_runnable(fake_mobile_controller.ERROR_DEVICE))
        self.assertIn("unauthorized", run_requests.not_runnable(
            {"id": "X1234", "platform": "android", "kind": "physical", "state": "unauthorized"}))
