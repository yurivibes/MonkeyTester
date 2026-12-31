"""Regression tests for defects found in the 2026-12 code audit.

Each class pins one fix; the docstring says what used to go wrong.
"""
import http.client
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
from tests.test_app_api import TEST_COOKIE, ServerCase, request


class ConfigSecretsTests(ServerCase):
    """GET /api/config returned Run/config.json verbatim, so any signed-in
    user (not only admins) could read the AI pairing token (visual_api_key),
    and POST /api/config merged any key, so the token and the addresses it
    is sent to (visual_plugin_url, plugins, controller_url) could be
    rewritten without the dedicated routes' validation, admin gate or
    managed-mode lock."""

    def write_config(self, data):
        (self.runs / "config.json").write_text(json.dumps(data))

    def config(self):
        return json.loads((self.runs / "config.json").read_text())

    def test_get_never_returns_tokens(self):
        self.write_config({"video_size": "50%", "visual_api_key": "pair-secret-4242",
                           "visual_plugin_url": "http://ai:8091",
                           "plugins": {"build-local": {"url": "http://b:8094", "token": "bt-secret"},
                                       "ESP32": "http://e:8091"}})
        status, _, data = request(self.port, "GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertNotIn("visual_api_key", data)
        self.assertNotIn("secret", json.dumps(data))
        self.assertEqual(data["video_size"], "50%")
        self.assertEqual(data["plugins"]["build-local"], {"url": "http://b:8094"})
        self.assertEqual(data["plugins"]["ESP32"], "http://e:8091")

    def test_post_answer_never_returns_tokens(self):
        self.write_config({"visual_api_key": "pair-secret-4242"})
        status, _, data = request(self.port, "POST", "/api/config", {"video_size": "75%"})
        self.assertEqual(status, 200)
        self.assertEqual(data["video_size"], "75%")
        self.assertNotIn("visual_api_key", data)
        self.assertEqual(self.config()["visual_api_key"], "pair-secret-4242")

    def test_route_owned_keys_are_refused_and_nothing_saved(self):
        before = {"visual_api_key": "pair-secret-4242", "visual_plugin_url": "http://ai:8091",
                  "controller_url": "http://ctl:8090", "plugins": {}}
        for body in ({"visual_api_key": "x"}, {"visual_plugin_url": "http://evil:1"},
                     {"visual_plugin": "EVIL"}, {"plugins": {"X": "http://evil:1"}},
                     {"controller_url": "http://evil:1"},
                     {"video_size": "10%", "controller_url": "http://evil:1"}):
            self.write_config(before)
            status, _, data = request(self.port, "POST", "/api/config", body)
            self.assertEqual(status, 400, body)
            self.assertIn("/api/config/", data["error"])
            self.assertEqual(self.config(), before, body)


class MalformedRunMetadataTests(ServerCase):
    """The runner rewrote run_metadata.json in place (open "w" + json.dump),
    and the viewer's get_run_metadata let the JSONDecodeError of a half-written
    or damaged file escape: one such run made /api/runs, /api/projects,
    /api/dashboard and /api/run-status answer 500 for every run."""

    def setUp(self):
        super().setUp()
        good = self.runs / "run_2"
        good.mkdir()
        (good / "run_metadata.json").write_text(json.dumps(
            {"status": "completed", "passed": 1, "failed": 0, "total": 1,
             "timestamp": "2026-12-01 10:00:00"}))
        (self.runs / "run_1" / "run_metadata.json").write_text('{"status": "runn')

    def test_run_list_and_dashboards_survive_a_partial_file(self):
        for path in ("/api/runs", "/api/projects", "/api/dashboard", "/api/run-status",
                     "/api/metadata/run_1", "/api/device-summary/run_1"):
            status, _, _ = request(self.port, "GET", path)
            self.assertEqual(status, 200, path)
        _, _, runs = request(self.port, "GET", "/api/runs")
        by_name = {r["name"]: r for r in runs}
        self.assertEqual(by_name["run_2"]["status"], "Pass")
        self.assertEqual(by_name["run_1"]["status"], "Error")

    def test_non_numeric_counts_do_not_break_the_list(self):
        (self.runs / "run_1" / "run_metadata.json").write_text(json.dumps(
            {"status": "completed", "passed": "3", "failed": None, "total": "3"}))
        status, _, runs = request(self.port, "GET", "/api/runs")
        self.assertEqual(status, 200)
        self.assertEqual({r["name"]: r["status"] for r in runs}["run_1"], "Pass")

    def test_get_run_metadata_returns_none_for_unreadable_json(self):
        self.assertIsNone(app.get_run_metadata("run_1"))
        (self.runs / "run_1" / "run_metadata.json").write_text("[1, 2]")
        self.assertIsNone(app.get_run_metadata("run_1"))


FAKE_FFMPEG = """#!{python}
import sys
with open(sys.argv[-1], "wb") as f:
    f.write({payload!r})
sys.exit({code})
"""


class ConvertVideoCacheTests(ServerCase):
    """/convert-video/ let ffmpeg write straight into the cache file. A
    conversion that failed (or timed out) half-way left a file of 1000+
    bytes there, and every later request served that broken WebM as 200
    without converting again."""

    def setUp(self):
        super().setUp()
        (self.runs / "run_1" / "v.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        patcher = patch.dict(os.environ, {"PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_ffmpeg(self, payload, code):
        script = self.bin / "ffmpeg"
        script.write_text(FAKE_FFMPEG.format(python=sys.executable, payload=payload, code=code))
        script.chmod(0o755)

    def get(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("GET", "/convert-video/run_1/v.mp4", headers={"Cookie": TEST_COOKIE})
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp.status, body

    def cached(self):
        cache = self.runs / ".cache"
        return sorted(p.name for p in cache.iterdir()) if cache.is_dir() else []

    def test_a_failed_conversion_is_not_cached(self):
        self.fake_ffmpeg(b"BROKEN" * 1000, 1)
        self.assertEqual(self.get()[0], 500)
        self.assertEqual(self.cached(), [])
        self.fake_ffmpeg(b"GOODWEBM" * 500, 0)
        self.assertEqual(self.get(), (200, b"GOODWEBM" * 500))

    def test_a_good_conversion_is_cached(self):
        self.fake_ffmpeg(b"GOODWEBM" * 500, 0)
        self.assertEqual(self.get(), (200, b"GOODWEBM" * 500))
        self.fake_ffmpeg(b"OTHER" * 500, 0)
        self.assertEqual(self.get(), (200, b"GOODWEBM" * 500))
        self.assertEqual([n.rsplit(".", 1)[-1] for n in self.cached()], ["webm"])


class DeviceNamesTests(ServerCase):
    """POST /api/config/devices stored any JSON value as a device's name; a
    non-string name then made every run page that shows the device (device
    summary, test devices) answer 500 (AttributeError in
    configured_device_name)."""

    def setUp(self):
        super().setUp()
        self.names = self.root / "device_names.json"
        patcher = patch.object(app, "CONFIG_DEVICES_FILE", self.names)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.runs / "run_1" / "run_metadata.json").write_text(json.dumps(
            {"status": "completed", "devices": [{"id": "device_1", "serial": "abc123",
                                                 "platform": "android"}]}))

    def test_non_string_names_are_refused(self):
        for body in ({"abc123": 5}, {"abc123": {"name": "x"}}, {"abc123": None},
                     {"abc123": "x" * 201}):
            status, _, data = request(self.port, "POST", "/api/config/devices", body)
            self.assertEqual(status, 400, body)
            self.assertIn("string", data["error"])
        self.assertFalse(self.names.exists())
        status, _, data = request(self.port, "POST", "/api/config/devices", {"abc123": "Lab phone"})
        self.assertEqual((status, data), (200, {"abc123": "Lab phone"}))

    def test_a_bad_name_in_the_file_does_not_break_run_pages(self):
        self.names.write_text(json.dumps({"abc123": 5, "def456": "Kept"}))
        status, _, data = request(self.port, "GET", "/api/device-summary/run_1")
        self.assertEqual(status, 200)
        self.assertEqual(data["devices"][0]["name"], "abc123")
        self.assertEqual(app.load_device_names(), {"def456": "Kept"})


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mt-tests" / "scripts"))
with patch.dict(os.environ, {"VISION_TESTS_DIR": tempfile.mkdtemp()}):
    import test_runner_core as core  # noqa: E402


class AtomicRunnerMetadataTests(unittest.TestCase):
    """The runner side of MalformedRunMetadataTests: a write that fails
    half-way (disk full, kill) must leave the previous run_metadata.json
    whole, never a truncated file."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run_root = Path(tmp.name) / "run_7"
        self.run_root.mkdir()
        self.meta = self.run_root / "run_metadata.json"
        self.original = {"status": "running", "passed": 0, "failed": 0, "total": 0,
                         "devices": [{"id": "device_1", "status": "pending"}]}
        self.meta.write_text(json.dumps(self.original))
        for name, value in (("RUN_ROOT", self.run_root), ("PROJECT_ROOT", self.run_root),
                            ("OUTPUTS_DIR", self.run_root / "outputs")):
            patcher = patch.object(core, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def failing_dump(self, obj, fp, *args, **kwargs):
        fp.write('{"status": "runn')
        raise OSError("No space left on device")

    def test_update_root_device_keeps_the_old_file_on_a_failed_write(self):
        with patch.object(core.json, "dump", self.failing_dump):
            with self.assertRaises(OSError):
                core._update_root_device("device_1", status="running")
        self.assertEqual(json.loads(self.meta.read_text()), self.original)
        self.assertEqual(sorted(p.name for p in self.run_root.iterdir()), ["run_metadata.json"])

    def test_update_run_metadata_keeps_the_old_file_on_a_failed_write(self):
        with patch.object(core.json, "dump", self.failing_dump):
            core.update_run_metadata("completed", passed=1, total=1)
        self.assertEqual(json.loads(self.meta.read_text()), self.original)

    def test_writes_still_land(self):
        core._update_root_device("device_1", status="running")
        core.update_run_metadata("completed", passed=1, total=1)
        meta = json.loads(self.meta.read_text())
        self.assertEqual((meta["status"], meta["passed"]), ("completed", 1))
        self.assertEqual(meta["devices"][0]["status"], "running")


if __name__ == "__main__":
    unittest.main()
