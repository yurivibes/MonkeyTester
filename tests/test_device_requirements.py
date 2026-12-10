"""DEVICE lines (spec vt-specs/simulators-emulators.md): the shared parser and
device matching, the runner's device choice and per-device scheduling with
the UNAVAILABLE rules, the build plugin `devices` passthrough, the Build &
Test `devices` field and its handoff to the runner's argv."""
import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "mt-tests" / "scripts"
sys.path.insert(0, str(SCRIPTS))
with patch.dict(os.environ, {"VISION_TESTS_DIR": tempfile.mkdtemp()}):
    import test_runner_core as core
    import run_on_device
import build_plugin_client as bpc
import device_requirements as dr
import plugin_client
import app
import builds
from tests import fake_mobile_controller
from tests.build_fixture import BUILD_ID, add_build
from tests.fake_build_plugin import REPO, FakeBuildPlugin
from tests.test_app_api import ServerCase
from tests.test_build_failed import submit
from tests.test_builds import BuildCase

PHONE = {"id": "ZA2235GDS8", "platform": "android", "kind": "physical", "model": "moto g", "name": None}
AVD = {"id": "avd-MT_Pixel_9_API_36", "platform": "android", "kind": "emulator", "model": None,
       "name": "MT_Pixel_9_API_36"}
IPHONE = {"id": "00008030-000C50D42EE3802E", "platform": "ios", "kind": "physical", "model": None, "name": None}
SIM = {"id": "5A1C0F7E-2B3D-4E5F-8A9B-0C1D2E3F4A5B", "platform": "ios", "kind": "simulator",
       "model": "iPhone 16", "name": "iPhone 16"}
ALL = [PHONE, AVD, IPHONE, SIM]


def req(value):
    parsed, error = dr.parse_device_line(value)
    assert error is None, error
    return parsed


class ParserTests(unittest.TestCase):
    def test_platform_kind_and_names(self):
        self.assertEqual(dr.parse_device_line("ios, physical"),
                         ({"raw": "ios, physical", "platform": "ios", "kind": "physical", "names": []}, None))
        self.assertEqual(dr.parse_device_line("  Android ,VIRTUAL =  MT_Pixel ,  avd-Other "),
                         ({"raw": "Android ,VIRTUAL = MT_Pixel , avd-Other", "platform": "android",
                           "kind": "virtual", "names": ["MT_Pixel", "avd-Other"]}, None))

    def test_malformed_lines(self):
        for value, needle in (("", "expected DEVICE:"), ("ios", "expected DEVICE:"),
                              ("ios, physical, extra", "expected DEVICE:"),
                              ("windows, physical", "platform must be ios or android"),
                              ("ios, any", "kind must be physical or virtual"),
                              ("ios, virtual =", "name a device after '='"),
                              ("ios, virtual = a,,b", "name a device after '='")):
            parsed, error = dr.parse_device_line(value)
            self.assertIsNone(parsed, value)
            self.assertIn(needle, error, value)
            self.assertIn("malformed DEVICE line", error)

    def test_a_case_needs_a_line_and_every_line_well_formed(self):
        self.assertEqual(dr.parse_device_lines([]), ([], dr.NO_DEVICE_LINE))
        self.assertEqual(dr.NO_DEVICE_LINE, "INSTRUCTION.txt has no DEVICE line")
        reqs, error = dr.parse_device_lines(["ios, physical", "android, virtual = MT_Pixel"])
        self.assertIsNone(error)
        self.assertEqual([(r["platform"], r["kind"]) for r in reqs], [("ios", "physical"), ("android", "virtual")])
        reqs, error = dr.parse_device_lines(["ios, physical", "ios, sometimes"])
        self.assertEqual(reqs, [])
        self.assertIn("kind must be physical or virtual", error)

    def test_instruction_header_collects_device_lines_in_order(self):
        opts, body = core.parse_instruction_options(
            "# setup\nMODE: once\nDEVICE: ios, physical\ndevice: Android, virtual = MT_Pixel\n"
            "SYSTEM: WAIT 1\nDEVICE: ios, virtual\n")
        self.assertEqual(opts["device"], ["ios, physical", "Android, virtual = MT_Pixel"])
        self.assertNotIn("DEVICE: ios, physical", body)
        self.assertIn("DEVICE: ios, virtual", body)  # after the header: not a header key

    def test_device_is_a_reserved_step_name(self):
        self.assertIn("DEVICE", plugin_client.RESERVED_STEP_NAMES)
        self.assertEqual(plugin_client.plugin_name_problem("DEVICE")[1], "reserved_name")


class MatchingTests(unittest.TestCase):
    def test_platform_and_kind(self):
        self.assertEqual(dr.matching_devices(req("android, physical"), ALL), [PHONE])
        self.assertEqual(dr.matching_devices(req("android, virtual"), ALL), [AVD])
        self.assertEqual(dr.matching_devices(req("ios, virtual"), ALL), [SIM])
        self.assertEqual(dr.matching_devices(req("ios, physical"), ALL), [IPHONE])

    def test_a_device_without_kind_is_a_phone(self):
        old = {"id": "R58N123", "platform": "android", "model": "Galaxy"}
        self.assertTrue(dr.device_matches(req("android, physical"), old))
        self.assertFalse(dr.device_matches(req("android, virtual"), old))

    def test_names_match_id_controller_name_avd_name_and_friendly_name(self):
        friendly = {IPHONE["id"]: "Yuri's iPhone"}
        for value, device in (("ios, physical = 00008030-000c50d42ee3802e", IPHONE),
                              ("ios, physical = YURI'S IPHONE", IPHONE),
                              ("ios, virtual = iphone 16", SIM),
                              ("android, virtual = mt_pixel_9_api_36", AVD),
                              ("android, virtual = avd-MT_Pixel_9_API_36", AVD)):
            self.assertEqual(dr.matching_devices(req(value), ALL, friendly), [device], value)
        self.assertEqual(dr.matching_devices(req("ios, physical = Yuri's iPhone"), ALL), [])
        # The kind still has to match: a simulator's name doesn't pick a phone.
        self.assertEqual(dr.matching_devices(req("ios, physical = iPhone 16"), ALL), [])

    def test_unmet_reasons(self):
        self.assertIsNone(dr.unmet(req("ios, virtual = iPhone 16"), ALL))
        self.assertEqual(dr.unmet(req("ios, virtual = iPhone 99"), ALL), "not found on the Mobile Controller")
        self.assertEqual(dr.unmet(req("ios, virtual = iPhone 16, iPhone 99"), ALL),
                         "iPhone 99 not found on the Mobile Controller")
        self.assertEqual(dr.unmet(req("android, virtual"), [PHONE]), "no Android emulator on the Mobile Controller")
        self.assertEqual(dr.unmet(req("ios, physical"), [SIM], where=dr.IN_RUN),
                         "no iOS physical device among this run's devices")

    def test_case_problems_read_like_the_spec(self):
        problems = dr.case_problems(["ios, virtual = iPhone 99"], ALL)
        self.assertEqual([dr.describe("onboarding", p) for p in problems],
                         ["onboarding: ios, virtual = iPhone 99 — not found on the Mobile Controller"])
        self.assertEqual([dr.describe("eula", p) for p in dr.case_problems([], ALL)],
                         ["eula: INSTRUCTION.txt has no DEVICE line"])
        self.assertEqual(dr.case_problems(["ios, physical", "android, virtual"], ALL), [])

    def test_friendly_names_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "device_names.json"
            path.write_text(json.dumps({"ZA2235GDS8": "Lab moto", "/dev/video0": "card"}))
            self.assertEqual(dr.read_device_names(path), {"ZA2235GDS8": "Lab moto"})
            path.write_text(json.dumps([{"adb_host": "1.2.3.4:5555", "name": "Old"}]))
            self.assertEqual(dr.read_device_names(path), {"1.2.3.4:5555": "Old"})
            self.assertEqual(dr.read_device_names(Path(d) / "missing.json"), {})


def make_case(root, name, header, tests=("01_a.txt",)):
    d = Path(root) / name
    d.mkdir(parents=True)
    (d / "INSTRUCTION.txt").write_text(header + "MODE: once\n")
    for t in tests:
        (d / t).write_text("SYSTEM: WAIT 0\n")


class SchedulingCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, core, "_multi_case_root", None)
        old_root, old_run_root = core.PROJECT_ROOT, core.RUN_ROOT
        self.addCleanup(setattr, core, "RUN_ROOT", old_run_root)
        self.addCleanup(core._set_project_root, old_root)
        core.RUN_ROOT = Path(self.tmp.name) / "run_1"
        core._set_project_root(core.RUN_ROOT)
        self.cases = Path(self.tmp.name) / "cases"

    def resolve(self):
        args = argparse.Namespace(test_files=None, test_file=None, test_dir=str(self.cases),
                                  verbose=False, no_video=True, branch=None)
        with redirect_stdout(io.StringIO()):
            return args, core.resolve_test_files(args)


class PlanTests(SchedulingCase):
    def test_each_device_runs_only_the_cases_its_lines_select(self):
        make_case(self.cases, "a-both", "DEVICE: android, physical\nDEVICE: ios, virtual\n")
        make_case(self.cases, "b-iphone", "DEVICE: ios, physical\n")
        make_case(self.cases, "c-sim-named", "DEVICE: ios, virtual = iPhone 16\n")
        _, files = self.resolve()
        per_device, unavailable = core.plan_device_tests(files, [PHONE, IPHONE, SIM])
        names = {k: [core.test_name_of(f) for f in v] for k, v in per_device.items()}
        self.assertEqual(unavailable, {})
        self.assertEqual(names, {PHONE["id"]: ["a-both__01_a"], IPHONE["id"]: ["b-iphone__01_a"],
                                 SIM["id"]: ["a-both__01_a", "c-sim-named__01_a"]})

    def test_unavailable_rules(self):
        make_case(self.cases, "a-none", "")
        make_case(self.cases, "b-bad", "DEVICE: ios, sometimes\n")
        make_case(self.cases, "c-named", "DEVICE: ios, virtual = iPhone 99\n")
        make_case(self.cases, "d-kind", "DEVICE: android, virtual\nDEVICE: android, physical\n")
        make_case(self.cases, "e-ok", "DEVICE: android, physical\n")
        _, files = self.resolve()
        per_device, unavailable = core.plan_device_tests(files, [PHONE, IPHONE])
        reasons = {core.test_name_of(f): r for f, r in unavailable.items()}
        self.assertEqual(reasons["a-none__01_a"], "INSTRUCTION.txt has no DEVICE line")
        self.assertIn("malformed DEVICE line 'ios, sometimes'", reasons["b-bad__01_a"])
        self.assertEqual(reasons["c-named__01_a"],
                         "DEVICE ios, virtual = iPhone 99 — not found among this run's devices")
        self.assertEqual(reasons["d-kind__01_a"],
                         "DEVICE android, virtual — no Android emulator among this run's devices")
        self.assertNotIn("e-ok__01_a", reasons)
        self.assertEqual([core.test_name_of(f) for f in per_device[PHONE["id"]]], ["e-ok__01_a"])
        self.assertEqual(per_device[IPHONE["id"]], [])

    def test_a_named_device_left_unticked_makes_the_case_unavailable(self):
        make_case(self.cases, "a", "DEVICE: android, virtual = MT_Pixel_9_API_36\n")
        _, files = self.resolve()
        _, unavailable = core.plan_device_tests(files, [PHONE])  # the AVD isn't in the run
        self.assertIn("not found among this run's devices", unavailable[files[0]])

    def test_hand_picked_devices_run_every_case_whatever_the_lines_say(self):
        # run_364: android + ios lines, only the phone ticked -> runs on the phone.
        make_case(self.cases, "a-both", "DEVICE: android, physical\nDEVICE: ios, physical\n")
        # A ticked device no line selects still runs the case (it may fail).
        make_case(self.cases, "b-iphone", "DEVICE: ios, physical\n")
        make_case(self.cases, "c-none", "")
        _, files = self.resolve()
        per_device, unavailable = core.plan_device_tests(files, [PHONE], picked=True)
        self.assertEqual(unavailable, {})
        self.assertEqual([core.test_name_of(f) for f in per_device[PHONE["id"]]],
                         ["a-both__01_a", "b-iphone__01_a", "c-none__01_a"])


class RunDeviceTestsTests(SchedulingCase):
    def test_unavailable_tests_stay_unavailable_and_a_failure_still_cancels_the_rest(self):
        make_case(self.cases, "a", "", ("1.txt",))
        make_case(self.cases, "b", "", ("1.txt", "2.txt"))
        make_case(self.cases, "c", "", ("1.txt",))
        args, files = self.resolve()
        by_name = {core.test_name_of(f): f for f in files}
        unavailable = {by_name["a__1"]: "INSTRUCTION.txt has no DEVICE line",
                       by_name["c__1"]: "DEVICE ios, physical — no iOS physical device among this run's devices"}
        pending = core.PROJECT_ROOT / "pending_tests.json"
        with redirect_stdout(io.StringIO()), \
                patch.object(core, "run_test", side_effect=[False]) as run_test, \
                patch.object(core, "check_visual_config"), \
                patch.object(core, "uninstall_apk_from_device"):
            passed, failed, ok = core._run_device_tests(files, None, "com.example", None, args, pending, [],
                                                        None, unavailable=unavailable)
        self.assertEqual(run_test.call_count, 1)  # b__1 fails; a__1 and c__1 never run
        self.assertEqual((passed, failed, ok), (0, 1, False))
        statuses = {t["name"]: t["status"] for t in json.loads(pending.read_text())["tests"]}
        self.assertEqual(statuses, {"a__1": "unavailable", "b__1": "failed", "b__2": "cancelled",
                                    "c__1": "unavailable"})
        result = json.loads((core.RESULTS_DIR / "a__1_result.json").read_text())
        self.assertEqual((result["status"], result["error"]), ("UNAVAILABLE", "INSTRUCTION.txt has no DEVICE line"))
        meta = json.loads((core.PROJECT_ROOT / "run_metadata.json").read_text())
        self.assertEqual((meta["failed"], meta["cancelled"], meta["unavailable"], meta["total"]), (1, 1, 2, 3))

    def test_only_unavailable_tests_fail_the_device_without_running_anything(self):
        make_case(self.cases, "a", "", ("1.txt",))
        args, files = self.resolve()
        pending = core.PROJECT_ROOT / "pending_tests.json"
        with redirect_stdout(io.StringIO()), patch.object(core, "run_test") as run_test, \
                patch.object(core, "check_visual_config"):
            result = core._run_device_tests(files, None, None, None, args, pending, [], None,
                                            unavailable={files[0]: "INSTRUCTION.txt has no DEVICE line"})
        run_test.assert_not_called()
        self.assertEqual(result, (0, 0, False))

    def test_device_tests_are_recorded_for_the_run_page(self):
        core.initialize_multi_device_run([PHONE["id"]], ios_devices=[SIM["id"]],
                                         device_tests={PHONE["id"]: ["a__1"], SIM["id"]: ["a__1", "b__1"]})
        meta = json.loads((core.RUN_ROOT / "run_metadata.json").read_text())
        self.assertEqual({d["id"]: d["tests"] for d in meta["devices"]},
                         {"device_1": ["a__1"], "ios_device_1": ["a__1", "b__1"]})


class WaitForRunDevicesTests(unittest.TestCase):
    def setUp(self):
        p = patch.object(run_on_device.core, "initialize_run_progress")
        self.progress = p.start()
        self.addCleanup(p.stop)
        p = patch.object(run_on_device.device_requirements, "read_device_names", return_value={})
        p.start()
        self.addCleanup(p.stop)

    def run_wait(self, answers, explicit=(), lines=(), wait_platforms=None, timeout=30):
        with patch.object(run_on_device.controller, "list_devices", side_effect=answers) as listed, \
                redirect_stdout(io.StringIO()):
            out = run_on_device.wait_for_run_devices(list(explicit), [req(v) for v in lines],
                                                     wait_platforms, timeout=timeout, poll_secs=0)
        return out, listed.call_count

    def test_devices_are_the_union_of_what_the_lines_select(self):
        (devices, chosen, note), calls = self.run_wait(
            [(ALL, None)], lines=["ios, virtual", "android, physical", "ios, virtual = iPhone 16"])
        self.assertEqual((chosen, note, calls), ([SIM["id"], PHONE["id"]], None, 1))

    def test_waits_for_a_physical_device_a_line_needs(self):
        (_, chosen, note), calls = self.run_wait(
            [([], "controller unreachable"), ([SIM], None), ([SIM, IPHONE], None)],
            lines=["ios, physical", "ios, virtual"])
        self.assertEqual((chosen, note, calls), ([IPHONE["id"], SIM["id"]], None, 3))
        self.assertEqual({c.args[0] for c in self.progress.call_args_list}, {"waiting_for_devices"})
        self.assertIn("an iPhone", self.progress.call_args_list[-1].args[1])

    def test_never_waits_for_a_simulator_or_emulator(self):
        (_, chosen, note), calls = self.run_wait([([PHONE], None)], lines=["ios, virtual = iPhone 99"])
        self.assertEqual((chosen, note, calls), ([], None, 1))

    def test_only_the_wait_platforms_are_waited_for(self):
        (_, chosen, _), calls = self.run_wait([([PHONE], None)], lines=["android, physical", "ios, physical"],
                                              wait_platforms={"android"})
        self.assertEqual((chosen, calls), ([PHONE["id"]], 1))

    def test_gives_up_and_says_what_it_waited_for(self):
        (_, chosen, note), _ = self.run_wait(
            [([], None)] * 3, lines=["ios, physical = Yuri's iPhone"], timeout=0)
        self.assertEqual(chosen, [])
        self.assertEqual(note, "Gave up after 0s waiting for Yuri's iPhone to connect")

    def test_explicit_ids_are_the_devices_and_missing_ones_are_waited_for(self):
        (_, chosen, note), calls = self.run_wait(
            [([SIM], None), ([SIM, PHONE], None)], explicit=[PHONE["id"], SIM["id"]],
            lines=["ios, physical"])
        self.assertEqual((chosen, note, calls), ([PHONE["id"], SIM["id"]], None, 2))

    def test_default_limit_is_five_minutes(self):
        self.assertEqual(run_on_device.DEFAULT_CONNECT_WAIT_SECS, 300)


class RunnerEndToEndTests(unittest.TestCase):
    """run_on_device.py against the fake controller: no device step runs
    because every case is UNAVAILABLE, and the run says why per test."""

    def test_unmet_cases_are_unavailable_on_the_runs_device(self):
        server, url = fake_mobile_controller.start([AVD, SIM])
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as d:
            cases = Path(d) / "tests"
            make_case(cases, "a-none", "")
            make_case(cases, "b-named", "DEVICE: ios, virtual = iPhone 99\n")
            make_case(cases, "c-avd", "DEVICE: android, virtual = MT_Pixel_9_API_36\n"
                                      "DEVICE: android, physical\n")
            out = Path(d) / "out"
            out.mkdir()
            env = {k: v for k, v in os.environ.items() if "CONTROLLER" not in k and "PLUGIN" not in k}
            env.update(CONTROLLER_URL=url, VISION_TESTS_DIR=d, MT_DEVICE_CONNECT_WAIT_SECS="0")
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "run_on_device.py"), "--test-dir", str(cases),
                 "--output-dir", str(out), "--wait-for-platform", "android"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
            self.assertEqual(proc.returncode, 1, proc.stdout[-3000:])
            run = next(out.glob("run_*"))
            meta = json.loads((run / "run_metadata.json").read_text())
            # The emulator is the run's only device: the iOS simulator has no app.
            self.assertEqual([(dev["id"], dev["serial"]) for dev in meta["devices"]],
                             [("device_1", AVD["id"])])
            self.assertEqual((meta["unavailable"], meta["passed"], meta["failed"]), (3, 0, 0))
            results = {p.name: json.loads(p.read_text()) for p in (run / "devices" / "device_1" / "results").glob("*.json")}
            self.assertEqual(results["a-none__01_a_result.json"]["error"], "INSTRUCTION.txt has no DEVICE line")
            self.assertEqual(results["b-named__01_a_result.json"]["error"],
                             "DEVICE ios, virtual = iPhone 99 — not found among this run's devices")
            self.assertEqual(results["c-avd__01_a_result.json"]["error"],
                             "DEVICE android, physical — no Android physical device among this run's devices")
            self.assertIn("Gave up after 0s waiting for an Android phone", proc.stdout)

    def test_a_picked_device_runs_a_case_whose_ios_line_is_unmet(self):
        """run_364: the case asks for android AND ios, only the emulator is
        ticked (--device). The case runs there instead of being UNAVAILABLE."""
        server, url = fake_mobile_controller.start([AVD, SIM])
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as d:
            cases = Path(d) / "tests"
            make_case(cases, "a-both", "DEVICE: android, physical\nDEVICE: ios, physical\n")
            out = Path(d) / "out"
            out.mkdir()
            env = {k: v for k, v in os.environ.items() if "CONTROLLER" not in k and "PLUGIN" not in k}
            env.update(CONTROLLER_URL=url, VISION_TESTS_DIR=d, MT_DEVICE_CONNECT_WAIT_SECS="0")
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "run_on_device.py"), "--test-dir", str(cases),
                 "--output-dir", str(out), "--wait-for-platform", "android", "--device", AVD["id"]],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
            self.assertIn("Devices picked by hand", proc.stdout, proc.stdout[-3000:])
            self.assertNotIn("UNAVAILABLE a-both__01_a", proc.stdout)
            self.assertNotIn("TEST UNAVAILABLE", proc.stdout)
            self.assertIn("TEST 1/1: a-both__01_a", proc.stdout, proc.stdout[-3000:])
            meta = json.loads((next(out.glob("run_*")) / "run_metadata.json").read_text())
            self.assertEqual(meta.get("unavailable", 0), 0, proc.stdout[-3000:])

    def test_no_device_at_all_gives_one_stand_in_entry(self):
        server, url = fake_mobile_controller.start([])
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as d:
            cases = Path(d) / "tests"
            make_case(cases, "a", "DEVICE: ios, physical\n")
            out = Path(d) / "out"
            out.mkdir()
            env = {k: v for k, v in os.environ.items() if "CONTROLLER" not in k and "PLUGIN" not in k}
            env.update(CONTROLLER_URL=url, VISION_TESTS_DIR=d, MT_DEVICE_CONNECT_WAIT_SECS="0")
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "run_on_device.py"), "--test-dir", str(cases),
                 "--output-dir", str(out), "--wait-for-platform", "ios", "--ios-bundle-id", "com.x"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
            self.assertEqual(proc.returncode, 1, proc.stdout[-3000:])
            meta = json.loads((next(out.glob("run_*")) / "run_metadata.json").read_text())
            self.assertEqual([(dev["id"], dev["name"], dev["status"]) for dev in meta["devices"]],
                             [("ios_device_1", "No matching device", "unavailable")])
            self.assertIn("no iOS physical device among this run's devices", meta["devices"][0]["error"])


class CasesPassthroughTests(BuildCase):
    def test_devices_pass_through_filtered_to_listed_cases(self):
        self.register()
        FakeBuildPlugin.repos[REPO]["devices"] = {
            "eula": ["ios, physical", "android, virtual = MT_Pixel", 7],
            "ios-eula": [], "../evil": ["ios, physical"], "gone": ["android, physical"]}
        status, body = self.call("GET", f"/api/builds/cases?repo={REPO}&ref=feat%2Fx")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["devices"], {"eula": ["ios, physical", "android, virtual = MT_Pixel"],
                                           "ios-eula": []})
        self.assertEqual(body["requirements"]["ios-eula"], {"lines": [], "error": "INSTRUCTION.txt has no DEVICE line"})
        self.assertEqual([(r["platform"], r["kind"], r["names"]) for r in body["requirements"]["eula"]["lines"]],
                         [("ios", "physical", []), ("android", "virtual", ["MT_Pixel"])])

    def test_an_older_plugin_without_the_key_is_unknown(self):
        self.register()
        status, body = self.call("GET", f"/api/builds/cases?repo={REPO}&ref=feat%2Fx")
        self.assertEqual(status, 200, body)
        self.assertNotIn("devices", body)
        self.assertNotIn("requirements", body)

    def test_client_keeps_only_strings(self):
        self.assertIsNone(bpc.device_lines(None))
        self.assertEqual(bpc.device_lines({"a": ["  ios,   physical ", None], "b": "x", 3: []}),
                         {"a": ["ios, physical"]})


class BuildDevicesTests(BuildCase):
    def setUp(self):
        super().setUp()
        self.register()

    def start(self, **over):
        body = {"repo": REPO, "branch": "feat/x", "platforms": ["android", "ios"], "cases": ["eula"]}
        body.update(over)
        return self.call("POST", "/api/builds", body)

    def test_ticked_devices_are_stored_on_the_build(self):
        status, body = self.start(devices=[SIM["id"], AVD["id"], SIM["id"], "R58N123:5555"])
        self.assertEqual(status, 200, body)
        self.assertEqual(builds.load_build(body["id"])["devices"], [SIM["id"], AVD["id"], "R58N123:5555"])
        # The plugin isn't told: devices matter only to the viewer's run.
        self.assertNotIn("devices", FakeBuildPlugin.started[-1])

    def test_no_devices_is_an_empty_list(self):
        status, body = self.start()
        self.assertEqual(status, 200, body)
        self.assertEqual(builds.load_build(body["id"])["devices"], [])

    def test_invalid_device_ids_are_refused(self):
        for bad in (["--evil"], ["a b"], ["abc"], [7], "ZA2235GDS8", ["x" * 200]):
            status, body = self.start(devices=bad)
            self.assertEqual(status, 400, bad)
            self.assertIn("device", body["error"])
        self.assertEqual(FakeBuildPlugin.started, [])


class HandoffTests(ServerCase):
    """The upload of a build started from the form passes the build's ticked
    devices to the runner as --device, next to --wait-for-platform."""
    TESTS = [("tests", "c/INSTRUCTION.txt", b"DEVICE: android, physical\nMODE: once\n"),
             ("tests", "c/t.txt", b"SYSTEM: WAIT 0\n")]

    def setUp(self):
        super().setUp()
        script = self.root / "fake_runner.py"
        script.write_text(
            "import json, os, sys\n"
            "argv = sys.argv[1:]\n"
            "out = argv[argv.index('--output-dir') + 1]\n"
            "n = 1 + max([int(d[4:]) for d in os.listdir(out) if d.startswith('run_') and d[4:].isdigit()] or [0])\n"
            "run = os.path.join(out, f'run_{n}')\n"
            "os.makedirs(run)\n"
            "json.dump(argv, open(os.path.join(run, 'argv.json'), 'w'))\n")
        for p in (patch.object(app, "RUN_ON_DEVICE_SCRIPT", script),
                  patch.object(app, "UPLOADS_DIR", self.runs / ".uploads"),
                  patch.dict(app._PREVIOUS_RUN, {"proc": None, "run_id": None})):
            p.start()
            self.addCleanup(p.stop)

    def post_for(self, devices, fields, files):
        add_build()
        record = builds.load_build(BUILD_ID)
        record["devices"] = devices
        builds.save_build(record)
        ctype, body = submit.build_multipart({"build_request": BUILD_ID, **fields}, files)
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/run-test", data=body,
                                     method="POST", headers={"Content-Type": ctype})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def argv(self):
        deadline = time.time() + 10
        while time.time() < deadline:
            found = sorted(self.runs.glob("run_*/argv.json"))
            if found:
                return json.loads(found[-1].read_text())
            time.sleep(0.1)
        self.fail("runner never started")

    def test_build_devices_become_the_runs_devices(self):
        status, body = self.post_for([PHONE["id"], SIM["id"]], {"device_mode": "all"},
                                     [("apk", "app.apk", b"PK"), ("ios_app", "app.ipa", b"PK"), *self.TESTS])
        self.assertEqual(status, 200, body)
        argv = self.argv()
        i = argv.index("--device")
        self.assertEqual(argv[i + 1:i + 3], [PHONE["id"], SIM["id"]])
        self.assertEqual([argv[j + 1] for j, a in enumerate(argv) if a == "--wait-for-platform"], ["android", "ios"])

    def test_with_a_build_failure_the_ids_still_go_along(self):
        status, _ = self.post_for([PHONE["id"], IPHONE["id"]], {"device_mode": "all", "build_failed_ios": "x"},
                                  [("apk", "app.apk", b"PK"), *self.TESTS])
        self.assertEqual(status, 200)
        argv = self.argv()
        self.assertIn(IPHONE["id"], argv)
        self.assertIn("ios=x", argv)

    def test_without_ticked_devices_the_runner_picks_them(self):
        status, _ = self.post_for([], {"device_mode": "android"}, [("apk", "app.apk", b"PK"), *self.TESTS])
        self.assertEqual(status, 200)
        self.assertNotIn("--device", self.argv())

    def test_an_invalid_stored_id_never_reaches_argv(self):
        status, _ = self.post_for(["--rm", PHONE["id"]], {"device_mode": "android"},
                                  [("apk", "app.apk", b"PK"), *self.TESTS])
        self.assertEqual(status, 200)
        argv = self.argv()
        self.assertNotIn("--rm", argv)
        self.assertEqual(argv[argv.index("--device") + 1], PHONE["id"])


class ViewerDeviceTests(ServerCase):
    def test_devices_for_pages_carry_match_names(self):
        with patch.object(app, "load_device_names", return_value={IPHONE["id"]: "Lab iPhone"}):
            self.assertEqual(app.device_for_ui(IPHONE)["friendly_name"], "Lab iPhone")
            self.assertEqual(app.device_for_ui(IPHONE)["match_names"],
                             [IPHONE["id"].lower(), "lab iphone"])
            self.assertEqual(app.device_for_ui(AVD)["match_names"],
                             ["avd-mt_pixel_9_api_36", "mt_pixel_9_api_36"])
            # A simulator/AVD shows its controller name.
            self.assertEqual(app.device_for_ui(SIM)["friendly_name"], "iPhone 16")

    def test_run_page_lists_a_device_only_under_its_tests(self):
        run = self.runs / "run_7"
        (run / "devices" / "device_1").mkdir(parents=True)
        (run / "devices" / "ios_device_1").mkdir(parents=True)
        (run / "run_metadata.json").write_text(json.dumps({"devices": [
            {"id": "device_1", "platform": "android", "serial": PHONE["id"], "tests": ["a__1"]},
            {"id": "ios_device_1", "platform": "ios", "serial": "ios:" + SIM["id"], "tests": ["a__1", "b__1"]},
            {"id": "ios_device_2", "platform": "ios", "serial": "ios:X"}]}))
        ids = lambda test: [d["id"] for d in app.get_test_device_videos("run_7", test)["devices"]]  # noqa: E731
        self.assertEqual(ids("a__1"), ["device_1", "ios_device_1", "ios_device_2"])
        self.assertEqual(ids("b__1"), ["ios_device_1", "ios_device_2"])


class BuildPageTests(ServerCase):
    def test_build_page_has_the_device_tables_and_the_warning_box(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/build.html", timeout=10) as resp:
            page = resp.read().decode()
        for needle in ('id="devices-android"', 'id="devices-ios"', "DEVICE lines not met",
                       "<th>UUID</th><th>Friendly name</th><th>Model</th><th>Type</th><th>Available</th>", "watchDevices(",
                       "devices: tickedDevices()", "function tickedPlatforms()",
                       "platforms: selectedPlatforms()"):
            self.assertIn(needle, page)
        # No Platforms picker: the ticked devices decide what is built.
        for needle in ('name="platform"', 'id="platforms"', "Pick at least one platform"):
            self.assertNotIn(needle, page)
        # Unmet DEVICE lines warn but never block the start (user ticks override).
        self.assertNotIn("Fix the missing DEVICE requirements", page)
        # The controller's state check: coloured Available box, Locked warns, Error blocks.
        for needle in ('id="device-locked"', "Locked devices", "function stateCell(d)",
                       "function updateLockedNotice()", "tickedWithCheck('error')",
                       ".device-state.dev-ok { background: var(--pass); }",
                       ".device-state.dev-locked { background: var(--warn); }",
                       ".device-state.dev-error { background: var(--fail); }"):
            self.assertIn(needle, page)

    def test_devices_pass_the_controllers_check_through(self):
        """/devices keeps each entry's `check` as the controller sent it, and
        shut down entries stay without one."""
        server, url = fake_mobile_controller.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with patch.dict(os.environ, {"CONTROLLER_URL": url}):
            devices = {d["id"]: d for d in self.get_json("/devices")}
        self.assertEqual(devices[PHONE["id"]]["check"], {"status": "ok", "reason": ""})
        self.assertEqual(devices[IPHONE["id"]]["check"], {"status": "locked", "reason": "passcode lock"})
        self.assertEqual(devices[SIM["id"]]["check"], {"status": "ok", "reason": ""})
        self.assertNotIn("check", devices[AVD["id"]])
        error = app.device_for_ui(fake_mobile_controller.ERROR_DEVICE, names={})
        self.assertEqual(error["check"], {"status": "error", "reason": "adb: device offline"})


def build_page_functions(*names):
    """The named top-level `function`s (and the STATE_NAMES/CHECK_NAMES maps)
    from build.html's script, for running under node."""
    src = (Path(app.__file__).resolve().parent / "build.html").read_text()
    out = []
    for const in ("STATE_NAMES", "CHECK_NAMES"):
        out.append(re.search(r"(?m)^const " + const + r" = .*;$", src).group(0))
    for name in names:
        m = re.search(r"(?ms)^function " + name + r"\(.*?^}$", src)
        assert m, name
        out.append(m.group(0))
    return "\n".join(out)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class BuildPageDeviceCheckTests(unittest.TestCase):
    """build.html's Available cell and Build & Test blocker, run under node."""

    def run_js(self, devices, ticked, body):
        js = ("function escapeHtml(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;')"
              ".replace(/>/g, '&gt;'); }\n"
              "function attr(s) { return escapeHtml(s || '').replace(/\"/g, '&quot;'); }\n"
              "const PLATFORM_NAMES = { android: 'Android', ios: 'iOS' };\n"
              "const deviceList = " + json.dumps(devices) + ";\n"
              "function tickedDevices() { return " + json.dumps(ticked) + "; }\n"
              "function requirementsKnown() { return true; }\n"
              "function unbuildableTicked() { return []; }\n"
              "let buildablePlatforms = ['android', 'ios'];\n"
              + build_page_functions("deviceCheck", "stateCell", "deviceLabel", "tickedWithCheck",
                                     "tickedPlatforms", "selectedPlatforms", "startBlocker")
              + "\nconsole.log(JSON.stringify(" + body + "));\n")
        res = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    def dev(self, id, state, check=None, name=None):
        d = {"id": id, "platform": "android", "state": state, "friendly_name": name or id}
        if check:
            d["check"] = {"status": check[0], "reason": check[1]}
        return d

    def test_state_cells(self):
        devices = [self.dev("ok", "available", ("ok", "")), self.dev("sim", "booted", ("ok", "")),
                   self.dev("lk", "available", ("locked", "passcode lock")),
                   self.dev("er", "booted", ("error", "adb: device <offline>")),
                   self.dev("old", "available"), self.dev("oldsim", "booted"),
                   self.dev("off", "shutdown"), self.dev("up", "booting"),
                   # A check on a non-available state is ignored.
                   self.dev("odd", "shutdown", ("error", "x"))]
        cells = self.run_js(devices, [], "deviceList.map(stateCell)")
        self.assertEqual(cells, [
            '<td class="dt-state"><span class="device-state dev-ok">Available</span></td>',
            '<td class="dt-state"><span class="device-state dev-ok">Available</span></td>',
            '<td class="dt-state"><span class="device-state dev-locked">Not available</span>'
            '<div class="dt-reason">locked: passcode lock</div></td>',
            '<td class="dt-state"><span class="device-state dev-error">Not available</span>'
            '<div class="dt-reason">error: adb: device &lt;offline&gt;</div></td>',
            '<td class="dt-state">Available</td>', '<td class="dt-state">Booted</td>',
            '<td class="dt-state">Shut down</td>', '<td class="dt-state">Booting</td>',
            '<td class="dt-state">Shut down</td>'])

    def test_platforms_follow_the_ticked_devices(self):
        devices = [self.dev("ok", "available", ("ok", ""), "moto"),
                   dict(self.dev("ip", "available", ("ok", ""), "iPhone"), platform="ios")]
        self.assertEqual(self.run_js(devices, ["ok"], "selectedPlatforms()"), ["android"])
        self.assertEqual(self.run_js(devices, ["ok", "ip"], "selectedPlatforms()"), ["android", "ios"])
        # Nothing ticked: lines known -> nothing to build (Tick at least one device).
        self.assertEqual(self.run_js(devices, [], "[selectedPlatforms(), startBlocker()]"),
                         [[], "Tick at least one device"])

    def test_a_ticked_error_device_blocks_and_a_locked_one_does_not(self):
        devices = [self.dev("ok", "available", ("ok", ""), "moto"),
                   self.dev("lk", "available", ("locked", "passcode lock"), "iPhone"),
                   self.dev("er", "available", ("error", "adb: device offline"), "Pixel")]
        self.assertEqual(self.run_js(devices, ["ok", "lk"], "startBlocker()"), "")
        self.assertEqual(self.run_js(devices, ["ok", "er"], "startBlocker()"),
                         "Pixel is in Error (adb: device offline); untick it")
        self.assertEqual(self.run_js(devices, ["lk"], "tickedWithCheck('locked').map(d => d.id)"), ["lk"])


if __name__ == "__main__":
    unittest.main()
