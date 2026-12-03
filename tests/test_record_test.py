"""Devices page → Record test: the recorder (recorder.py), its routes
(/api/record/*), logging through POST /api/device-action/<id>, the batch
conversion with a fake AI plugin, and Open PR through a fake build plugin's
POST /repos/<o>/<r>/tests (capability write_tests). Both fakes enforce the
pairing token."""
import json
import os
import re
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import app
import builds
import recorder
from tests.test_platform_steps import core
from tests import fake_mobile_controller
from tests.fake_build_plugin import REPO, FakeBuildPlugin
from tests.fake_build_plugin import start as start_build_plugin
from tests.test_app_api import TEST_COOKIE, TEST_USER, ServerCase, request

PHONE = "ZA2235GDS8"
AI_TOKEN = "ai-pair-token-5678"
BUILD_TOKEN = "build-pair-token-1234"
# The AI plugin's /health `commands` exactly as the spec writes them.
SPEC_COMMANDS = [
    {"name": "CLICK", "usage": "<element description>", "action": "tap"},
    {"name": "INPUT", "usage": "<field description> \"<text>\"", "action": "text"},
    {"name": "VERIFY", "usage": "<what must be on screen>", "action": "check"},
]
PNG = fake_mobile_controller.FRAME


def act(kind, t_start, t_end, frame=PNG, **payload):
    return {"kind": kind, "t_start": t_start, "t_end": t_end, "payload": payload, "frame": frame}


class WaitTests(unittest.TestCase):
    def test_threshold_rounding_and_cap(self):
        cases = [(None, None), (0.4, None), (2.0, None), (2.01, 2.0), (2.24, 2.0), (2.25, 2.5),
                 (2.6, 2.5), (2.75, 3.0), (3.1, 3.0), (7.74, 7.5), (9.8, 10.0), (10.2, 10),
                 (45.0, 10), (600, 10)]
        for gap, want in cases:
            self.assertEqual(recorder.wait_seconds(gap), want, gap)

    def test_line_format(self):
        self.assertEqual(recorder.wait_line(2.5), "SYSTEM: WAIT 2.5")
        self.assertEqual(recorder.wait_line(3.0), "SYSTEM: WAIT 3")
        self.assertEqual(recorder.wait_line(10), "SYSTEM: WAIT 10")
        # The runner parses the line back to the same number of seconds.
        step = core.parse_steps([recorder.wait_line(7.5)])[0]
        self.assertEqual((step["command"], step["system"], step["seconds"]), ("SYSTEM", "WAIT", 7.5))

    def test_waits_sit_between_the_two_actions_only(self):
        actions = [act("swipe", 0.0, 0.5, x1=500, y1=1800, x2=500, y2=300),   # first: no SYSTEM: WAIT before
                   act("swipe", 3.6, 4.0, x1=500, y1=300, x2=500, y2=1800),   # gap 3.1 -> SYSTEM: WAIT 3
                   act("swipe", 5.9, 6.2, x1=100, y1=900, x2=900, y2=950),    # gap 1.9 -> none
                   act("swipe", 8.5, 9.0, x1=900, y1=900, x2=100, y2=950)]    # gap 2.3 -> SYSTEM: WAIT 2.5
        steps, warnings = recorder.build_steps(actions, "AI", SPEC_COMMANDS, None)
        self.assertEqual(steps, "SWIPE: up\nSYSTEM: WAIT 3\nSWIPE: down\nSWIPE: right\nSYSTEM: WAIT 2.5\nSWIPE: left\n")
        self.assertEqual(warnings, [])


class SwipeTests(unittest.TestCase):
    def test_dominant_direction_of_the_finger(self):
        cases = [((500, 1800, 500, 300), "up"), ((500, 300, 520, 1800), "down"),
                 ((900, 1000, 100, 1100), "left"), ((100, 1000, 900, 700), "right"),
                 ((100, 100, 300, 300), "down")]  # a tie counts as vertical
        for (x1, y1, x2, y2), want in cases:
            self.assertEqual(recorder.swipe_direction({"x1": x1, "y1": y1, "x2": x2, "y2": y2}), want)


class StepBuildingTests(unittest.TestCase):
    def setUp(self):
        self.asked = []
        self.answers = {"tap": ' "Login" button.\n', "text": "Email field",
                        "check": "AI: VERIFY Welcome screen", "long_press": "Photo thumbnail"}

    def describe(self, kind, frame, payload):
        self.asked.append((kind, frame, dict(payload)))
        return self.answers[kind]

    def test_lines_use_the_advertised_commands_and_prefix(self):
        actions = [act("tap", 0, 0.2, x=540, y=1200), act("text", 0.5, 0.7, frame=b"other", text="a@b.c"),
                   act("check", 1.0, 1.2)]
        steps, warnings = recorder.build_steps(actions, "MYAI", SPEC_COMMANDS, self.describe)
        self.assertEqual(steps, 'MYAI: CLICK Login button\nMYAI: INPUT Email field "a@b.c"\n'
                                "MYAI: VERIFY Welcome screen\n")
        self.assertEqual(warnings, [])
        # text reuses the tapped element's frame and point.
        self.assertEqual(self.asked[1], ("text", PNG, {"text": "a@b.c", "x": 540, "y": 1200}))

    def test_command_names_come_from_the_plugin_not_the_viewer(self):
        commands = [{"name": "PRESS", "usage": "", "action": "tap"},
                    {"name": "CLICK", "usage": "", "action": "tap"},   # first match wins
                    {"name": "LOOK", "usage": "", "action": "check"}]
        self.answers["check"] = "LOOK Welcome screen"
        steps, warnings = recorder.build_steps(
            [act("tap", 0, 0.1, x=1, y=2), act("check", 0.2, 0.3), act("text", 0.4, 0.5, text="hi")],
            "AI", commands, self.describe)
        self.assertEqual(steps.splitlines()[:2], ["AI: PRESS Login button", "AI: LOOK Welcome screen"])
        # No `text` command: comment + warning, no invented INPUT, no AI call.
        self.assertTrue(steps.splitlines()[2].startswith("# text ("))
        self.assertNotIn("INPUT", steps)
        self.assertEqual(len(warnings), 1)
        self.assertEqual([k for k, _, _ in self.asked], ["tap", "check"])

    def test_home_back_recents_keys_become_system_steps(self):
        actions = [act("keyevent", 0, 0.1, frame=None, code=4), act("keyevent", 0.2, 0.3, frame=None, code=3),
                   act("keyevent", 0.4, 0.5, frame=None, code=187)]
        steps, warnings = recorder.build_steps(actions, "AI", SPEC_COMMANDS, self.describe)
        self.assertEqual(steps, "IF ANDROID: SYSTEM: BACK\nSYSTEM: HOME\nIF ANDROID: SYSTEM: RECENTS\n")
        self.assertEqual(warnings, [])
        self.assertEqual(self.asked, [])  # no AI call
        parsed = core.parse_steps(steps.splitlines())
        self.assertEqual([(s["command"], s["system"]) for s in parsed],
                         [("SYSTEM", "BACK"), ("SYSTEM", "HOME"), ("SYSTEM", "RECENTS")])
        self.assertFalse(any(s.get("error") for s in parsed))

    def test_actions_without_step_syntax_become_comments(self):
        actions = [act("keyevent", 0, 0.1, frame=None, code=66),
                   act("long-press", 0.6, 1.4, x=10, y=20, duration_ms=800)]
        steps, warnings = recorder.build_steps(actions, "AI", SPEC_COMMANDS, self.describe)
        self.assertEqual(steps, "# key 66 (no step for this yet)\n"
                                "# long-press at 10,20 (no step for this yet)\n")
        self.assertEqual(warnings, ["key 66: no step for this yet", "long-press at 10,20: no step for this yet"])
        self.assertEqual(self.asked, [])

    def test_long_press_uses_a_long_press_command_when_advertised(self):
        commands = SPEC_COMMANDS + [{"name": "HOLD", "usage": "<element>", "action": "long_press"}]
        steps, _ = recorder.build_steps([act("long-press", 0, 1, x=10, y=20, duration_ms=900)],
                                        "AI", commands, self.describe)
        self.assertEqual(steps, "AI: HOLD Photo thumbnail\n")

    def test_text_with_a_double_quote_is_refused(self):
        steps, warnings = recorder.build_steps([act("text", 0, 0.1, text='say "hi"')], "AI",
                                               SPEC_COMMANDS, self.describe)
        self.assertTrue(steps.startswith("# text ("))
        self.assertIn("double quote", warnings[0])
        self.assertEqual(self.asked, [])

    def test_ai_failures_and_empty_answers_become_comments(self):
        def broken(*_a):
            raise RuntimeError("model unloaded")
        steps, warnings = recorder.build_steps([act("tap", 0, 0.1, x=5, y=6)], "AI", SPEC_COMMANDS, broken)
        self.assertEqual(steps, "# tap at 5,6 (the AI could not describe it: model unloaded)\n")
        self.assertEqual(len(warnings), 1)
        steps, _ = recorder.build_steps([act("check", 0, 0.1)], "AI", SPEC_COMMANDS, lambda *a: ' "" ')
        self.assertEqual(steps, "# check (the AI gave no description)\n")

    def test_clean_description(self):
        self.assertEqual(recorder.clean_description('CLICK "Sign in"\nbutton.', "AI", "CLICK"), "Sign in button")
        self.assertEqual(recorder.clean_description("AI: CLICK Next", "AI", "CLICK"), "Next")
        self.assertEqual(recorder.clean_description("\u201cOK\u201d  key", "AI", "CLICK"), "OK key")
        # A capitalised word that happens to be a verb is kept.
        self.assertEqual(recorder.clean_description("Input field for email", "AI", ["INPUT"]),
                         "Input field for email")
        self.assertEqual(len(recorder.clean_description("x" * 500)), recorder.MAX_DESCRIPTION)

    def test_parse_commands_drops_malformed_entries(self):
        health = {"commands": SPEC_COMMANDS + [{"name": "lower", "action": "tap"}, {"name": "X"}, "junk"]}
        self.assertEqual(recorder.parse_commands(health), SPEC_COMMANDS)
        self.assertEqual(recorder.parse_commands({}), [])
        self.assertEqual(recorder.png_size(PNG), (1080, 2388))


class RecorderStateTests(unittest.TestCase):
    def setUp(self):
        recorder.reset()
        self.addCleanup(recorder.reset)

    def test_one_active_recording_per_device(self):
        first = recorder.start("alice", PHONE, "moto", "AI", "AI", SPEC_COMMANDS)
        with self.assertRaises(recorder.RecorderError) as cm:
            recorder.start("bob", PHONE, "moto", "AI", "AI", SPEC_COMMANDS)
        self.assertEqual((cm.exception.status, cm.exception.code), (409, "recording_active"))
        # The same user restarting (a reloaded page) replaces the old one.
        second = recorder.start("alice", PHONE, "moto", "AI", "AI", SPEC_COMMANDS)
        self.assertIsNone(recorder.active("alice", "other-device"))
        self.assertIs(recorder.active("alice", PHONE), second)
        with self.assertRaises(recorder.RecorderError):
            recorder.get("alice", first.id)
        with self.assertRaises(recorder.RecorderError):
            recorder.get("bob", second.id)  # not bob's

    def test_idle_recordings_expire(self):
        rec = recorder.start("alice", PHONE, "moto", "AI", "AI", SPEC_COMMANDS)
        rec.touched -= recorder.IDLE_SECS + 1
        self.assertIsNone(recorder.active("alice", PHONE))


class FakeAiPlugin(BaseHTTPRequestHandler):
    """The AI plugin: /health open (with `commands`), /v1/chat/completions
    only with the pairing token, answering by prompt."""
    commands = SPEC_COMMANDS
    name = "AI"
    chats = []
    refused = 0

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
            body = {"ok": True, "contract": "monkeytester-plugin", "contract_version": 1,
                    "plugin": {"name": type(self).name, "default_name": "AI", "renamable": True,
                               "version": "1"}, "capabilities": [], "devices": 1, "error": None}
            if type(self).commands is not None:
                body["commands"] = type(self).commands
            return self.reply(200, body)
        return self.reply(404, {"error": "no route"})

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.headers.get("X-Plugin-Token") != AI_TOKEN:
            type(self).refused += 1
            return self.reply(401, {"error": {"code": "unauthorized", "message": "pairing token required"}})
        if self.path != "/v1/chat/completions":
            return self.reply(404, {"error": "no route"})
        type(self).chats.append(data)
        parts = data["messages"][0]["content"]
        prompt = next(p["text"] for p in parts if p["type"] == "text")
        assert any(p["type"] == "image_url" and p["image_url"]["url"].startswith("data:image/png;base64,")
                   for p in parts)
        if "typed into" in prompt:
            answer = "Email field"
        elif "one short sentence" in prompt:
            answer = "Login screen with an Email field."
        elif "x=540" in prompt:
            answer = '"Login" button'
        else:
            answer = "Email field"
        return self.reply(200, {"choices": [{"message": {"role": "assistant", "content": answer}}]})


class RecordRouteCase(ServerCase):
    def setUp(self):
        super().setUp()
        recorder.reset()
        self.addCleanup(recorder.reset)
        self.controller, url = fake_mobile_controller.start()
        self.addCleanup(self.controller.server_close)
        self.addCleanup(self.controller.shutdown)
        self.fake = self.controller.RequestHandlerClass
        p = patch.dict(os.environ, {"CONTROLLER_URL": url, "MT_PLUGINS": ""})
        p.start()
        self.addCleanup(p.stop)
        app._controller_devices_cache.update(devices=None, at=0.0)
        FakeAiPlugin.commands, FakeAiPlugin.name = SPEC_COMMANDS, "AI"
        FakeAiPlugin.chats, FakeAiPlugin.refused = [], 0
        ai = ThreadingHTTPServer(("127.0.0.1", 0), FakeAiPlugin)
        threading.Thread(target=ai.serve_forever, daemon=True).start()
        self.addCleanup(ai.server_close)
        self.addCleanup(ai.shutdown)
        self.ai_url = f"http://127.0.0.1:{ai.server_address[1]}"
        self.write_config({"visual_plugin_url": self.ai_url, "visual_plugin": "AI",
                           "visual_api_key": AI_TOKEN})

    def write_config(self, cfg):
        path = self.runs / "config.json"
        current = json.loads(path.read_text()) if path.exists() else {}
        current.update(cfg)
        path.write_text(json.dumps(current))

    def post(self, path, body=None, **kw):
        return request(self.port, "POST", path, body if body is not None else {}, **kw)

    def start_recording(self):
        status, _, body = self.post("/api/record/start", {"device": PHONE, "plugin": "AI"})
        self.assertEqual(status, 200, body)
        return body["recording"]


class RecordRouteTests(RecordRouteCase):
    def test_plugins_lists_the_configured_ai_plugin(self):
        FakeAiPlugin.name = "VISION"
        status, _, body = request(self.port, "GET", "/api/record/plugins")
        self.assertEqual(status, 200)
        self.assertEqual(body["plugins"], [{"id": "AI", "label": "VISION", "ok": True,
                                            "commands": SPEC_COMMANDS, "error": None}])
        FakeAiPlugin.commands = None
        _, _, body = request(self.port, "GET", "/api/record/plugins")
        self.assertFalse(body["plugins"][0]["ok"])
        self.assertIn("update the AI plugin", body["plugins"][0]["error"])
        self.write_config({"visual_plugin_url": ""})
        _, _, body = request(self.port, "GET", "/api/record/plugins")
        self.assertEqual(body["plugins"], [])
        self.assertIn("no AI plugin configured", body["error"])

    def test_start_refuses_a_plugin_without_commands(self):
        FakeAiPlugin.commands = None
        status, _, body = self.post("/api/record/start", {"device": PHONE, "plugin": "AI"})
        self.assertEqual((status, body["code"]), (400, "no_commands"))
        self.assertIn("update the AI plugin", body["error"])
        for bad in ({"device": "x", "plugin": "AI"}, {"device": PHONE, "plugin": "OTHER"}, {}):
            self.assertEqual(self.post("/api/record/start", bad)[0], 400, bad)

    def test_a_recorded_session_becomes_steps(self):
        FakeAiPlugin.name = "MYAI"
        rid = self.start_recording()
        self.assertRegex(rid, r"^[0-9a-f]{32}$")
        sends = [{"action": "tap", "x": 540, "y": 1200},
                 {"action": "text", "text": "a@b.c"},
                 {"action": "swipe", "x1": 500, "y1": 1800, "x2": 510, "y2": 300, "duration_ms": 300},
                 {"action": "keyevent", "code": 4},
                 {"action": "swipe-back"}]
        for n, body in enumerate(sends, 1):
            status, _, out = self.post(f"/api/device-action/{PHONE}", body)
            self.assertEqual(status, 200, out)
            self.assertEqual(out["recording"], {"id": rid, "actions": n})
        status, _, out = self.post(f"/api/record/{rid}/check")
        self.assertEqual((status, out), (200, {"actions": 6}))
        # Every action still reached the controller unchanged; Swipe back as the edge swipe.
        edge = {"action": "swipe", "x1": 2, "y1": 1194, "x2": 756, "y2": 1194, "duration_ms": 300}
        self.assertEqual([p for _, p, _ in self.fake.actions], sends[:-1] + [edge])
        # Frames: tap, text, check (swipe/keys need none).
        self.assertEqual(self.fake.frames, [PHONE] * 3)
        # A 3.2 s pause before the swipe.
        rec = recorder._RECORDINGS[rid]
        shift = rec.actions[1]["t_end"] + 3.2 - rec.actions[2]["t_start"]
        for a in rec.actions[2:]:
            a["t_start"] += shift
            a["t_end"] += shift
        status, _, out = self.post(f"/api/record/{rid}/stop")
        self.assertEqual(status, 200, out)
        self.assertEqual(out["steps"], 'MYAI: CLICK Login button\nMYAI: INPUT Email field "a@b.c"\n'
                                       "SYSTEM: WAIT 3\nSWIPE: up\nIF ANDROID: SYSTEM: BACK\n"
                                       "SYSTEM: SWIPE_BACK\nMYAI: VERIFY Login screen with an Email field\n")
        self.assertEqual(out["warnings"], [])
        self.assertEqual(len(FakeAiPlugin.chats), 3)  # tap, text, check
        self.assertEqual(FakeAiPlugin.refused, 0)
        # Discarded after stop: nothing more is logged and stop again is 404.
        _, _, out = self.post(f"/api/device-action/{PHONE}", {"action": "tap", "x": 1, "y": 1})
        self.assertNotIn("recording", out)
        self.assertEqual(self.post(f"/api/record/{rid}/stop")[0], 404)

    def test_the_ai_pairing_token_is_sent(self):
        rid = self.start_recording()
        self.post(f"/api/device-action/{PHONE}", {"action": "tap", "x": 540, "y": 1200})
        self.write_config({"visual_api_key": "wrong-token"})
        _, _, out = self.post(f"/api/record/{rid}/stop")
        self.assertTrue(out["steps"].startswith("# tap at 540,1200 (the AI could not describe it"))
        self.assertEqual(FakeAiPlugin.refused, 1)

    def test_failed_relays_are_not_recorded_and_the_cap_is_409(self):
        rid = self.start_recording()
        self.fake.action_reply = (400, {"error": {"code": "bad_request", "message": "nope"}})
        status, _, out = self.post(f"/api/device-action/{PHONE}", {"action": "tap", "x": 1, "y": 1})
        self.assertEqual(status, 400)
        self.assertNotIn("recording", out)
        self.fake.action_reply = None
        with patch.object(recorder, "MAX_ACTIONS", 2):
            for _ in range(2):
                self.assertEqual(self.post(f"/api/device-action/{PHONE}",
                                           {"action": "keyevent", "code": 3})[0], 200)
            sent = len(self.fake.actions)
            status, _, out = self.post(f"/api/device-action/{PHONE}", {"action": "keyevent", "code": 3})
            self.assertEqual((status, out["code"]), (409, "recording_full"))
            self.assertEqual(len(self.fake.actions), sent)  # not relayed
            self.assertEqual(self.post(f"/api/record/{rid}/check")[0], 409)

    def test_record_routes_need_sign_in_and_same_origin(self):
        self.assertEqual(request(self.port, "GET", "/api/record/plugins", auth=False)[0], 401)
        self.assertEqual(request(self.port, "GET", "/api/record/projects", auth=False)[0], 401)
        body = {"device": PHONE, "plugin": "AI"}
        for path in ("/api/record/start", "/api/record/pr", "/api/record/" + "0" * 32 + "/stop"):
            self.assertEqual(self.post(path, body, auth=False)[0], 401, path)
            self.assertEqual(self.post(path, body, headers={"Cookie": TEST_COOKIE,
                                                            "Origin": "http://evil.example"},
                                       auth=False)[0], 403, path)
        self.assertEqual(recorder._RECORDINGS, {})

    def test_recordings_belong_to_their_user(self):
        rec = recorder.start("someone-else", PHONE, PHONE, "AI", "AI", SPEC_COMMANDS)
        self.assertEqual(self.post(f"/api/record/{rec.id}/stop")[0], 404)
        status, _, body = self.post("/api/record/start", {"device": PHONE, "plugin": "AI"})
        self.assertEqual((status, body["code"]), (409, "recording_active"))
        # Another user's recording doesn't log this user's actions.
        _, _, out = self.post(f"/api/device-action/{PHONE}", {"action": "keyevent", "code": 3})
        self.assertNotIn("recording", out)
        self.assertEqual(rec.actions, [])
        self.assertNotEqual(TEST_USER, "someone-else")


class RecordPrTests(RecordRouteCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.plugin_server, cls.plugin_url = start_build_plugin()

    @classmethod
    def tearDownClass(cls):
        cls.plugin_server.shutdown()
        cls.plugin_server.server_close()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        FakeBuildPlugin.reset()
        FakeBuildPlugin.pairing = BUILD_TOKEN
        FakeBuildPlugin.capabilities = ["logs", "cancel", "write_tests"]
        builds.save_config({"projects": [{"repo": REPO, "plugin": "build-local", "branch": ""}]})
        builds.merge_registry({"build-local": {"url": self.plugin_url, "token": BUILD_TOKEN}})

    def pr(self, **overrides):
        body = {"project": REPO, "base": "master", "case": "eula", "new_case": False,
                "file": "login_recorded.txt", "content": "AI: CLICK Login button\nSYSTEM: WAIT 2.5"}
        body.update(overrides)
        return self.post("/api/record/pr", body)

    def test_projects_say_which_plugin_can_open_prs(self):
        status, _, body = request(self.port, "GET", "/api/record/projects")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["projects"], [{"repo": REPO, "plugin": "build-local", "branch": "",
                                             "write_tests": True, "reason": ""}])
        FakeBuildPlugin.capabilities = ["logs", "cancel"]
        _, _, body = request(self.port, "GET", "/api/record/projects")
        self.assertEqual((body["projects"][0]["write_tests"], body["projects"][0]["reason"]),
                         (False, "plugin can't open PRs"))

    def test_pr_into_an_existing_case(self):
        # The PR body names the device and AI plugin of the last recording.
        FakeAiPlugin.name = "MYAI"
        self.post(f"/api/record/{self.start_recording()}/stop")
        status, _, body = self.pr()
        self.assertEqual(status, 200, body)
        self.assertEqual(body, {"ok": True, "branch": "mt-record/eula-login_recorded-20261202120000",
                                "pr_url": f"https://github.com/{REPO}/pull/12", "pr_number": 12})
        sent = [c for c in FakeBuildPlugin.calls if c[0] == "POST" and c[1].endswith("/tests")]
        self.assertEqual(len(sent), 1)
        _, path, payload, headers = sent[0]
        self.assertEqual(path, "/repos/blackjackfruit/TemperatureSensor-App/tests")
        self.assertEqual(headers.get("X-Plugin-Token"), BUILD_TOKEN)
        self.assertEqual(payload, {
            "base": "master", "case": "eula", "new_case": False, "file": "login_recorded.txt",
            "content": "AI: CLICK Login button\nSYSTEM: WAIT 2.5\n",
            "title": "Add recorded test eula/login_recorded.txt",
            "body": "Recorded on the MonkeyTester Devices page (device moto g power, AI plugin MYAI)."})
        self.assertEqual(FakeBuildPlugin.written[0]["files"],
                         {"mt-tests/eula/login_recorded.txt": "AI: CLICK Login button\nSYSTEM: WAIT 2.5\n"})

    def test_pr_with_a_new_case_adds_instruction_txt(self):
        status, _, body = self.pr(case="onboarding", new_case=True)
        self.assertEqual(status, 200, body)
        sent = [c[2] for c in FakeBuildPlugin.calls if c[0] == "POST" and c[1].endswith("/tests")][0]
        self.assertEqual(sent["instruction"], "MODE: everytime\n")
        self.assertEqual(FakeBuildPlugin.written[0]["files"]["mt-tests/onboarding/INSTRUCTION.txt"],
                         "MODE: everytime\n")

    def test_plugin_error_codes_come_back_verbatim(self):
        status, _, body = self.pr(file="smoke.txt")
        self.assertEqual((status, body["code"]), (409, "file_exists"))
        self.assertIn("mt-tests/eula/smoke.txt already exists", body["error"])
        status, _, body = self.pr(case="eula", new_case=True)
        self.assertEqual((status, body["code"]), (409, "case_exists"))
        status, _, body = self.pr(case="nosuch")
        self.assertEqual((status, body["code"]), (404, "unknown_case"))
        status, _, body = self.pr(base="feat/nope")
        self.assertEqual((status, body["code"]), (404, "unknown_branch"))
        FakeBuildPlugin.tests_status = (403, "forbidden", "Resource not accessible by integration")
        status, _, body = self.pr()
        self.assertEqual((status, body["code"], body["error"]),
                         (403, "forbidden", "Resource not accessible by integration"))
        self.assertEqual(FakeBuildPlugin.written, [])

    def test_a_missing_pairing_token_is_refused_by_the_plugin(self):
        builds.merge_registry({"build-local": {"url": self.plugin_url, "token": ""}})
        status, _, body = self.pr()
        self.assertEqual((status, body["code"], body["plugin_status"]), (502, "unauthorized", 401))
        self.assertEqual(FakeBuildPlugin.written, [])

    def test_bad_names_never_reach_the_plugin(self):
        bad = [{"case": "../etc"}, {"case": "a.b"}, {"case": ""}, {"file": "INSTRUCTION.txt"},
               {"file": "x.md"}, {"file": "../x.txt"}, {"file": ".hidden.txt"}, {"content": "  \n"},
               {"content": "x" * (256 * 1024 + 1)}, {"new_case": "yes"}, {"project": "nope"},
               {"base": "bad branch"}]
        for overrides in bad:
            status, _, body = self.pr(**overrides)
            self.assertEqual(status, 400, overrides)
        self.assertEqual(self.pr(project="other/repo")[0], 400)  # not a project
        self.assertFalse([c for c in FakeBuildPlugin.calls if c[0] == "POST"])

    def test_a_plugin_without_write_tests_is_refused(self):
        FakeBuildPlugin.capabilities = ["logs", "cancel"]
        status, _, body = self.pr()
        self.assertEqual((status, body["code"]), (400, "no_write_tests"))
        self.assertFalse([c for c in FakeBuildPlugin.calls if c[0] == "POST"])


class StreamPageTests(unittest.TestCase):
    def test_record_section_is_on_the_devices_page(self):
        html = (app.Path(app.__file__).parent / "stream.html").read_text()
        for needle in ('id="rec-plugin"', 'id="btn-rec-start"', 'id="btn-rec-stop"', 'id="btn-rec-check"',
                       'id="rec-steps"', 'id="rec-project"', 'id="rec-branch"', 'id="rec-case"',
                       'id="rec-file"', 'id="btn-rec-pr"', "/api/record/plugins", "/api/record/start",
                       "/api/record/pr", "/api/builds/branches", "/api/builds/cases", "New case"):
            self.assertIn(needle, html)
        # Under Apps, and remote control / Type text / Apps are kept.
        self.assertLess(html.index('id="apps-title"'), html.index('id="rec-title"'))
        for kept in ('id="btn-home"', 'id="text-form"', 'id="btn-upload-app"'):
            self.assertIn(kept, html)
        self.assertTrue(re.search(r"file_exists:\s*'a file with that name already exists'", html))


if __name__ == "__main__":
    unittest.main()
