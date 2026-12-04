"""A multi-device run's iOS install progress goes to the iOS device's own
pending_tests.json, never to the Android device that ran before it (which
then showed "Installing the uploaded app on <udid>" on test.html for good)."""
import argparse
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "mt-tests" / "scripts"
sys.path.insert(0, str(SCRIPTS))
with patch.dict(os.environ, {"VISION_TESTS_DIR": tempfile.mkdtemp()}):
    import test_runner_core as core
    import run_on_device

UDID = "00008030-000C50D42EE3802E"


class IosInstallProgressTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        old_root, old_run_root = core.PROJECT_ROOT, core.RUN_ROOT
        self.addCleanup(setattr, core, "RUN_ROOT", old_run_root)
        self.addCleanup(core._set_project_root, old_root)
        core.RUN_ROOT = Path(self.tmp.name) / "run_1"
        core._set_project_root(core.RUN_ROOT)
        # The Android device ran first and finished.
        core.activate_device_output("device_1")
        core.initialize_run_progress("completed_with_failures", "Run finished: 0 passed, 1 failed")
        self.seen_root = None

    def pending(self, device):
        path = core.RUN_ROOT / "devices" / device / "pending_tests.json"
        return json.loads(path.read_text())["progress"]

    def run_ios(self, is_multi=True):
        def fake_run_device_tests(*_args, **_kwargs):
            self.seen_root = core.PROJECT_ROOT
            return 0, 1, False

        args = argparse.Namespace(ios_device=[UDID], device=["ZA2235GDS8"])
        with patch.object(run_on_device.controller, "check_unlocked", return_value=True), \
                patch.object(run_on_device.controller, "uninstall_app"), \
                patch.object(run_on_device.controller, "install_apk", return_value=True), \
                patch.object(run_on_device.time, "sleep"), \
                patch.object(core, "_run_device_tests", side_effect=fake_run_device_tests):
            return run_on_device.run_ios_devices(
                args, "/tmp/app.ipa", "com.example.app", ["t.txt"], [], is_multi)

    def test_install_progress_lands_in_the_ios_device(self):
        self.run_ios()
        self.assertEqual(self.pending("device_1")["phase"], "completed_with_failures")
        ios = self.pending("ios_device_1")
        self.assertEqual(ios["phase"], "installing_apk")
        self.assertIn(UDID, ios["message"])
        self.assertEqual(self.seen_root, core.RUN_ROOT / "devices" / "ios_device_1")

    def test_single_device_run_keeps_the_run_root(self):
        core._set_project_root(core.RUN_ROOT)
        self.run_ios(is_multi=False)
        root = json.loads((core.RUN_ROOT / "pending_tests.json").read_text())["progress"]
        self.assertEqual(root["phase"], "installing_apk")
        self.assertFalse((core.RUN_ROOT / "devices" / "ios_device_1").exists())


if __name__ == "__main__":
    unittest.main()
