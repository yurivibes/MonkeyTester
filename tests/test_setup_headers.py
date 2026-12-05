"""SETUP.txt run-wide header keys (DEVICE, REINSTALL_APP, CLEAR_DATA, MODE).

SETUP.txt at the tests root of a multi-case run mixes `KEY: value` settings
and case names (the run order) in any order. Its keys are defaults for every
case; a case's INSTRUCTION.txt value wins, and a case with DEVICE lines of
its own ignores SETUP's DEVICE lines (replace, never merge).
"""
import argparse
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mt-tests" / "scripts"))
with patch.dict(os.environ, {"VISION_TESTS_DIR": tempfile.mkdtemp()}):
    import test_runner_core as core
import app
import build_plugin_client
from tests.test_app_api import ServerCase

SETUP = ("# GLOBAL\nREINSTALL_APP: true\nDEVICE: android, physical\n"
         "b\nDEVICE: ios, physical\nCLEAR_DATA: first\nMODE: once\nFOO: bar\na\n")


def make(root, files):
    for rel, text in files.items():
        p = Path(root) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


class ParseSetupTests(unittest.TestCase):
    def test_keys_and_case_names_mix_in_any_order(self):
        options, keys, names, unknown = core.parse_setup(SETUP)
        self.assertEqual(options, {"mode": "once", "clear_data": "first", "reinstall_app": True,
                                   "device": ["android, physical", "ios, physical"]})
        self.assertEqual(keys, {"mode", "clear_data", "reinstall_app", "device"})
        self.assertEqual(names, ["b", "a"])
        self.assertEqual(unknown, ["foo"])

    def test_names_only_file_is_unchanged(self):
        options, keys, names, _ = core.parse_setup("# order\nb\n\na\nb\n")
        self.assertEqual((keys, names), (set(), ["b", "a"]))
        self.assertEqual(options["device"], [])


class CaseOptionsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.addCleanup(setattr, core, "_multi_case_root", None)

    def test_case_inherits_every_setup_key(self):
        make(self.root, {"SETUP.txt": SETUP, "a/INSTRUCTION.txt": "# Blank\n", "a/t.txt": "x\n"})
        a = self.root / "a"
        self.assertEqual(core.instruction_device_lines(a), ["android, physical", "ios, physical"])
        self.assertTrue(core.instruction_reinstall_app(a))
        self.assertEqual(core.instruction_clear_data(a), "first")
        self.assertTrue(core.instruction_sets_clear_data(a))
        self.assertEqual(core.case_options(a)[0]["mode"], "once")

    def test_case_values_win_and_device_lines_replace(self):
        make(self.root, {"SETUP.txt": SETUP,
                         "a/INSTRUCTION.txt": "DEVICE: ios, virtual\nREINSTALL_APP: false\n"
                                              "CLEAR_DATA: everytime\nMODE: everytime\n"})
        a = self.root / "a"
        self.assertEqual(core.instruction_device_lines(a), ["ios, virtual"])
        self.assertFalse(core.instruction_reinstall_app(a))
        self.assertEqual(core.instruction_clear_data(a), "everytime")
        self.assertEqual(core.case_options(a)[0]["mode"], "everytime")

    def test_without_setup_nothing_changes(self):
        make(self.root, {"a/INSTRUCTION.txt": "# Blank\n"})
        a = self.root / "a"
        self.assertEqual(core.instruction_device_lines(a), [])
        self.assertFalse(core.instruction_reinstall_app(a))
        self.assertFalse(core.instruction_sets_clear_data(a))

    def test_run_order_ignores_setting_lines(self):
        make(self.root, {"SETUP.txt": SETUP, "a/INSTRUCTION.txt": "", "a/t.txt": "x\n",
                         "b/INSTRUCTION.txt": "", "b/t.txt": "x\n"})
        args = argparse.Namespace(test_files=None, test_file=None, test_dir=str(self.root))
        with redirect_stdout(io.StringIO()) as out:
            files = core.resolve_test_files(args)
        self.assertEqual([core.test_case_of(f) for f in files], ["b", "a"])
        self.assertNotIn("names cases not on disk", out.getvalue())
        self.assertIn("unknown settings (ignored): foo", out.getvalue())

    def test_plan_uses_setup_devices(self):
        make(self.root, {"SETUP.txt": SETUP, "a/INSTRUCTION.txt": "# Blank\n", "a/t.txt": "x\n"})
        devices = [{"id": "ZA1", "platform": "android", "kind": "physical"},
                   {"id": "00008030-AA", "platform": "ios", "kind": "physical"}]
        per_device, unavailable = core.plan_device_tests([str(self.root / "a" / "t.txt")], devices)
        self.assertEqual(unavailable, {})
        self.assertEqual({k: len(v) for k, v in per_device.items()}, {"ZA1": 1, "00008030-AA": 1})

    def test_save_test_sources_copies_setup(self):
        src = self.root / "src"
        make(src, {"SETUP.txt": SETUP, "a/INSTRUCTION.txt": "# Blank\n", "a/t.txt": "x\n"})
        run = self.root / "run_1"
        with patch.object(core, "RUN_ROOT", run):
            args = argparse.Namespace(test_files=None, test_file=None, test_dir=str(src))
            with redirect_stdout(io.StringIO()):
                core.save_test_sources(core.resolve_test_files(args))
        self.assertEqual((run / "tests" / "SETUP.txt").read_text(), SETUP)


class SubmitSendsSetupTests(unittest.TestCase):
    def test_single_case_upload_carries_setup(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci" / "mt-submit"))
        import submit
        with tempfile.TemporaryDirectory() as tmp:
            make(tmp, {"SETUP.txt": SETUP, "a/INSTRUCTION.txt": "# Blank\n", "a/t.txt": "x\n"})
            parts = submit.case_parts([Path(tmp) / "a"], {})
        self.assertIn(("tests", "SETUP.txt", SETUP.encode()), parts)


class ViewerRequirementsTests(unittest.TestCase):
    def test_case_without_lines_takes_setup_devices(self):
        data = app.with_device_requirements({
            "cases": ["a", "b"], "devices": {"a": [], "b": ["ios, virtual"]},
            "setup_devices": ["android, physical", "ios, physical"]})
        req = data["requirements"]
        self.assertEqual([l["raw"] for l in req["a"]["lines"]], ["android, physical", "ios, physical"])
        self.assertIsNone(req["a"]["error"])
        self.assertEqual([l["raw"] for l in req["b"]["lines"]], ["ios, virtual"])

    def test_no_lines_anywhere_is_an_error(self):
        req = app.with_device_requirements({"cases": ["a"], "devices": {"a": []}})["requirements"]
        self.assertEqual(req["a"]["error"], "no DEVICE line in INSTRUCTION.txt or SETUP.txt")

    def test_client_keeps_setup_devices(self):
        client = build_plugin_client.BuildPluginClient.__new__(build_plugin_client.BuildPluginClient)
        bodies = [{"cases": ["a"], "devices": {"a": []}, "setup_devices": [" android,  physical ", 3]},
                  {"cases": ["a"], "devices": {"a": []}},
                  {"cases": ["a"]}]
        outs = []
        for body in bodies:
            with patch.object(build_plugin_client.BuildPluginClient, "_request", return_value=body):
                outs.append(client.cases("o/r", "master"))
        self.assertEqual(outs[0]["setup_devices"], ["android, physical"])
        self.assertEqual(outs[1]["setup_devices"], [])
        self.assertNotIn("setup_devices", outs[2])


class ApiSetupSourceTests(ServerCase):
    def test_multi_case_source_includes_setup(self):
        make(self.runs / "run_1", {
            "devices/device_1/results/a__t_result.json": '{"status": "PASS", "steps": [], "case": "a", "test": "a__t"}',
            "tests/SETUP.txt": SETUP, "tests/a/INSTRUCTION.txt": "# Blank\n", "tests/a/t.txt": "x\n"})
        src = self.get_json("/api/test/run_1/a__t?device=device_1")["test_source"]
        self.assertEqual(src["setup"], SETUP)
        self.assertEqual(src["instruction"], "# Blank\n")


if __name__ == "__main__":
    unittest.main()
