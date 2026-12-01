"""test.html's Download menu: a run keeps the apps it ran (Run/run_N/apps/),
GET /api/runs/<run>/downloads lists what can be downloaded, GET
/api/runs/<run>/apps/<platform> serves an app and POST
/api/runs/<run>/apps/<platform>/library puts it in the Devices page app
library."""
import json
import time
import unittest
import urllib.request

import app
from tests import test_app_api as api
from tests.test_app_api import ServerCase, request
from tests.test_app_library import entry_id_of, zip_bytes


class RunAppsKeptTests(api.CombinedRunTests):
    """An upload's apps outlive the staged upload: they stay in the run.
    Reuses CombinedRunTests' fake runner and upload helper, not its tests."""

    def test_both_apps_are_kept_in_the_run(self):
        apk, ipa = zip_bytes("apk"), zip_bytes("ipa")
        status, body = self.post(
            [("apk", "My App.apk", apk), ("ios_app", "MyApp.ipa", ipa)],
            {"android": ["ZA2235GDS8"], "ios": ["00008030-000C50D42EE3802E"], "ios_placeholder": False})
        self.assertEqual(status, 200, body)
        run = body["run_id"]
        self.argv_of(run)  # the fake runner has finished its work
        # The staged upload is removed once the runner exits 0.
        deadline = time.time() + 10
        while time.time() < deadline and any((self.runs / ".uploads").iterdir()):
            time.sleep(0.1)
        self.assertEqual(list((self.runs / ".uploads").iterdir()), [])
        apps_dir = self.runs / run / "apps"
        self.assertEqual((apps_dir / "android.apk").read_bytes(), apk)
        self.assertEqual((apps_dir / "ios.ipa").read_bytes(), ipa)
        dl = app.get_run_downloads(run)
        self.assertEqual(dl["apps"]["android"]["filename"], "My App.apk")
        self.assertEqual(dl["apps"]["ios"]["filename"], "MyApp.ipa")
        self.assertTrue(dl["apps"]["ios"]["installable"])


for _name in dir(api.CombinedRunTests):
    if _name.startswith("test_"):
        setattr(RunAppsKeptTests, _name, None)  # run once, in test_app_api


class RunDownloadsTests(ServerCase):
    def make_run(self, name="run_7", apps=None, repo="yurivibes/TimeAppDemo"):
        run_dir = self.runs / name
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "run_metadata.json").write_text(json.dumps({"status": "completed", "repo": repo}))
        if apps:
            (run_dir / "apps").mkdir()
            for fname, data in apps.items():
                (run_dir / "apps" / fname).write_bytes(data)
        return name

    def test_old_run_lists_nothing(self):
        run = self.make_run()
        status, _, body = request(self.port, "GET", f"/api/runs/{run}/downloads")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"snapshots": 0, "apps": {"android": None, "ios": None}})

    def test_unknown_run_is_404(self):
        self.assertEqual(request(self.port, "GET", "/api/runs/run_99/downloads")[0], 404)
        self.assertEqual(request(self.port, "GET", "/api/runs/run_99/apps/android")[0], 404)

    def test_app_download_streams_the_file_with_a_named_attachment(self):
        apk = zip_bytes("dl")
        run = self.make_run(apps={"android.apk": apk})
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/runs/{run}/apps/android",
                                    timeout=10) as resp:
            self.assertEqual(resp.read(), apk)
            self.assertEqual(resp.headers["Content-Disposition"],
                             'attachment; filename="TimeAppDemo-run_7-android.apk"')
            self.assertEqual(resp.headers["Content-Length"], str(len(apk)))
        self.assertEqual(request(self.port, "GET", f"/api/runs/{run}/apps/ios")[0], 404)
        self.assertEqual(request(self.port, "GET", f"/api/runs/{run}/apps/windows")[0], 404)

    def test_ios_zip_is_downloadable_but_not_installable(self):
        run = self.make_run(apps={"ios.zip": zip_bytes("zip")}, repo="")
        ios = app.get_run_downloads(run)["apps"]["ios"]
        self.assertEqual((ios["ext"], ios["installable"], ios["download_name"]),
                         (".zip", False, "run_7-ios.zip"))
        status, _, body = request(self.port, "POST", f"/api/runs/{run}/apps/ios/library")
        self.assertEqual(status, 400)
        self.assertIn(".ipa", body["error"])

    def test_install_on_a_device_adds_the_app_to_the_library(self):
        ipa = zip_bytes("lib")
        run = self.make_run(apps={"ios.ipa": ipa})
        status, _, body = request(self.port, "POST", f"/api/runs/{run}/apps/ios/library")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["app"]["id"], entry_id_of(ipa))
        self.assertEqual(body["app"]["platform"], "ios")
        self.assertEqual(body["app"]["filename"], "TimeAppDemo-run_7-ios.ipa")
        listed = request(self.port, "GET", "/api/apps")[2]["apps"]
        self.assertEqual([a["id"] for a in listed], [entry_id_of(ipa)])
        # Again: the same bytes refresh the entry instead of adding one.
        request(self.port, "POST", f"/api/runs/{run}/apps/ios/library")
        self.assertEqual(len(request(self.port, "GET", "/api/apps")[2]["apps"]), 1)
        self.assertEqual(request(self.port, "POST", f"/api/runs/{run}/apps/android/library")[0], 404)

    def test_apps_go_with_the_run_when_it_is_deleted(self):
        run = self.make_run(apps={"android.apk": zip_bytes("del")})
        self.assertEqual(app.delete_runs([run])["deleted"], [run])
        self.assertFalse((self.runs / run).exists())

    def test_save_run_apps_ignores_wrong_extensions_and_bad_runs(self):
        src = self.root / "x.exe"
        src.write_bytes(b"MZ")
        run = self.make_run()
        app.save_run_apps(run, {"android": src})
        self.assertIsNone(app.run_app_file(run, "android"))
        app.save_run_apps("../etc", {"android": src})  # never raises
        app.save_run_apps(None, {"android": src})


if __name__ == "__main__":
    unittest.main()
