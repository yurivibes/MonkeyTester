"""Platform-only steps: `IF IOS: <step>` / `IF ANDROID: <step>` run on that platform
and are SKIPPED (not failed) on the other one. Also the built-in
`SYSTEM: HOME|BACK|SWIPE_BACK|RECENTS|WAIT <seconds>` step (BACK and RECENTS are Android only:
under IF ANDROID: or in a case whose DEVICE lines are all android)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mt-tests" / "scripts"))
with patch.dict(os.environ, {"VISION_TESTS_DIR": tempfile.mkdtemp()}):
    import test_runner_core as core


class ParseTests(unittest.TestCase):
    def test_prefix_sets_platform_and_parses_the_rest(self):
        steps = core.parse_steps(["IF IOS: AI: CLICK Allow button", "if android: SYSTEM: WAIT 2", "SYSTEM: WAIT 1"])
        self.assertEqual([s["command"] for s in steps], ["AI", "SYSTEM", "SYSTEM"])
        self.assertEqual(steps[0]["args"], "CLICK Allow button")
        self.assertEqual(steps[0]["platform"], "ios")
        self.assertEqual(steps[1]["platform"], "android")
        self.assertNotIn("platform", steps[2])
        self.assertEqual(steps[0]["raw"], "IF IOS: AI: CLICK Allow button")

    def test_prefixed_plugin_step_keeps_its_block(self):
        steps = core.parse_steps([
            "IF IOS: ESP32: expect",
            "    GET /x -> 200",
            "END",
            "SYSTEM: WAIT 1",
        ])
        self.assertEqual(len(steps), 2)
        self.assertEqual((steps[0]["command"], steps[0]["plugin"]), ("ESP32", "ESP32"))
        self.assertEqual(steps[0]["platform"], "ios")
        self.assertEqual(steps[0]["block"], ["GET /x -> 200"])

    def test_without_if_there_is_no_platform(self):
        # `IOS:` alone is not the platform form; it parses as an (unknown) command.
        steps = core.parse_steps(["IOS: AI: CLICK Allow button"])
        self.assertEqual(steps[0]["command"], "IOS")
        self.assertNotIn("platform", steps[0])


class BlockParseTests(unittest.TestCase):
    def test_block_gives_every_step_inside_its_platform(self):
        steps = core.parse_steps([
            "SYSTEM: WAIT 1",
            "IF IOS:",
            " DIFF: SNAPSHOT prompt",
            " # a comment",
            " AI: CLICK Allow button",
            "END IF IOS",
            "IF ANDROID:",
            "  SYSTEM: WAIT 2",
            "end if",
            "SYSTEM: WAIT 3",
        ])
        self.assertEqual([(s["command"], s.get("platform")) for s in steps], [
            ("SYSTEM", None), ("DIFF", "ios"), ("AI", "ios"),
            ("SYSTEM", "android"), ("SYSTEM", None),
        ])
        self.assertFalse(any("error" in s for s in steps))
        self.assertEqual(steps[2]["raw"], "AI: CLICK Allow button")
        self.assertEqual(steps[2]["line"], 5)

    def test_plugin_block_inside_if_block(self):
        steps = core.parse_steps([
            "IF ANDROID:",
            "  ESP32: expect",
            "      GET /x -> 200",
            "  END",
            "  SYSTEM: WAIT 1",
            "END IF",
        ])
        self.assertEqual(len(steps), 2)
        self.assertEqual(steps[0]["block"], ["GET /x -> 200"])
        self.assertEqual([s["platform"] for s in steps], ["android", "android"])
        self.assertNotIn("error", steps[0])

    def test_same_platform_prefix_inside_block_is_fine(self):
        steps = core.parse_steps(["IF IOS:", "IF IOS: SYSTEM: WAIT 1", "END IF"])
        self.assertEqual(steps[0]["platform"], "ios")
        self.assertNotIn("error", steps[0])

    def assertOneError(self, lines, text):
        errors = [s for s in core.parse_steps(lines) if "error" in s]
        self.assertEqual(len(errors), 1, errors)
        self.assertIn(text, errors[0]["error"])
        self.assertNotIn("platform", errors[0])  # fails on every device

    def test_unclosed_block(self):
        self.assertOneError(["IF IOS:", "SYSTEM: WAIT 1"], "has no END IF")

    def test_stray_end_if(self):
        self.assertOneError(["SYSTEM: WAIT 1", "END IF"], "does not close an IF block")

    def test_mismatched_end_if(self):
        self.assertOneError(["IF IOS:", "SYSTEM: WAIT 1", "END IF ANDROID"], "does not match")

    def test_nested_block(self):
        self.assertOneError(["IF IOS:", "IF ANDROID:", "SYSTEM: WAIT 1", "END IF"], "don't nest")

    def test_other_platform_prefix_inside_block(self):
        self.assertOneError(["IF IOS:", "IF ANDROID: SYSTEM: WAIT 1", "END IF"], "is for ANDROID")


class SkipDecisionTests(unittest.TestCase):
    def test_skip_only_on_the_other_platform(self):
        ios, android, both = core.parse_steps(["IF IOS: SYSTEM: WAIT 1", "IF ANDROID: SYSTEM: WAIT 1", "SYSTEM: WAIT 1"])
        with patch.dict(os.environ, {"DEVICE_PLATFORM": "android"}):
            self.assertEqual(core.step_skipped_on_platform(ios), "Only runs on iOS")
            self.assertIsNone(core.step_skipped_on_platform(android))
            self.assertIsNone(core.step_skipped_on_platform(both))
        with patch.dict(os.environ, {"DEVICE_PLATFORM": "ios"}):
            self.assertIsNone(core.step_skipped_on_platform(ios))
            self.assertEqual(core.step_skipped_on_platform(android), "Only runs on Android")


class SystemParseTests(unittest.TestCase):
    def one(self, line):
        steps = core.parse_steps([line])
        self.assertEqual(len(steps), 1)
        return steps[0]

    def assertParseError(self, line, message):
        self.assertEqual(self.one(line).get("error"), message)

    def test_each_action(self):
        for line, action in (("SYSTEM: HOME", "HOME"), ("IF ANDROID: SYSTEM: BACK", "BACK"),
                             ("IF ANDROID: SYSTEM: RECENTS", "RECENTS")):
            step = self.one(line)
            self.assertNotIn("error", step)
            self.assertEqual((step["command"], step["system"], step["args"]), ("SYSTEM", action, action))
        step = self.one("SYSTEM: WAIT 2")
        self.assertEqual((step["command"], step["system"], step["seconds"], step["args"]),
                         ("SYSTEM", "WAIT", 2.0, "WAIT 2"))
        self.assertEqual(self.one("SYSTEM: WAIT 2.5")["seconds"], 2.5)
        self.assertEqual(self.one("SYSTEM: WAIT 0")["seconds"], 0.0)

    def test_command_and_action_are_case_insensitive(self):
        for line in ("system: home", "System: Home", "SYSTEM: hOmE"):
            step = self.one(line)
            self.assertEqual((step["command"], step["system"], step["args"]), ("SYSTEM", "HOME", "HOME"))
            self.assertNotIn("error", step)
        step = self.one("system: wait 1.5")
        self.assertEqual((step["system"], step["seconds"], step["args"]), ("WAIT", 1.5, "WAIT 1.5"))

    def test_missing_action(self):
        self.assertParseError("SYSTEM:", "SYSTEM: at line 1 needs an action: HOME, BACK, SWIPE_BACK, "
                                         "RECENTS or WAIT <seconds>")
        self.assertParseError("SYSTEM:   ", "SYSTEM: at line 1 needs an action: HOME, BACK, SWIPE_BACK, "
                                            "RECENTS or WAIT <seconds>")

    def test_unknown_action(self):
        self.assertParseError("SYSTEM: LOCK", "SYSTEM: LOCK at line 1 is not a system action; "
                                              "use HOME, BACK, SWIPE_BACK, RECENTS or WAIT <seconds>")

    def test_key_actions_take_no_arguments(self):
        for action in ("HOME", "BACK", "SWIPE_BACK", "RECENTS"):
            self.assertParseError(f"SYSTEM: {action} now",
                                  f"SYSTEM: {action} at line 1 takes no arguments")
        self.assertParseError("SYSTEM: home twice", "SYSTEM: HOME at line 1 takes no arguments")

    def test_wait_needs_a_finite_non_negative_number(self):
        msg = "SYSTEM: WAIT at line 1 needs a number of seconds (e.g. SYSTEM: WAIT 2)"
        for line in ("SYSTEM: WAIT", "SYSTEM: WAIT abc", "SYSTEM: WAIT -1", "SYSTEM: WAIT nan",
                     "SYSTEM: WAIT inf", "SYSTEM: WAIT -inf", "SYSTEM: WAIT 2 3", "SYSTEM: WAIT 2s"):
            self.assertParseError(line, msg)

    def test_bare_wait_is_removed(self):
        self.assertParseError("WAIT: 2", "WAIT: at line 1 moved to SYSTEM: WAIT <seconds> "
                                         "(write SYSTEM: WAIT 2)")
        self.assertParseError("wait: 0.5", "WAIT: at line 1 moved to SYSTEM: WAIT <seconds> "
                                           "(write SYSTEM: WAIT 0.5)")
        steps = core.parse_steps(["SYSTEM: HOME", "", "WAIT: 3"])
        self.assertEqual(steps[1]["error"], "WAIT: at line 3 moved to SYSTEM: WAIT <seconds> "
                                            "(write SYSTEM: WAIT 3)")

    def test_errors_carry_the_line_number(self):
        steps = core.parse_steps(["SYSTEM: HOME", "# c", "SYSTEM: JUMP"])
        self.assertIn("at line 3", steps[1]["error"])

    def test_back_and_recents_need_if_android(self):
        for action in ("BACK", "RECENTS"):
            step = self.one(f"SYSTEM: {action}")
            self.assertEqual(step["error"], f"SYSTEM: {action} at line 1 is Android only; put it under "
                                            f"IF ANDROID: (or make every DEVICE line in INSTRUCTION.txt android)")
            self.assertNotIn("platform", step)  # fails on every device, Android too
            step = self.one(f"IF IOS: SYSTEM: {action}")
            self.assertEqual(step["error"], f"SYSTEM: {action} at line 1 is Android only; "
                                            f"it can't run under IF IOS:")
            self.assertNotIn("platform", step)
            steps = core.parse_steps(["IF IOS:", f"  SYSTEM: {action}", "END IF"])
            self.assertIn("Android only", steps[0]["error"])
        self.assertNotIn("error", self.one("SYSTEM: HOME"))

    def test_android_only_case_needs_no_if(self):
        for action in ("BACK", "RECENTS"):
            step = core.parse_steps([f"SYSTEM: {action}"], android_only=True)[0]
            self.assertNotIn("error", step)
            self.assertNotIn("platform", step)
            self.assertIn("error", core.parse_steps([f"IF IOS: SYSTEM: {action}"], android_only=True)[0])

    def test_android_only_is_read_from_the_case_device_lines(self):
        self.assertTrue(core.case_is_android_only(["android, physical"]))
        self.assertTrue(core.case_is_android_only(["android, physical", "android, virtual = Pixel"]))
        self.assertFalse(core.case_is_android_only(["android, physical", "ios, physical"]))
        self.assertFalse(core.case_is_android_only(["ios, physical"]))
        self.assertFalse(core.case_is_android_only([]))
        self.assertFalse(core.case_is_android_only(["android"]))  # malformed
        with tempfile.TemporaryDirectory() as tmp:
            case = Path(tmp)
            test = case / "01_a.txt"
            test.write_text("SYSTEM: BACK\n")
            (case / "INSTRUCTION.txt").write_text("MODE: once\nDEVICE: android, physical\n")
            self.assertNotIn("error", core.parse_test_file(str(test))[0])
            (case / "INSTRUCTION.txt").write_text("MODE: once\nDEVICE: android, physical\n"
                                                  "DEVICE: ios, physical\n")
            self.assertIn("Android only", core.parse_test_file(str(test))[0]["error"])

    def test_if_prefix_and_block(self):
        steps = core.parse_steps(["IF IOS: SYSTEM: HOME", "if android: system: back",
                                  "IF ANDROID:", "  SYSTEM: RECENTS", "END IF"])
        self.assertEqual([(s["system"], s["platform"]) for s in steps],
                         [("HOME", "ios"), ("BACK", "android"), ("RECENTS", "android")])
        self.assertFalse(any("error" in s for s in steps))

    def test_system_and_wait_are_reserved(self):
        self.assertLessEqual({"SYSTEM", "WAIT"}, core.plugin_client.RESERVED_STEP_NAMES)
        self.assertNotIn("plugin", self.one("SYSTEM: HOME"))


class SystemExecuteTests(unittest.TestCase):
    def run_step(self, line, platform, key_reply=(True, None)):
        step = core.parse_steps([line])[0]
        with patch.dict(os.environ, {"DEVICE_PLATFORM": platform}), \
             patch.object(core.controller, "_action_result",
                          return_value=(key_reply[0], {"ok": True, "value": key_reply[1]})) as action, \
             patch.object(core.time, "sleep") as sleep, \
             patch("builtins.print") as out:
            ok = core.execute_step(step)
        log = "\n".join(" ".join(str(a) for a in c.args) for c in out.call_args_list)
        return ok, action, sleep, log

    def test_swipe_back_is_an_edge_swipe_on_both_platforms(self):
        step = core.parse_steps(["system: swipe_back"])[0]
        self.assertEqual((step["system"], step["args"]), ("SWIPE_BACK", "SWIPE_BACK"))
        self.assertNotIn("error", step)  # both platforms: no IF needed
        for platform in ("android", "ios"):
            with patch.dict(os.environ, {"DEVICE_PLATFORM": platform}), \
                 patch.object(core.controller, "get_screen_size", return_value=(1080, 2388)), \
                 patch.object(core.controller, "_action", return_value=True) as action, \
                 patch.object(core.time, "sleep"), patch("builtins.print") as out:
                self.assertTrue(core.execute_step(step))
            action.assert_called_once_with("swipe", x1=2, y1=1194, x2=756, y2=1194,
                                           duration_ms=300, timeout=90)
            log = "\n".join(" ".join(str(a) for a in c.args) for c in out.call_args_list)
            self.assertIn("-> SYSTEM SWIPE_BACK complete", log)
        with patch.object(core.controller, "get_screen_size", return_value=(1080, 2388)), \
             patch.object(core.controller, "_action", return_value=False), \
             patch.object(core.time, "sleep"), patch("builtins.print"):
            self.assertFalse(core.execute_step(step))

    def test_android_keys(self):
        for action, code in (("HOME", 3), ("BACK", 4), ("RECENTS", 187)):
            line = f"SYSTEM: {action}" if action == "HOME" else f"IF ANDROID: SYSTEM: {action}"
            ok, key, _, log = self.run_step(line, "android")
            self.assertTrue(ok, log)
            key.assert_called_once_with("keyevent", code=str(code))
            self.assertIn(f"-> SYSTEM {action}", log)

    def test_ios_home_presses_key_3(self):
        ok, key, _, log = self.run_step("SYSTEM: HOME", "ios")
        self.assertTrue(ok, log)
        key.assert_called_once_with("keyevent", code="3")

    def test_unguarded_back_and_recents_fail_without_a_press(self):
        for action in ("BACK", "RECENTS"):
            for platform in ("android", "ios"):
                ok, key, _, log = self.run_step(f"SYSTEM: {action}", platform)
                self.assertFalse(ok)
                key.assert_not_called()
                self.assertIn("is Android only", log)

    def test_a_skipped_key_press_fails(self):
        ok, _, _, log = self.run_step("SYSTEM: HOME", "android",
                                      key_reply=(True, {"skipped": "keyevent 3 not mapped"}))
        self.assertFalse(ok)
        self.assertIn("controller skipped it", log)

    def test_a_failed_key_press_fails(self):
        ok, _, _, _ = self.run_step("SYSTEM: HOME", "android", key_reply=(False, None))
        self.assertFalse(ok)

    def test_if_android_back_is_skipped_on_ios_and_never_pressed(self):
        step = core.parse_steps(["IF ANDROID: SYSTEM: BACK"])[0]
        with patch.dict(os.environ, {"DEVICE_PLATFORM": "ios"}):
            self.assertEqual(core.step_skipped_on_platform(step), "Only runs on Android")
        home = core.parse_steps(["SYSTEM: HOME"])[0]
        with patch.dict(os.environ, {"DEVICE_PLATFORM": "ios"}):
            self.assertIsNone(core.step_skipped_on_platform(home))

    def test_wait_sleeps(self):
        for platform in ("android", "ios"):
            ok, key, sleep, log = self.run_step("SYSTEM: WAIT 2.5", platform)
            self.assertTrue(ok)
            sleep.assert_called_once_with(2.5)
            key.assert_not_called()
            self.assertIn("-> SYSTEM WAIT complete (2.5s)", log)

    def test_parse_error_fails(self):
        ok, key, sleep, _ = self.run_step("WAIT: 1", "android")
        self.assertFalse(ok)
        key.assert_not_called()
        sleep.assert_not_called()


class RunSingleTestTests(unittest.TestCase):
    def setUp(self):
        core._cleared_test_dirs.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        old_root = core.PROJECT_ROOT
        core._set_project_root(Path(self.tmp.name) / "out")
        self.addCleanup(core._set_project_root, old_root)
        for target, value in ((core, "_app_under_test"),):
            p = patch.object(target, value, "com.example")
            p.start()
            self.addCleanup(p.stop)
        case = Path(self.tmp.name) / "case"
        case.mkdir()
        (case / "INSTRUCTION.txt").write_text("MODE: once\n")
        self.test = case / "01_a.txt"
        self.test.write_text("SYSTEM: WAIT 0\nIF IOS: AI: CLICK Allow button\nIF ANDROID: SYSTEM: WAIT 0\nSYSTEM: WAIT 0\n")

    def run_on(self, platform, step_ok=True):
        executed = []
        with patch.dict(os.environ, {"DEVICE_PLATFORM": platform}), \
             patch.object(core.controller, "restart_app", return_value=True), \
             patch.object(core, "execute_step",
                          side_effect=lambda s: executed.append(s["raw"]) or step_ok):
            result = core.run_single_test(str(self.test), verbose=False, record_video=False)
        return result, executed

    def test_android_skips_ios_steps_and_passes(self):
        (success, results, *_), executed = self.run_on("android")
        self.assertTrue(success)
        self.assertEqual(executed, ["SYSTEM: WAIT 0", "IF ANDROID: SYSTEM: WAIT 0", "SYSTEM: WAIT 0"])
        statuses = [r["status"] for r in results]
        self.assertEqual(statuses, ["PASS", "SKIPPED", "PASS", "PASS"])
        self.assertEqual(results[1]["reason"], "Only runs on iOS")

    def test_ios_runs_ios_steps_and_skips_android_ones(self):
        (success, results, *_), executed = self.run_on("ios")
        self.assertTrue(success)
        self.assertEqual(executed, ["SYSTEM: WAIT 0", "IF IOS: AI: CLICK Allow button", "SYSTEM: WAIT 0"])
        self.assertEqual([r["status"] for r in results], ["PASS", "PASS", "SKIPPED", "PASS"])

    def test_block_form_runs_only_on_its_platform(self):
        self.test.write_text("SYSTEM: WAIT 0\nIF IOS:\n AI: CLICK Allow button\n SYSTEM: WAIT 2\nEND IF IOS\n"
                             "IF ANDROID:\n SYSTEM: WAIT 1\nEND IF\nSYSTEM: WAIT 0\n")
        (success, results, *_), executed = self.run_on("android")
        self.assertTrue(success)
        self.assertEqual(executed, ["SYSTEM: WAIT 0", "SYSTEM: WAIT 1", "SYSTEM: WAIT 0"])
        self.assertEqual([r["status"] for r in results], ["PASS", "SKIPPED", "SKIPPED", "PASS", "PASS"])
        (success, results, *_), executed = self.run_on("ios")
        self.assertTrue(success)
        self.assertEqual(executed, ["SYSTEM: WAIT 0", "AI: CLICK Allow button", "SYSTEM: WAIT 2", "SYSTEM: WAIT 0"])

    def test_unclosed_block_fails_the_test(self):
        self.test.write_text("SYSTEM: WAIT 0\nIF IOS:\n AI: CLICK Allow button\n")
        # The real execute_step fails a step that carries a parse error.
        with patch.dict(os.environ, {"DEVICE_PLATFORM": "android"}), \
             patch.object(core.controller, "restart_app", return_value=True), \
             patch.object(core, "execute_step",
                          side_effect=lambda s: "error" not in s):
            success, results, *_ = core.run_single_test(str(self.test), verbose=False,
                                                        record_video=False)
        self.assertFalse(success)
        self.assertIn("has no END IF", results[-1]["step"]["error"])

    def test_if_android_system_back_is_skipped_on_ios(self):
        self.test.write_text("SYSTEM: HOME\nIF ANDROID: SYSTEM: BACK\nSYSTEM: WAIT 0\n")
        (success, results, *_), executed = self.run_on("ios")
        self.assertTrue(success)
        self.assertEqual(executed, ["SYSTEM: HOME", "SYSTEM: WAIT 0"])
        self.assertEqual([r["status"] for r in results], ["PASS", "SKIPPED", "PASS"])
        self.assertEqual(results[1]["reason"], "Only runs on Android")
        (success, results, *_), executed = self.run_on("android")
        self.assertEqual(executed, ["SYSTEM: HOME", "IF ANDROID: SYSTEM: BACK", "SYSTEM: WAIT 0"])

    def test_unguarded_system_back_fails_the_test_on_both_platforms(self):
        self.test.write_text("SYSTEM: HOME\nSYSTEM: BACK\n")
        for platform in ("android", "ios"):
            with patch.dict(os.environ, {"DEVICE_PLATFORM": platform}), \
                 patch.object(core.controller, "restart_app", return_value=True), \
                 patch.object(core, "execute_step", side_effect=lambda s: "error" not in s):
                success, results, *_ = core.run_single_test(str(self.test), verbose=False,
                                                            record_video=False)
            self.assertFalse(success)
            self.assertIn("is Android only", results[-1]["step"]["error"])

    def test_a_failing_platform_step_still_fails_the_test(self):
        (success, results, *_), _ = self.run_on("ios", step_ok=False)
        self.assertFalse(success)
        self.assertEqual(results[0]["status"], "FAIL")


if __name__ == "__main__":
    unittest.main()
