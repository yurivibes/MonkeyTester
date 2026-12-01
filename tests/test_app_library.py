"""The Devices page's Upload app: POST /api/apps stages the file, POST
/api/apps/<id>/install installs then launches it through the Mobile
Controller (tests/fake_mobile_controller.py here) and deletes the staged
upload. There is no list of recent uploads."""
import hashlib
import http.client
import io
import json
import os
import time
import unittest
import zipfile
from unittest.mock import patch

import app
import viewer_auth as auth
from tests import fake_mobile_controller
from tests.test_app_api import TEST_COOKIE, ServerCase, request

PHONE = "ZA2235GDS8"
IPHONE = "00008030-000C50D42EE3802E"


def zip_bytes(tag="a"):
    """A tiny zip archive (the magic an .apk/.ipa starts with); `tag` varies it."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("AndroidManifest.xml", f"fake-{tag}")
    return buf.getvalue()


def entry_id_of(data):
    return hashlib.sha256(data).hexdigest()[:16]


class FilenameTests(unittest.TestCase):
    def test_sanitize_keeps_only_a_safe_basename(self):
        self.assertEqual(app.sanitize_app_filename("../../etc/My App (1).apk"), "My App (1).apk")
        self.assertEqual(app.sanitize_app_filename("C:\\Users\\x\\a.ipa"), "a.ipa")
        self.assertEqual(app.sanitize_app_filename("<script>.apk"), "_script_.apk")
        long_name = app.sanitize_app_filename("x" * 500 + ".apk")
        self.assertEqual(len(long_name), app.APP_FILENAME_MAX)
        self.assertTrue(long_name.endswith(".apk"))

    def test_platform_from_extension(self):
        self.assertEqual(app.app_platform_for_filename("a.APK"), "android")
        self.assertEqual(app.app_platform_for_filename("a.ipa"), "ios")
        for name in ("a.zip", "a.apk.txt", "apk", ""):
            self.assertIsNone(app.app_platform_for_filename(name), name)


class AppLibraryCase(ServerCase):
    def setUp(self):
        super().setUp()
        self.controller, url = fake_mobile_controller.start()
        self.addCleanup(self.controller.server_close)
        self.addCleanup(self.controller.shutdown)
        self.fake = self.controller.RequestHandlerClass
        patcher = patch.dict(os.environ, {"CONTROLLER_URL": url, "MT_MAX_UPLOAD_MB": ""})
        patcher.start()
        self.addCleanup(patcher.stop)

    def upload(self, data, filename="app.apk", headers=None, auth=True):
        """POST /api/apps?filename=... with a raw body. Returns (status, json)."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Content-Type": "application/octet-stream", **(headers or {})}
        if auth:
            h.setdefault("Cookie", TEST_COOKIE)
            h.setdefault("Origin", f"http://127.0.0.1:{self.port}")
        path = "/api/apps" + ("?filename=" + filename if filename is not None else "")
        conn.request("POST", path, body=data, headers=h)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, (json.loads(raw) if raw else None)

    def stored(self, data, filename="app.apk"):
        status, body = self.upload(data, filename)
        self.assertEqual(status, 200, body)
        return body["app"]

    def apps(self):
        """Ids of the staged uploads on disk."""
        root = self.runs / "apps"
        return sorted(p.name for p in root.iterdir()) if root.is_dir() else []


class UploadTests(AppLibraryCase):
    def test_upload_stores_file_and_meta(self):
        data = zip_bytes()
        meta = self.stored(data, "../My%20App.apk")
        entry = self.runs / "apps" / meta["id"]
        self.assertRegex(meta["id"], r"^[0-9a-f]{16}$")
        self.assertEqual(meta["filename"], "My App.apk")
        self.assertEqual(meta["platform"], "android")
        self.assertEqual(meta["size"], len(data))
        self.assertEqual(meta["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(meta["uploaded_by"], "tester")
        self.assertTrue(meta["uploaded_at"].endswith("Z"))
        self.assertEqual((entry / "app.apk").read_bytes(), data)
        self.assertEqual(json.loads((entry / "meta.json").read_text()), meta)
        self.assertEqual(sorted(p.name for p in entry.iterdir()), ["app.apk", "meta.json"])
        # No staging leftovers.
        self.assertEqual([p.name for p in (self.runs / "apps").iterdir()], [meta["id"]])

    def test_ipa_is_ios(self):
        meta = self.stored(zip_bytes("i"), "Thing.ipa")
        self.assertEqual(meta["platform"], "ios")
        self.assertTrue((self.runs / "apps" / meta["id"] / "app.ipa").is_file())

    def test_each_upload_is_its_own_entry(self):
        data = zip_bytes()
        first, second = self.stored(data, "a.apk"), self.stored(data, "b.apk")
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.apps(), sorted([first["id"], second["id"]]))

    def test_bad_extension_is_400(self):
        for name in ("app.zip", "app", "app.apk.exe", None):
            status, body = self.upload(zip_bytes(), name)
            self.assertEqual(status, 400, name)
            self.assertIn(".apk", body["error"])
        self.assertEqual(self.apps(), [])

    def test_not_a_zip_is_400_and_leaves_nothing(self):
        status, body = self.upload(b"MZ not a zip at all", "app.apk")
        self.assertEqual(status, 400)
        self.assertIn("zip", body["error"])
        status, _ = self.upload(b"PK", "app.apk")  # too short for the magic
        self.assertEqual(status, 400)
        self.assertEqual(list((self.runs / "apps").iterdir()), [])

    def test_over_the_cap_is_413_before_reading(self):
        os.environ["MT_MAX_UPLOAD_MB"] = "1"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.putrequest("POST", "/api/apps?filename=big.apk")
        for name, value in (("Cookie", TEST_COOKIE), ("Origin", f"http://127.0.0.1:{self.port}"),
                            ("Content-Type", "application/octet-stream"),
                            ("Content-Length", str(1024 * 1024 + 1))):
            conn.putheader(name, value)
        conn.endheaders()  # the body is never sent
        resp = conn.getresponse()
        self.assertEqual(resp.status, 413)
        conn.close()
        self.assertEqual(self.apps(), [])

    def test_upload_is_not_capped_at_the_json_body_limit(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("blob", os.urandom(sec_json_limit() + 1024))
        data = buf.getvalue()
        self.assertGreater(len(data), sec_json_limit())
        meta = self.stored(data)
        self.assertEqual(meta["size"], len(data))

    def test_empty_body_is_400(self):
        status, _ = self.upload(b"", "app.apk")
        self.assertEqual(status, 400)

    def test_uploads_never_installed_are_pruned_after_an_hour(self):
        old = self.stored(zip_bytes("old"))
        (self.runs / "apps" / ".staging-leftover").mkdir()
        past = time.time() - app.APP_STAGE_MAX_SECS - 60
        for name in (old["id"], ".staging-leftover"):
            os.utime(self.runs / "apps" / name, (past, past))
        fresh = self.stored(zip_bytes("fresh"))
        self.assertEqual(self.apps(), [fresh["id"]])
        past = time.time() - app.APP_STAGE_MAX_SECS - 60
        os.utime(self.runs / "apps" / fresh["id"], (past, past))
        app.prune_stale_app_uploads()  # what startup runs
        self.assertEqual(self.apps(), [])

    def test_login_and_same_origin_are_required(self):
        status, _ = self.upload(zip_bytes(), auth=False)
        self.assertEqual(status, 401)
        status, _ = self.upload(zip_bytes(), headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.apps(), [])


def sec_json_limit():
    import security_utils as sec
    return sec.MAX_JSON_BODY_BYTES


class NoListTests(AppLibraryCase):
    def test_there_is_no_list_and_no_delete_route(self):
        meta = self.stored(zip_bytes())
        self.assertEqual(request(self.port, "GET", "/api/apps")[0], 404)
        self.assertEqual(request(self.port, "DELETE", f"/api/apps/{meta['id']}")[0], 404)
        self.assertEqual(self.apps(), [meta["id"]])

    def test_the_staging_dir_is_not_a_run(self):
        self.stored(zip_bytes())
        names = [r["name"] for r in self.get_json("/api/runs")]
        self.assertIn("run_1", names)
        self.assertNotIn("apps", names)
        result = app.delete_runs(["apps"])
        self.assertEqual(result["deleted"], [])
        self.assertTrue((self.runs / "apps").is_dir())


class InstallTests(AppLibraryCase):
    def install(self, entry_id, body):
        return request(self.port, "POST", f"/api/apps/{entry_id}/install", body)

    def test_install_then_launch(self):
        auth.set_service_token("controller", "ctl-token")
        data = zip_bytes()
        meta = self.stored(data)
        status, _, body = self.install(meta["id"], {"device": PHONE})
        self.assertEqual(status, 200, body)
        self.assertEqual(body, {"ok": True, "installed": True, "app_id": "com.example.app",
                                "app_name": "Example", "launched": True, "launch_error": None})
        self.assertEqual(len(self.fake.installs), 1)
        device, sent, ctype, token = self.fake.installs[0]
        self.assertEqual((device, sent, ctype, token),
                         (PHONE, data, "application/octet-stream", "ctl-token"))
        self.assertEqual(self.fake.actions,
                         [(PHONE, {"action": "launch", "bundle_id": "com.example.app"}, "ctl-token")])
        # Installed: the staged upload is gone and can't be installed again.
        self.assertEqual(self.apps(), [])
        status, _, body = self.install(meta["id"], {"device": PHONE})
        self.assertEqual(status, 404)
        self.assertIn("upload it again", body["error"])

    def test_launch_false_installs_only(self):
        meta = self.stored(zip_bytes())
        status, _, body = self.install(meta["id"], {"device": PHONE, "launch": False})
        self.assertEqual(status, 200)
        self.assertEqual((body["launched"], body["launch_error"]), (False, None))
        self.assertEqual(self.fake.actions, [])
        self.assertEqual(len(self.fake.installs), 1)

    def test_no_app_id_skips_the_launch(self):
        self.fake.app_reply = (200, {"ok": True, "platform": "android"})  # an older controller
        meta = self.stored(zip_bytes())
        status, _, body = self.install(meta["id"], {"device": PHONE})
        self.assertEqual(status, 200)
        self.assertEqual(body["installed"], True)
        self.assertIsNone(body["app_id"])
        self.assertFalse(body["launched"])
        self.assertEqual(body["launch_error"], app.APP_NO_ID_LAUNCH_ERROR)
        self.assertEqual(self.fake.actions, [])

    def test_invalid_app_id_from_the_controller_is_ignored(self):
        self.fake.app_reply = (200, {"ok": True, "app_id": "bad id; rm -rf", "app_name": 5})
        meta = self.stored(zip_bytes())
        _, _, body = self.install(meta["id"], {"device": PHONE})
        self.assertEqual((body["app_id"], body["app_name"], body["launched"]), (None, None, False))
        self.assertEqual(self.fake.actions, [])

    def test_launch_failure_keeps_the_install_ok(self):
        self.fake.action_reply = (409, {"error": {"code": "locked", "message": "device is locked"}})
        meta = self.stored(zip_bytes())
        status, _, body = self.install(meta["id"], {"device": PHONE})
        self.assertEqual(status, 200)
        self.assertEqual((body["installed"], body["launched"], body["launch_error"]),
                         (True, False, "device is locked"))

    def test_platform_mismatch_is_400(self):
        apk = self.stored(zip_bytes("a"), "a.apk")
        ipa = self.stored(zip_bytes("i"), "i.ipa")
        status, _, body = self.install(apk["id"], {"device": IPHONE})
        self.assertEqual(self.apps(), [ipa["id"]])  # any answer ends the upload
        self.assertEqual((status, body), (400, {"error": "an .apk installs on Android devices only"}))
        status, _, body = self.install(ipa["id"], {"device": PHONE})
        self.assertEqual((status, body), (400, {"error": "an .ipa installs on iOS devices only"}))
        self.assertEqual(self.fake.installs, [])

    def test_unknown_device_is_404(self):
        meta = self.stored(zip_bytes())
        status, _, body = self.install(meta["id"], {"device": "emulator-5554"})
        self.assertEqual((status, body), (404, {"error": "device not connected"}))
        self.assertEqual(self.fake.installs, [])

    def test_bad_device_id_is_400_and_unknown_entry_404(self):
        for bad in ("", "../x", "a b", None, 5):
            meta = self.stored(zip_bytes())
            status, _, _ = self.install(meta["id"], {"device": bad})
            self.assertEqual(status, 400, bad)
        status, _, _ = self.install("0123456789abcdef", {"device": PHONE})
        self.assertEqual(status, 404)
        status, _, _ = self.install("nothex", {"device": PHONE})
        self.assertEqual(status, 404)
        self.assertEqual(self.fake.installs, [])

    def test_controller_errors_map_like_device_actions(self):
        for upstream, expected in ((400, 400), (409, 409), (413, 413), (500, 502)):
            meta = self.stored(zip_bytes())
            self.fake.app_reply = (upstream, {"error": {"code": "x", "message": f"failed {upstream}"}})
            status, _, body = self.install(meta["id"], {"device": PHONE})
            self.assertEqual(status, expected, upstream)
            self.assertEqual(body["error"], f"failed {upstream}")
            self.assertEqual(body["code"], "x")
        self.assertEqual(self.fake.actions, [])
        self.assertEqual(self.apps(), [])  # a failed install deletes the upload too

    def test_controller_unset_is_502(self):
        os.environ["CONTROLLER_URL"] = ""
        meta = self.stored(zip_bytes())
        status, _, body = self.install(meta["id"], {"device": PHONE})
        self.assertEqual(status, 502)
        self.assertIn("CONTROLLER_URL", body["error"])

    def test_install_needs_login(self):
        meta = self.stored(zip_bytes())
        status, _, _ = request(self.port, "POST", f"/api/apps/{meta['id']}/install",
                               {"device": PHONE}, auth=False)
        self.assertEqual(status, 401)
        self.assertEqual(self.fake.installs, [])
        self.assertEqual(self.apps(), [meta["id"]])  # not signed in: nothing happened


if __name__ == "__main__":
    unittest.main()
