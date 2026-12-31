#!/usr/bin/env python3
"""Simple web viewer for MonkeyTester results."""
import json
import hashlib
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
import io
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse, quote, unquote

import builds
import recorder
import security_utils as sec
import viewer_auth as auth

# Build plugin pairing tokens come from Settings (service_tokens.json).
builds.TOKEN_LOOKUP = auth.plugin_token

sys.path.insert(0, str(Path(__file__).resolve().parent / "mt-tests" / "scripts"))
import device_requirements  # noqa: E402 (the runner's DEVICE line parser, shared)
import case_order  # noqa: E402 (the runner's case run order, shared)
import run_requests  # noqa: E402 (POST /api/v1/test-runs; needs device_requirements on the path)

TEST_DIR = Path(__file__).parent / "Run"
CONFIG_FILE = TEST_DIR / "config.json"
CONF_DIR = Path(__file__).parent / "Conf"
CONF_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_DEVICES_FILE = CONF_DIR / "device_names.json"
PAGE_DIR = Path(__file__).parent
FONT_DIR = PAGE_DIR / "fonts"
TEST_DIR.mkdir(parents=True, exist_ok=True)

# Secrets files written by older versions may be group/world-readable.
for _secrets_file in (builds.CONFIG_FILE, builds.LEGACY_GITEA_FILE, CONFIG_FILE):
    builds.tighten_mode(_secrets_file)

# Older viewers kept a GitHub Copilot sign-in here; the AI plugin owns it now.
_LEGACY_COPILOT_FILE = Path(__file__).parent / "copilot_config.json"
if _LEGACY_COPILOT_FILE.exists():
    print("DEPRECATED: copilot_config.json is no longer used — GitHub Copilot is signed in on "
          "the MonkeyTester-Plugin-AI plugin now. Delete the file (it holds a GitHub token).",
          file=sys.stderr, flush=True)


def _native_back():
    """True when MT_NATIVE_BACK is set — render a back button inside the HTML
    instead of relying on the browser's own navigation controls."""
    val = (os.environ.get("MT_NATIVE_BACK") or "").strip()
    return val.lower() not in ("", "0", "false", "off")


def _web_runs_disabled():
    """True when MT_DISABLE_WEB_RUNS is set: the nav hides "Build & Test". UI only: the pages and their APIs keep working."""
    val = (os.environ.get("MT_DISABLE_WEB_RUNS") or "").strip()
    return val.lower() not in ("", "0", "false", "off")


def _builds():
    """builds (Build & Test), with build records kept under the current runs
    folder; its plugin registry is the viewer's config.json."""
    builds.BUILDS_DIR = TEST_DIR / ".builds"
    builds.VIEWER_CONFIG_FILE = CONFIG_FILE
    return builds


def load_device_names():
    """Friendly device names: {device id: name}.

    An older file is a list of {path, name, adb_host} or a dict keyed by capture
    path. Only entries that name a device id still mean anything, and only
    string names count (a hand-edited or older file may hold anything).
    """
    if not CONFIG_DEVICES_FILE.exists():
        return {}
    try:
        with open(CONFIG_DEVICES_FILE) as f:
            data = json.load(f)
    except Exception:
        return {}
    if isinstance(data, list):
        return {e["adb_host"]: e.get("name", "") for e in data
                if isinstance(e, dict) and isinstance(e.get("adb_host"), str) and e["adb_host"]
                and isinstance(e.get("name", ""), str)}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if not k.startswith("/dev/") and isinstance(v, str)}


DEVICE_NAME_MAX = 200  # POST /api/config/devices: longest friendly name


def save_device_names(data):
    """Save device config list (atomically: run pages read it constantly)."""
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_DEVICES_FILE.with_name(f".{CONFIG_DEVICES_FILE.name}.{uuid.uuid4().hex[:8]}.tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, CONFIG_DEVICES_FILE)


def _controller_url():
    """Base URL of MonkeyTester-Plugin-Mobile-Controller, which owns every device.
    Returns '' when unconfigured. Settings → Plugins → Controller Plugin
    owns the address once Run/config.json has the controller_url key (the
    key's presence is the ownership marker, like the plugins map's): a
    saved "" means removed and the CONTROLLER_URL environment does NOT
    come back; the environment applies only while the key is absent (it is
    imported into the key once at viewer start, import_controller_url)."""
    cfg = load_config()
    if "controller_url" in cfg:
        return (cfg.get("controller_url") or "").strip().rstrip("/")
    return (os.environ.get("CONTROLLER_URL") or "").strip().rstrip("/")


def controller_plugin_state():
    """Settings → Plugins → Controller Plugin view:
    {configured, source ("settings" once config.json owns the slot, "env"
    before that, "" when unset), url, live: controller_status()}."""
    cfg = load_config()
    url = _controller_url()
    return {"configured": bool(url),
            "source": "settings" if "controller_url" in cfg else ("env" if url else ""),
            "url": url,
            "live": controller_status()}


def _controller_headers():
    headers = {}
    # Settings → Configuration → Service tokens (service_tokens.json).
    token = auth.controller_token()
    if token:
        headers["X-Controller-Token"] = token
    return headers


_CONTROLLER_UNSET = ("CONTROLLER_URL is not set — register the Mobile Controller "
                     "in Settings → Plugins → Controller Plugin")


def _joined_errors(payload):
    """One line from a controller device list's per-platform `errors`, or None."""
    errors = payload.get("errors") or {}
    return "; ".join(f"{name}: {text}" for name, text in sorted(errors.items())) or None


def get_controller_devices():
    """Devices the controller serves now. Returns (devices, error), where each
    device is {"id", "platform", "kind", "model", "name", "state"}."""
    base = _controller_url()
    if not base:
        return [], _CONTROLLER_UNSET
    import urllib.request
    try:
        req = urllib.request.Request(sec.check_http_url(base + "/devices"),
                                     headers=_controller_headers())
        with urllib.request.urlopen(req, timeout=25) as resp:  # nosec B310
            payload = json.loads(resp.read().decode() or "{}")
    except Exception as e:
        return [], f"Mobile Controller unreachable at {base}: {e}"
    devices = payload.get("devices") or []
    error = _joined_errors(payload)
    if error and not devices:
        return [], error
    return devices, None


def get_active_android_devices():
    """Return (Android device ids, error)."""
    devices, error = get_controller_devices()
    return [d["id"] for d in devices if d.get("platform") == "android"], error


def get_connected_ios_devices():
    """Return (iPhone UDIDs, error)."""
    devices, error = get_controller_devices()
    return [d["id"] for d in devices if d.get("platform") == "ios"], error


_controller_devices_cache = {"devices": None, "at": 0.0}

DEVICE_EVENTS_TIMEOUT_SECS = 45  # the controller writes at least every 15s
DEVICE_EVENTS_RETRY_SECS = 3


def cached_controller_devices():
    """Device list cached ~5s so run-page polling doesn't hammer the controller.
    Empty when the controller is unset or unreachable."""
    import time as _t
    now = _t.time()
    cache = _controller_devices_cache
    if cache["devices"] is None or now - cache["at"] >= 5:
        cache["devices"], _ = get_controller_devices()
        cache["at"] = now
    return cache["devices"]


def device_display_name(device):
    """Settings name, else the controller's name (a simulator's or AVD's;
    phones have none), else the model, else the id."""
    return (load_device_names().get(device["id"]) or device.get("name")
            or device.get("model") or device["id"])


def device_for_ui(device, names=None):
    """A controller device for the viewer's pages: plus friendly_name, and
    match_names (lowercased names a DEVICE line can use for it: id, the
    controller's name, the friendly name set in Settings)."""
    names = load_device_names() if names is None else names
    return {**device, "friendly_name": device_display_name(device),
            "match_names": device_requirements.match_names(device, names)}


def list_devices_for_ui():
    """Controller devices with their friendly names, for the viewer's pages."""
    devices, error = get_controller_devices()
    if error:
        print(f"Error fetching devices: {error}", file=sys.stderr, flush=True)
    names = load_device_names()
    return [device_for_ui(d, names) for d in devices]


def controller_device_events():
    """Follow the controller's GET /devices/events forever. Yields each event's
    payload, or None when there is nothing new but the subscriber should still
    be written to. Failures are yielded as payloads, and it reconnects."""
    import urllib.request
    while True:
        base = _controller_url()
        if not base:
            yield {"devices": [], "error": _CONTROLLER_UNSET}
        else:
            try:
                req = urllib.request.Request(sec.check_http_url(base + "/devices/events"),
                                             headers=_controller_headers())
                with urllib.request.urlopen(  # nosec B310
                        req, timeout=DEVICE_EVENTS_TIMEOUT_SECS) as upstream:
                    for line in upstream:
                        if line.startswith(b"data:"):
                            yield json.loads(line[len(b"data:"):])
                        elif line.startswith(b":"):
                            yield None
            except Exception as e:
                yield {"devices": [], "error": f"Mobile Controller unreachable at {base}: {e}"}
        time.sleep(DEVICE_EVENTS_RETRY_SECS)
        yield None


def device_event_for_ui(payload):
    """A controller device event with friendly names, for the viewer's pages."""
    names = load_device_names()
    return {"devices": [device_for_ui(d, names) for d in payload.get("devices") or []],
            "error": payload.get("error") or _joined_errors(payload)}


def fetch_device_frame(device_id):
    """Fetch one PNG screenshot from the controller. Returns (bytes, error)."""
    base = _controller_url()
    if not base:
        return None, _CONTROLLER_UNSET
    import urllib.request
    try:
        req = urllib.request.Request(
            sec.check_http_url(f"{base}/devices/{quote(device_id, safe=':')}/frame"),
            headers=_controller_headers())
        with urllib.request.urlopen(req, timeout=30) as resp:  # nosec B310
            return resp.read(), None
    except Exception as e:
        return None, f"controller frame fetch failed: {e}"


DEVICE_ID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z:._-]{3,}")

# POST /api/device-action/<id> (stream.html remote control): the only
# actions, keys and values the viewer forwards to the controller's
# POST /devices/<id>/actions. Coordinates are device pixels.
DEVICE_ACTION_MAX_COORD = 20000
DEVICE_ACTION_MAX_DURATION_MS = 10000
DEVICE_ACTION_MAX_TEXT = 500
_COORD = (0, DEVICE_ACTION_MAX_COORD)
_DURATION = (1, DEVICE_ACTION_MAX_DURATION_MS)
# action -> ({required int key: (min, max)}, {optional int key: (min, max)})
DEVICE_ACTION_INT_KEYS = {
    "tap": ({"x": _COORD, "y": _COORD}, {}),
    "swipe": ({"x1": _COORD, "y1": _COORD, "x2": _COORD, "y2": _COORD},
              {"duration_ms": _DURATION}),
    "long-press": ({"x": _COORD, "y": _COORD}, {"duration_ms": _DURATION}),
    "text": ({}, {}),
    # The Mobile Controller's system actions (the runner's MOBILE: steps); the
    # controller does them per platform and refuses back/recents on iOS.
    "home": ({}, {}),
    "back": ({}, {}),
    "recents": ({}, {}),
    "swipe-back": ({}, {}),
}


def validate_device_action(data):
    """The controller payload for a remote-control request, or raise
    ValueError with a message for the page. Only allowlisted actions and
    their known keys pass; ints are bounded, text is capped; every other
    key in `data` is dropped."""
    if not isinstance(data, dict):
        raise ValueError("send a JSON object")
    action = data.get("action")
    if not isinstance(action, str) or action not in DEVICE_ACTION_INT_KEYS:
        raise ValueError("action must be one of " + ", ".join(DEVICE_ACTION_INT_KEYS))
    required, optional = DEVICE_ACTION_INT_KEYS[action]
    payload: dict = {"action": action}
    for key, (low, high) in [*((k, r) for k, r in required.items()),
                             *((k, r) for k, r in optional.items() if data.get(k) is not None)]:
        value = data.get(key)
        # bool is an int subclass; a float like 10.0 is not an int either.
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ValueError(f"{key} must be an integer from {low} to {high}")
        payload[key] = value
    if action == "text":
        text = data.get("text")
        if not isinstance(text, str) or not text:
            raise ValueError("text must be a non-empty string")
        if len(text) > DEVICE_ACTION_MAX_TEXT:
            raise ValueError(f"text is longer than {DEVICE_ACTION_MAX_TEXT} characters")
        payload["text"] = text
    return payload


def fetch_device_screen(device_id):
    """The controller's GET /devices/<id>/screen ({width, height, scale},
    device pixels). Returns (body, error)."""
    base = _controller_url()
    if not base:
        return None, _CONTROLLER_UNSET
    status, body = _get_json(f"{base}/devices/{quote(device_id, safe=':')}/screen",
                             headers=_controller_headers(), timeout=15)
    if status != 200:
        return None, f"controller screen size failed (status {status})"
    try:
        out: dict = {"width": int(body["width"]), "height": int(body["height"])}
    except (KeyError, TypeError, ValueError):
        return None, "controller screen size has no width/height"
    if isinstance(body.get("scale"), (int, float)) and not isinstance(body.get("scale"), bool):
        out["scale"] = body["scale"]
    return out, None


def post_device_action(device_id, payload):
    """POST a validated action to the controller. Returns (status, body):
    200 with {ok, value}; or the controller's error message as
    {error, code?} with 400/404/409 passed through, every other upstream
    failure 502."""
    base = _controller_url()
    if not base:
        return 502, {"error": _CONTROLLER_UNSET}
    import urllib.error
    import urllib.request
    try:
        req = urllib.request.Request(
            sec.check_http_url(f"{base}/devices/{quote(device_id, safe=':')}/actions"),
            data=json.dumps(payload).encode(), method="POST",
            headers={**_controller_headers(), "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as resp:  # nosec B310
            body = json.loads(resp.read().decode() or "{}")
        if not isinstance(body, dict):
            raise ValueError("the controller answered with non-object JSON")
        return 200, {"ok": bool(body.get("ok", True)), "value": body.get("value")}
    except urllib.error.HTTPError as e:
        return _controller_http_error(e, (400, 404, 409))
    except Exception as e:
        return 502, {"error": f"Mobile Controller unreachable at {base}: {e}"}


def _controller_http_error(e, passed_through):
    """(status, {error, controller_status, code?}) for a controller HTTPError:
    the message from its {"error": {"message", "code"}} body (or a bare
    string error); statuses in `passed_through` are kept, the rest are 502."""
    try:
        err = json.loads(e.read().decode() or "{}").get("error")
    except (ValueError, AttributeError, OSError):
        err = None
    finally:
        e.close()
    if isinstance(err, dict):
        message, code = str(err.get("message") or ""), err.get("code")
    else:
        message, code = (str(err) if err else ""), None
    out = {"error": message or f"the Mobile Controller answered HTTP {e.code}",
           "controller_status": e.code}
    if isinstance(code, str):
        out["code"] = code
    return (e.code if e.code in passed_through else 502), out


# ─── Devices page → Upload app: Run/apps/<entry_id>/ ───
# An uploaded .apk/.ipa is staged here only until it is installed: the
# install call deletes the entry whatever its outcome (no list of recent
# uploads; to install again, upload again). Entries never installed (page
# closed mid-way) are pruned after APP_STAGE_MAX_SECS, on every upload and
# at startup. Each entry holds the file under a fixed name (app.apk /
# app.ipa) plus meta.json; entry_id is random (one entry per upload).

APP_STAGE_MAX_SECS = 3600
APP_ENTRY_ID_RE = re.compile(r"[0-9a-f]{16}")
APP_PLATFORM_BY_EXT = {".apk": "android", ".ipa": "ios"}
APP_EXT_BY_PLATFORM = {v: k for k, v in APP_PLATFORM_BY_EXT.items()}
APP_ZIP_MAGIC = b"PK\x03\x04"
APP_INSTALL_TIMEOUT_SECS = 900  # an iOS install (signing, copy) can take minutes
APP_UPLOAD_CHUNK = 1024 * 1024
APP_FILENAME_MAX = 200
APP_NAME_MAX = 200
APP_NO_ID_LAUNCH_ERROR = ("the Mobile Controller did not report the app ID; "
                          "update it to launch apps automatically")
_APPS_LOCK = threading.Lock()  # entry creation, deletion and pruning


def apps_dir():
    """The library root. Follows TEST_DIR (tests point it at a scratch Run/).
    Not a run_N name, so run listings and run routes never see it."""
    return TEST_DIR / "apps"


def _utc_now_iso():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def sanitize_app_filename(raw):
    """The display name for an upload: the basename of `raw` with anything
    but letters, digits, space and ._-+() replaced by '_', capped. Never used
    as a path (the file is stored as app.apk / app.ipa)."""
    name = re.split(r"[\\/]", str(raw or ""))[-1].strip()
    name = re.sub(r"[^A-Za-z0-9 ._+()-]", "_", name).strip(" .")
    if len(name) > APP_FILENAME_MAX:
        stem, dot, ext = name.rpartition(".")
        name = (stem[:APP_FILENAME_MAX - len(ext) - 1] + dot + ext) if dot and len(ext) <= 8 \
            else name[:APP_FILENAME_MAX]
    return name


def app_platform_for_filename(name):
    """'android' for .apk, 'ios' for .ipa, else None."""
    return APP_PLATFORM_BY_EXT.get(os.path.splitext(name or "")[1].lower())


def _app_entry_dir(entry_id):
    """Run/apps/<entry_id> for a well-formed id (may not exist), else None."""
    if not isinstance(entry_id, str) or not APP_ENTRY_ID_RE.fullmatch(entry_id):
        return None
    try:
        return sec.safe_join(apps_dir(), entry_id)
    except sec.UnsafePath:
        return None


def load_app_entry(entry_id):
    """The entry's meta dict, or None when unknown or unreadable."""
    entry = _app_entry_dir(entry_id)
    if entry is None or not entry.is_dir():
        return None
    try:
        meta = json.loads((entry / "meta.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict) or meta.get("id") != entry_id \
            or meta.get("platform") not in APP_EXT_BY_PLATFORM:
        return None
    return meta


def app_entry_file(meta):
    """Path of the entry's stored app file."""
    return sec.safe_join(apps_dir(), meta["id"], "app" + APP_EXT_BY_PLATFORM[meta["platform"]])


def prune_stale_app_uploads(keep_id=None):
    """Delete staged uploads (and staging leftovers) older than
    APP_STAGE_MAX_SECS, never `keep_id`. Takes _APPS_LOCK."""
    root = apps_dir()
    if not root.is_dir():
        return
    cutoff = time.time() - APP_STAGE_MAX_SECS
    with _APPS_LOCK:
        for d in root.iterdir():
            if d.name == keep_id:
                continue
            try:
                if d.stat().st_mtime < cutoff:
                    shutil.rmtree(d) if d.is_dir() else d.unlink()
            except OSError:
                pass


class AppUploadError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def store_app_upload(stream, length, filename, user):
    """Stream `length` bytes from `stream` into Run/apps/ and return the
    entry's meta. The bytes go to a staging dir that is renamed in once
    complete, so a partial upload never becomes an entry. Raises
    AppUploadError (400: bad extension, not a zip, short body)."""
    shown = sanitize_app_filename(filename)
    platform = app_platform_for_filename(shown)
    if not platform:
        raise AppUploadError(400, "choose an .apk (Android) or .ipa (iOS) file")
    root = apps_dir()
    root.mkdir(parents=True, exist_ok=True)
    staging = sec.safe_join(root, f".staging-{uuid.uuid4().hex}")
    staging.mkdir()
    try:
        target = staging / ("app" + APP_EXT_BY_PLATFORM[platform])
        digest, head, left = hashlib.sha256(), b"", length
        with open(target, "wb") as f:
            while left > 0:
                chunk = stream.read(min(APP_UPLOAD_CHUNK, left))
                if not chunk:
                    raise AppUploadError(400, "the upload ended early")
                if len(head) < len(APP_ZIP_MAGIC):
                    head += chunk[:len(APP_ZIP_MAGIC) - len(head)]
                    if len(head) >= len(APP_ZIP_MAGIC) and head != APP_ZIP_MAGIC:
                        raise AppUploadError(400, "the file is not an app package (.apk and .ipa "
                                                  "files are zip archives)")
                digest.update(chunk)
                f.write(chunk)
                left -= len(chunk)
        if head != APP_ZIP_MAGIC:
            raise AppUploadError(400, "the file is not an app package (.apk and .ipa "
                                      "files are zip archives)")
        entry_id = uuid.uuid4().hex[:16]
        meta = {"id": entry_id, "filename": shown, "platform": platform, "size": length,
                "sha256": digest.hexdigest(), "uploaded_at": _utc_now_iso(),
                "uploaded_by": user or ""}
        sec.write_private_json(staging / "meta.json", meta)
        with _APPS_LOCK:
            os.rename(staging, sec.safe_join(root, entry_id))
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    prune_stale_app_uploads(keep_id=entry_id)
    return meta


def delete_app_entry(entry_id):
    """Remove a staged upload. False when unknown."""
    with _APPS_LOCK:
        entry = _app_entry_dir(entry_id)
        if entry is None or not entry.is_dir():
            return False
        shutil.rmtree(entry)
        return True


def _clean_app_id(value):
    return value if sec.valid_bundle_id(value) else None


def _clean_app_name(value):
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:APP_NAME_MAX]


def post_device_app(device_id, path):
    """Stream an app file to the controller's POST /devices/<id>/apps
    (install). Returns (status, body): 200 with the controller's JSON; or
    its error like post_device_action, with 400/404/409/413 passed
    through and every other upstream failure 502."""
    base = _controller_url()
    if not base:
        return 502, {"error": _CONTROLLER_UNSET}
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            req = urllib.request.Request(
                sec.check_http_url(f"{base}/devices/{quote(device_id, safe=':')}/apps"),
                data=f, method="POST",
                headers={**_controller_headers(), "Content-Type": "application/octet-stream",
                         "Content-Length": str(size)})
            with urllib.request.urlopen(req, timeout=APP_INSTALL_TIMEOUT_SECS) as resp:  # nosec B310
                body = json.loads(resp.read().decode() or "{}")
        if not isinstance(body, dict):
            raise ValueError("the controller answered with non-object JSON")
        return 200, body
    except urllib.error.HTTPError as e:
        return _controller_http_error(e, (400, 404, 409, 413))
    except Exception as e:
        return 502, {"error": f"Mobile Controller unreachable at {base}: {e}"}


def install_app_entry(entry_id, data):
    """POST /api/apps/<entry_id>/install {device, launch?}: install the
    staged upload on a controller device, then (launch defaults to true)
    start it with the controller's launch action. The upload is deleted
    once this answers, whatever the outcome: to try again, upload again.
    Returns (status, body)."""
    meta = load_app_entry(entry_id)
    if meta is None:
        return 404, {"error": "unknown app (an upload can be installed once; upload it again)"}
    try:
        return _install_app_entry(meta, data)
    finally:
        delete_app_entry(entry_id)


def _install_app_entry(meta, data):
    device_id = data.get("device")
    if not isinstance(device_id, str) or not DEVICE_ID_RE.fullmatch(device_id):
        return 400, {"error": "invalid device id"}
    launch = data.get("launch", True)
    if not isinstance(launch, bool):
        return 400, {"error": "launch must be true or false"}
    devices, error = get_controller_devices()
    if error and not devices:
        return 502, {"error": error}
    device = next((d for d in devices if d.get("id") == device_id), None)
    if device is None:
        return 404, {"error": "device not connected"}
    if device.get("platform") != meta["platform"]:
        return 400, {"error": "an .apk installs on Android devices only" if meta["platform"] == "android"
                     else "an .ipa installs on iOS devices only"}
    status, body = post_device_app(device_id, app_entry_file(meta))
    if status != 200:
        return status, body
    app_id = _clean_app_id(body.get("app_id"))
    app_name = _clean_app_name(body.get("app_name"))
    launched, launch_error = False, None
    if launch and not app_id:
        launch_error = APP_NO_ID_LAUNCH_ERROR
    elif launch:
        l_status, l_body = post_device_action(device_id, {"action": "launch", "bundle_id": app_id})
        if l_status == 200 and l_body.get("ok"):
            launched = True
        else:
            launch_error = l_body.get("error") or "the device did not launch the app"
    return 200, {"ok": True, "installed": True, "app_id": app_id, "app_name": app_name,
                 "launched": launched, "launch_error": launch_error}

SERVICE_NAME = "monkeytester"
API_VERSION = 1  # of this viewer's /health and /api/status; see AGENTS.md
CONTROLLER_API_VERSION = 2
VISION_API_VERSION = 2  # MonkeyTester-Plugin-AI; other OpenAI-style endpoints have no /health


def _get_json(url, headers=None, timeout=5):
    """GET and parse JSON. Returns (status, body), with status None if unreachable."""
    import urllib.error
    import urllib.request
    try:
        req = urllib.request.Request(sec.check_http_url(url), headers=headers or {})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, {}
    except Exception as e:
        return None, {"reason": str(e)}


def controller_status():
    """The Mobile Controller's state, for /api/status."""
    base = _controller_url()
    if not base:
        return {"ok": False, "error": _CONTROLLER_UNSET}
    status, body = _get_json(f"{base}/health")
    if status is None:
        return {"ok": False, "url": base, "error": f"unreachable: {body['reason']}"}
    version = body.get("api_version")
    if version != CONTROLLER_API_VERSION:
        return {"ok": False, "url": base, "api_version": version,
                "error": f"API version is {version}, expected {CONTROLLER_API_VERSION}; "
                         "update whichever is older"}
    return {"ok": bool(body.get("ok")), "url": base, "api_version": version,
            "appium": body.get("appium"), "adb": body.get("adb"),
            "docs": sec.plugin_docs_path(body.get("docs")) is not None}


_PLUGIN_SELECTED_CACHE = {}  # plugin name -> (selected model id, when)

_DEPRECATION_LOGGED = set()


def log_deprecation(msg):
    """Print a deprecation once per process, so old configs say it without spam."""
    if msg not in _DEPRECATION_LOGGED:
        _DEPRECATION_LOGGED.add(msg)
        print(f"DEPRECATED: {msg}", file=sys.stderr, flush=True)


def token_info(value):
    """Read-only view of a credential: {configured, last4} — never the value."""
    v = (value or "").strip()
    return {"configured": bool(v), "last4": v[-4:] if v else ""}


MANAGED_AI_MESSAGE = "managed by the MonkeyTester app"


def managed_ai_plugin(env=None):
    """(url, token) of the AI plugin when the MonkeyTester Mac
    app manages it ("managed mode"), else None.

    The Mac launcher picks the AI plugin's port and pairing token fresh on
    every launch and passes them as MT_MANAGED_AI_PLUGIN_URL and
    MT_MANAGED_AI_PLUGIN_TOKEN. Both are required: with either one missing
    the feature is off and config.json is the only source, as before. In
    managed mode the env values win over config.json (visual_plugin_url,
    visual_api_key) for every plugin call, and nothing writes them to
    config.json."""
    env = os.environ if env is None else env
    url = (env.get("MT_MANAGED_AI_PLUGIN_URL") or "").strip().rstrip("/")
    token = (env.get("MT_MANAGED_AI_PLUGIN_TOKEN") or "").strip()
    if url and token:
        return url, token
    return None


def ai_plugin_url(cfg=None):
    """The AI plugin's address: MT_MANAGED_AI_PLUGIN_URL in
    managed mode (managed_ai_plugin), else Settings → Device Plugins
    (config.json visual_plugin_url), '' when none is set. An AI
    entry in MT_PLUGINS is imported once at start (import_ai_plugin_address)
    and ignored after that."""
    managed = managed_ai_plugin()
    if managed:
        return managed[0]
    cfg = load_config() if cfg is None else cfg
    return (cfg.get("visual_plugin_url") or "").strip().rstrip("/")


def ai_pairing_token(cfg=None):
    """The pairing token for every call to the AI plugin:
    MT_MANAGED_AI_PLUGIN_TOKEN in managed mode, else config.json
    visual_api_key; '' when none is set."""
    managed = managed_ai_plugin()
    if managed:
        return managed[1]
    cfg = load_config() if cfg is None else cfg
    return (cfg.get("visual_api_key") or "").strip()


_AI_IMPORT_MESSAGE = ("imported AI plugin address from MT_PLUGINS; "
                      "the MT_PLUGINS entry is ignored from now on")


def import_ai_plugin_address(env=None):
    """One-time move of the AI address from MT_PLUGINS into
    config.json, run when the viewer starts. Only when config.json has no
    visual_plugin_url yet and MT_PLUGINS has an AI entry: writes
    visual_plugin_url (+ visual_plugin) atomically, keeping every other key
    (legacy visual_endpoint included, so a config that still has it keeps
    working). Afterwards an AI entry in MT_PLUGINS is ignored and
    that is logged once. Returns the imported URL, or ''.
    Does nothing in managed mode (the launcher app supplies the address on every
    launch)."""
    env = os.environ if env is None else env
    if managed_ai_plugin(env):
        return ""
    pc = _plugin_client()
    try:
        entries = dict(pc.parse_plugins(env.get("MT_PLUGINS", "")))
    except pc.PluginError as e:
        print(f"MT_PLUGINS is malformed, AI plugin address not imported: {e.message}",
              file=sys.stderr, flush=True)
        return ""
    env_url = next((u for n, u in entries.items() if pc.is_ai_identity(n)), "").strip().rstrip("/")
    if not env_url:
        return ""
    with _CONFIG_LOCK:
        cfg = load_config() if CONFIG_FILE.exists() else {}
        if ai_plugin_url(cfg):
            print(f"MT_PLUGINS has a {pc.AI_PLUGIN_NAME} entry; it is ignored — the address "
                  "comes from Settings → Device Plugins (config.json visual_plugin_url)",
                  file=sys.stderr, flush=True)
            return ""
        cfg["visual_plugin_url"] = env_url
        cfg["visual_plugin"] = pc.AI_PLUGIN_NAME
        save_config(cfg)
    print(f"{_AI_IMPORT_MESSAGE} ({env_url})", file=sys.stderr, flush=True)
    return env_url


def import_device_plugins(env=None):
    """One-time move of the device plugins from MT_PLUGINS into config.json
    (the `plugins` map {name: url}), run when the viewer starts — the same
    pattern as import_ai_plugin_address: the first start copies every entry,
    afterwards Settings → Device Plugins owns the list and the environment
    variable is ignored (that is logged once). AI is skipped —
    its own import handles it. Nothing is written when MT_PLUGINS has no
    device entry, so a later Settings add seeds from the still-live env then.
    Returns the imported map."""
    env = os.environ if env is None else env
    pc = _plugin_client()
    try:
        # Names are uppercase now: an MT_PLUGINS entry from before that
        # (esp32-sensor=...) is imported as ESP32-SENSOR.
        entries = {name.upper(): url for name, url in pc.parse_plugins(env.get("MT_PLUGINS", ""))
                   if not pc.is_ai_identity(name)}
    except pc.PluginError as e:
        print(f"MT_PLUGINS is malformed, device plugins not imported: {e.message}",
              file=sys.stderr, flush=True)
        return {}
    with _CONFIG_LOCK:
        cfg = load_config() if CONFIG_FILE.exists() else {}
        if isinstance(cfg.get("plugins"), dict):
            if entries:
                print("MT_PLUGINS device-plugin entries are ignored — Settings → Device "
                      "Plugins (config.json plugins) owns the list now",
                      file=sys.stderr, flush=True)
            return {}
        if not entries:
            return {}
        cfg["plugins"] = entries
        save_config(cfg)
    print(f"imported {len(entries)} device plugin(s) from MT_PLUGINS into config.json; "
          "Settings → Device Plugins owns the list from now on", file=sys.stderr, flush=True)
    return entries


def import_controller_url(env=None):
    """One-time move of CONTROLLER_URL into config.json's controller_url key,
    run when the viewer starts — the same pattern as import_device_plugins and
    import_ai_plugin_address: the first start copies the env address when the
    key is absent, afterwards Settings → Plugins → Controller Plugin owns the
    address and the environment variable is ignored (that is logged once).
    Nothing is written when the env has no address, so a later Settings add
    seeds the slot from scratch."""
    env = os.environ if env is None else env
    with _CONFIG_LOCK:
        cfg = load_config() if CONFIG_FILE.exists() else {}
        if "controller_url" in cfg:
            if (env.get("CONTROLLER_URL") or "").strip():
                print("CONTROLLER_URL is ignored — Settings → Plugins → "
                      "Controller Plugin (config.json controller_url) owns "
                      "the address", file=sys.stderr, flush=True)
            return ""
        url = (env.get("CONTROLLER_URL") or "").strip().rstrip("/")
        if not url:
            return ""
        cfg["controller_url"] = url
        save_config(cfg)
    print("imported CONTROLLER_URL into config.json controller_url; "
          "Settings → Plugins → Controller Plugin owns the address from now on",
          file=sys.stderr, flush=True)
    return url


def migrate_plugin_names():
    """One-time (idempotent) move to uppercase plugin names, run when the
    viewer starts: every device-plugin key of config.json `plugins` that is
    not uppercase is re-keyed to its uppercase form in place (its service
    token plugin:<old> moves to plugin:<NEW>), and visual_plugin becomes
    AI_PLUGIN_NAME when it names the AI by a legacy name (monkeytester-ai),
    else its uppercase form. Build plugin rows (object entries) keep their
    names: build plugins are not step commands. A key whose uppercase form is
    already taken is left as it is and logged. Returns {old: new}."""
    pc = _plugin_client()
    moved = {}
    with _CONFIG_LOCK:
        if not CONFIG_FILE.exists():
            return moved
        cfg = load_config()
        changed = False
        raw = cfg.get("plugins")
        if isinstance(raw, dict):
            out = {}
            for key, entry in raw.items():
                new = key.upper() if isinstance(key, str) else key
                if isinstance(entry, dict) or new == key or not pc.valid_plugin_name(new):
                    out[key] = entry
                    continue
                if new in raw or new in out:
                    print(f"plugin {key} not renamed to {new}: that name is already registered",
                          file=sys.stderr, flush=True)
                    out[key] = entry
                    continue
                out[new] = entry
                moved[key] = new
            if moved:
                cfg["plugins"] = out
                changed = True
        vp = cfg.get("visual_plugin")
        if isinstance(vp, str) and vp.strip():
            want = pc.AI_PLUGIN_NAME if pc.is_ai_identity(vp.strip()) else vp.strip().upper()
            if want != vp:
                cfg["visual_plugin"] = want
                changed = True
        if changed:
            save_config(cfg)
    for old, new in moved.items():
        token = auth.plugin_token(old)
        if token:
            auth.set_service_token(f"plugin:{old}", "")
            if not auth.plugin_token(new):
                auth.set_service_token(f"plugin:{new}", token)
        print(f"plugin {old} renamed to {new} (plugin names are uppercase)",
              file=sys.stderr, flush=True)
    return moved


def plugin_base_url(name, env=None):
    """Base URL of a plugin: the AI plugin's comes from Settings
    (config.json visual_plugin_url), any other from the plugin list in effect
    (config.json `plugins` once Settings owns it, else MT_PLUGINS); '' when
    unset."""
    pc = _plugin_client()
    if name == pc.AI_PLUGIN_NAME:
        return ai_plugin_url()
    try:
        owned = pc.parse_config_plugins(load_config())
    except pc.PluginError:
        owned = None
    if owned is not None:
        return owned.get(name, "")
    try:
        for pname, url in pc.parse_plugins((env if env is not None else os.environ).get("MT_PLUGINS", "")):
            if pname == name:
                return url.rstrip("/")
    except pc.PluginError:
        return ""
    return ""


def visual_plugin_name(cfg=None):
    """The AI plugin selected from the Device Plugins panel, or '' for a legacy
    endpoint config. Always AI in managed mode."""
    if managed_ai_plugin():
        return _plugin_client().AI_PLUGIN_NAME
    cfg = load_config() if cfg is None else cfg
    return (cfg.get("visual_plugin") or "").strip()


def plugin_selected(name, timeout=3):
    """The model the AI plugin currently has selected (GET /models), cached for
    10s. '' when the plugin is unreachable — the service ignores the model
    field anyway, this only fills the request."""
    now = time.monotonic()
    hit = _PLUGIN_SELECTED_CACHE.get(name)
    if hit and now - hit[1] < 10:
        return hit[0]
    sel = ""
    base = plugin_base_url(name)
    if base:
        try:
            pc = _plugin_client()
            token = ai_pairing_token() or None
            body = pc.ai_models(pc.PluginClient(name, base, token=token), timeout=timeout)
            sel = str(body.get("selected") or "")
        except _plugin_client().PluginError:
            sel = ""
    _PLUGIN_SELECTED_CACHE[name] = (sel, now)
    return sel


def vision_settings():
    """(endpoint, api_key, model), with what Settings saved winning over the
    environment. This is the same order run_on_device.py applies.

    The provider is plugin-based: config.json names the AI
    plugin (visual_plugin) and its endpoint is the plugin's address from
    Settings (visual_plugin_url). A config.json that still carries visual_endpoint/visual_model works
    as before and logs a deprecation once."""
    cfg = load_config()
    plugin = visual_plugin_name(cfg)
    legacy_copilot_selected(cfg)
    if plugin:
        base = plugin_base_url(plugin)
        if base:
            return (base + "/v1/chat/completions",
                    (ai_pairing_token(cfg) or os.environ.get("VISUAL_MODEL_API_KEY") or "").strip(),
                    plugin_selected(plugin))
    if plugin or cfg.get("visual_endpoint") or cfg.get("visual_model"):
        log_deprecation(
            "config.json uses visual_endpoint/visual_model for the local provider; "
            "Settings → Device Plugins now uses the AI plugin at the address "
            "set there (visual_plugin_url). Old setups keep working; remove the old keys "
            "to silence this.")
    return ((cfg.get("visual_endpoint") or os.environ.get("VISION_MODEL_API_URL")
             or os.environ.get("VISUAL_MODEL_ENDPOINT") or "").strip(),
            (cfg.get("visual_api_key") or os.environ.get("VISUAL_MODEL_API_KEY") or "").strip(),
            (cfg.get("visual_model") or os.environ.get("VISION_MODEL_NAME")
             or os.environ.get("VISUAL_MODEL_NAME") or "").strip())


COPILOT_MOVED_MESSAGE = (
    "GitHub Copilot is now configured on the MonkeyTester-Plugin-AI plugin: Settings → "
    "Device Plugins → AI → Configure → GitHub Copilot")


def legacy_copilot_selected(cfg=None):
    """True for a config.json from before Copilot moved into the AI plugin
    (visual_provider "copilot"). Logs a deprecation once; the runner refuses
    to start with such a config, and the Configure panel shows the same hint.
    Saving from the panel rewrites it."""
    cfg = load_config() if cfg is None else cfg
    if (cfg.get("visual_provider") or "").strip() != "copilot":
        return False
    log_deprecation('config.json selects visual_provider "copilot", which the viewer no '
                    "longer handles. " + COPILOT_MOVED_MESSAGE)
    return True


def models_url(chat_url):
    """The OpenAI-style /models URL beside a /chat/completions URL."""
    parts = urlparse(chat_url.strip())
    path = parts.path.rstrip("/")
    if path.endswith("/chat/completions"):
        path = path[:-len("/chat/completions")]
    elif not path.endswith("/v1"):
        path = path + "/v1" if path else "/v1"
    return parts._replace(path=path + "/models", query="", fragment="").geturl()


def list_local_models(chat_url, api_key=""):
    """Model ids an OpenAI-style endpoint offers (llama-server, Ollama, MonkeyTester-Plugin-AI).

    llama-server's router marks which model is loaded; that is passed through so
    the page can preselect it.
    """
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    status, body = _get_json(models_url(chat_url), headers=headers, timeout=8)
    if status is None:
        return {"ok": False, "error": f"unreachable: {body.get('reason')}", "models": []}
    if status != 200:
        return {"ok": False, "error": f"HTTP {status} from {models_url(chat_url)}", "models": []}
    models = []
    for m in body.get("data") or body.get("models") or []:
        mid = m.get("id") or m.get("name") or m.get("model") if isinstance(m, dict) else None
        if mid:
            state = (m.get("status") or {}).get("value") if isinstance(m.get("status"), dict) else None
            models.append({"id": mid, "loaded": state == "loaded"})
    return {"ok": True, "models": models}


def vision_status():
    """The vision model's state, for /api/status. /health is MonkeyTester-Plugin-AI's;
    an endpoint without one (llama.cpp, hosted APIs) is reported as unchecked.
    The new plugin-based local provider is checked through the plugin's own
    /health on the plugin contract."""
    if legacy_copilot_selected():
        return {"ok": False, "provider": "copilot", "error": COPILOT_MOVED_MESSAGE}
    plugin = visual_plugin_name()
    if plugin:
        base = plugin_base_url(plugin)
        if not base:
            return {"ok": False, "plugin": plugin,
                    "error": f"no address set for visual plugin {plugin!r} "
                             "(Settings → Device Plugins)"}
        pc = _plugin_client()
        client = pc.PluginClient(plugin, base)
        entry, body = pc._health_entry(client, 3)
        if not entry["ok"]:
            return {"ok": False, "plugin": plugin, "endpoint": base,
                    "provider": (body or {}).get("provider"),
                    "error": entry.get("error") or "plugin reports not ok"}
        # The plugin's /health names the active provider (local or copilot) and
        # its active model; the viewer only shows what the plugin reports.
        return {"ok": True, "plugin": plugin, "endpoint": base, "checked": True,
                "api_version": body.get("api_version"),
                "provider": str(body.get("provider") or "local"),
                "model": str(body.get("model") or "") or plugin_selected(plugin)}
    endpoint, _, _ = vision_settings()
    if not endpoint:
        return {"ok": False, "error": "No vision model endpoint configured"}
    parts = urlparse(endpoint)
    status, body = _get_json(f"{parts.scheme}://{parts.netloc}/health")
    if status is None:
        return {"ok": False, "endpoint": endpoint, "error": f"unreachable: {body['reason']}"}
    if body.get("service") != "monkeytester-ai":
        return {"ok": True, "endpoint": endpoint, "checked": False}
    version = body.get("api_version")
    if version != VISION_API_VERSION:
        return {"ok": False, "endpoint": endpoint, "api_version": version,
                "error": f"API version is {version}, expected {VISION_API_VERSION}; "
                         "update whichever is older"}
    return {"ok": bool(body.get("ok")), "endpoint": endpoint, "checked": True,
            "api_version": version, "model": body.get("model"),
            "model_loaded": body.get("model_loaded")}


def _plugin_client():
    """The runner's plugin_client module (mt-tests/scripts), so the viewer reads
    MT_PLUGINS exactly the way PLUGIN steps do."""
    scripts = str(Path(__file__).resolve().parent / "mt-tests" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import plugin_client
    return plugin_client


def plugins_status():
    """Each device plugin's /health, for /api/status: the plugin list in effect
    (config.json `plugins` once Settings owns it, else MT_PLUGINS) minus
    AI, plus AI at its Settings address. Plugins are
    optional (only tests with PLUGIN steps need them), so they don't change
    the top-level ok."""
    cfg = load_config()
    return _plugin_client().plugins_status(timeout=3, ai_url=ai_plugin_url(cfg),
                                           ai_token=ai_pairing_token(cfg),
                                           config=cfg)


def _ai_pairing_tokens():
    """{plugin name: pairing token} for the AI plugin, so its auth-gated /config
    is read with the credential it generated (the viewer's visual_api_key)."""
    key = ai_pairing_token()
    if not key:
        return {}
    ai = _plugin_client().AI_PLUGIN_NAME
    return {name: key for name in {visual_plugin_name() or ai, ai}}


def plugins_overview():
    """Active device plugins with live state and devices, for the Settings page,
    plus ai_plugin {name, url, configured, token:{configured,last4}}.

    The AI row is ALWAYS listed, even with no address configured:
    its Configure panel (plugin address + pairing token) is where the first
    address gets set, so an unconfigured row shows "not configured" and the
    Configure button. The synthesized entry has ok False, no config probe
    result and error AI_ROW_NOT_CONFIGURED."""
    pc = _plugin_client()
    cfg = load_config()
    url = ai_plugin_url(cfg)
    key = ai_pairing_token(cfg)
    managed = bool(managed_ai_plugin())
    out = pc.plugins_overview(timeout=3, tokens=_ai_pairing_tokens(), ai_url=url,
                              ai_token=key, config=cfg)
    if not any(p.get("name") == pc.AI_PLUGIN_NAME for p in out.get("plugins", [])):
        out["plugins"] = list(out.get("plugins", [])) + [{
            "name": pc.AI_PLUGIN_NAME, "url": "", "ok": False,
            "contract_version": None, "plugin": None, "source": "settings",
            "capabilities": [], "devices": [], "config": None,
            "error": AI_ROW_NOT_CONFIGURED}]
    for row in out["plugins"]:
        if row.get("name") == pc.AI_PLUGIN_NAME:
            # managed: the launcher app supplies the address and token; the panel
            # shows the address read-only and the server refuses edits (409).
            row["managed"] = managed
    # Build plugin registrations from the same registry (object entries in
    # config.json `plugins`), with their live /health — the Settings → Plugins
    # page's Build Plugin section lists them under kind "build".
    for name, entry in _builds().registry_plugins().items():
        try:
            row = _builds().plugin_health(_builds().load_config(), name)
        except builds.BuildError as e:
            row = {"name": name, "url": (entry or {}).get("url") or "", "ok": False,
                   "error": str(e)}
        row["source"] = "settings"
        row["kind"] = "build"
        out["plugins"].append(row)
    out["ai_plugin"] = {"name": pc.AI_PLUGIN_NAME, "url": url, "configured": bool(url),
                        "token": token_info(key), "managed": managed}
    # docs: the plugin's /health advertises a valid GET /docs path, so the
    # /plugins row shows its Documentation link (served via /plugins/docs/<name>).
    for row in out["plugins"]:
        row["docs"] = sec.plugin_docs_path(row.get("docs")) is not None
        _add_row_names(pc, row)
    return out


def _add_row_names(pc, row):
    """The /plugins row's names from its /health `plugin` field: display_name
    is what the Name column shows — the name the plugin reports right now —
    (the row key while the plugin can't be reached; AI for the
    AI row), default_name its fixed ID (PLUGIN_API.md) and renamable whether
    its Configure panel offers the Name section. The row key (`name`) stays
    the registry key / route segment. Build plugins are never renamable
    here: the rename call is in the device-plugin contract only."""
    name, default, renamable = pc.plugin_names(row.get("plugin"))
    key = row.get("name") or ""
    row["display_name"] = name or key
    row["default_name"] = default or key
    row["renamable"] = bool(renamable) and row.get("kind") != "build"


# ─── Plugin documentation (GET /plugins/docs/<name>) ───
# A plugin whose /health advertises "docs": "/docs" serves its README as an
# HTML page. The browser never talks to a plugin: the viewer fetches the page
# with that plugin's saved token and serves it under a sandbox CSP, so a
# script in the plugin's page can never run on the viewer's origin.
PLUGIN_DOCS_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
PLUGIN_DOCS_HEALTH_TIMEOUT = 3
PLUGIN_DOCS_TIMEOUT = 10
PLUGIN_DOCS_MAX_BYTES = 2 * 1024 * 1024
PLUGIN_DOCS_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
                   "base-uri 'none'; form-action 'none'; frame-ancestors 'none'; sandbox")
PLUGIN_DOCS_ERROR_CSP = ("default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
                         "form-action 'none'; frame-ancestors 'none'")
CONTROLLER_ROW_KEY = "controller"  # the Controller Plugin row's key on /plugins


class PluginDocsError(Exception):
    """status 404 (no such plugin / no documentation) or 502 (fetch failed)."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def plugin_docs_target(name):
    """(base url, request headers) for a /plugins row key, from the viewer's
    own config — the same lookups the rows and Configure panels use — or None
    for an unknown name. Device plugins, AI and build plugins
    send X-Plugin-Token; the Mobile Controller (row key "controller", unless a
    plugin is registered under that name) sends X-Controller-Token."""
    if not isinstance(name, str) or not PLUGIN_DOCS_NAME_RE.fullmatch(name):
        return None
    pc = _plugin_client()
    cfg = load_config()
    if name == pc.AI_PLUGIN_NAME:
        url = ai_plugin_url(cfg)
        if not url:
            return None
        key = ai_pairing_token(cfg)
        return url.rstrip("/"), ({"X-Plugin-Token": key} if key else {})
    try:
        devices = pc.load_plugins(cfg)
    except pc.PluginError:
        devices = {}
    if name in devices:
        token = auth.plugin_token(name) or devices[name].token or ""
        return devices[name].url.rstrip("/"), ({"X-Plugin-Token": token} if token else {})
    registry = _builds().registry_plugins()
    if name in registry:
        token = registry[name].get("token") or builds._saved_token(name)
        return registry[name]["url"].rstrip("/"), ({"X-Plugin-Token": token} if token else {})
    if name == CONTROLLER_ROW_KEY:
        base = _controller_url()
        if base:
            return base, _controller_headers()
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Turn every 3xx into an HTTPError: the docs proxy never follows one."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_plugin_docs(name):
    """The plugin's documentation page as bytes. Raises PluginDocsError:
    404 for an unknown name or a missing/invalid /health `docs` path, 502
    when the plugin is offline, redirects, answers non-HTML, an error or
    more than PLUGIN_DOCS_MAX_BYTES."""
    target = plugin_docs_target(name)
    if not target:
        raise PluginDocsError(404, f"There is no plugin named {name!r} on this viewer.")
    base, headers = target
    opener = urllib.request.build_opener(_NoRedirect)

    def open_(path, timeout, accept):
        req = urllib.request.Request(sec.check_http_url(base + path),
                                     headers={**headers, "Accept": accept})
        return opener.open(req, timeout=timeout)  # nosec B310

    try:
        with open_("/health", PLUGIN_DOCS_HEALTH_TIMEOUT, "application/json") as resp:
            health = json.loads(resp.read(256 * 1024).decode() or "{}")
    except urllib.error.HTTPError as e:
        e.close()
        raise PluginDocsError(502, f"GET /health answered HTTP {e.code}") from None
    except Exception as e:
        raise PluginDocsError(502, f"the plugin is unreachable ({getattr(e, 'reason', e)})") from None
    docs = sec.plugin_docs_path(health.get("docs") if isinstance(health, dict) else None)
    if not docs:
        raise PluginDocsError(404, "This plugin has no documentation.")
    try:
        with open_(docs, PLUGIN_DOCS_TIMEOUT, "text/html") as resp:
            if resp.headers.get_content_type() != "text/html":
                raise PluginDocsError(502, "the plugin answered with "
                                           f"{resp.headers.get_content_type()}, not text/html")
            body = resp.read(PLUGIN_DOCS_MAX_BYTES + 1)
    except PluginDocsError:
        raise
    except urllib.error.HTTPError as e:
        e.close()
        if 300 <= e.code < 400:
            raise PluginDocsError(502, f"the plugin answered with a redirect (HTTP {e.code})") from None
        raise PluginDocsError(502, f"GET {docs} answered HTTP {e.code}") from None
    except Exception as e:
        raise PluginDocsError(502, f"the plugin is unreachable ({getattr(e, 'reason', e)})") from None
    if len(body) > PLUGIN_DOCS_MAX_BYTES:
        raise PluginDocsError(502, "the page is larger than 2 MiB")
    return body


AI_NOT_CONFIGURED = ("no AI plugin configured — set its address first "
                     "in Settings → Device Plugins (its Configure panel)")

AI_ROW_NOT_CONFIGURED = ("not configured — set the plugin address in the row's "
                         "Configure panel")


def _changes_managed_ai_plugin(data):
    """True when a POST /api/config/visual-model body would change the AI
    plugin's address or pairing token, or remove the plugin: plugin_url
    (set or remove), set_token, generate_token, clear_token, and the legacy
    api_key / clear_api_key. Refused with 409 in managed mode."""
    if any(k in data for k in ("plugin_url", "set_token", "api_key")):
        return True
    return any(data.get(k) for k in ("generate_token", "clear_token", "clear_api_key"))


def _ai_plugin_address_op(url, api_key=None):
    """Set or remove the AI plugin's address (config.json
    visual_plugin_url + visual_plugin). Shared by POST /api/config/visual-model
    {plugin_url, api_key?} and the Settings → Plugins Add row (POST
    /api/config/plugins, a set op whose address is AI, or
    {"remove": "AI"}). Validate first — GET <url>/health must
    speak the plugin contract and name plugin AI, and GET
    <url>/config with the pairing token (api_key if given, else the stored
    one) must answer 200 — and store nothing when that fails. url "" removes
    the plugin. Caller holds _CONFIG_LOCK. Returns (http status, body)."""
    pc = _plugin_client()
    cfg = load_config()
    if not url.strip():
        cfg.pop("visual_plugin_url", None)
        if (cfg.get("visual_plugin") or "").strip() == pc.AI_PLUGIN_NAME:
            cfg.pop("visual_plugin", None)
        save_config(cfg)
        _PLUGIN_SELECTED_CACHE.clear()
        print("AI plugin address removed", file=sys.stderr, flush=True)
        return 200, {"saved": True, "plugin": "", "plugin_url": "",
                     "token": token_info(cfg.get("visual_api_key") or "")}
    given = api_key.strip() if isinstance(api_key, str) else ""
    token = given or (cfg.get("visual_api_key") or "").strip()
    try:
        url = pc.ai_validate_address(url, token=token or None, timeout=5)
    except pc.PluginError as e:
        status = 400 if e.code in ("invalid_request", "wrong_plugin", "contract") else 502
        return status, {"error": e.message, "code": e.code,
                        "plugin": pc.AI_PLUGIN_NAME, "plugin_status": e.status}
    cfg["visual_plugin_url"] = url
    cfg["visual_plugin"] = pc.AI_PLUGIN_NAME
    cfg.setdefault("visual_provider", "local")
    if given:
        cfg["visual_api_key"] = given
    save_config(cfg)
    _PLUGIN_SELECTED_CACHE.clear()
    print(f"AI plugin address set to {url}", file=sys.stderr, flush=True)
    return 200, {"saved": True, "plugin": pc.AI_PLUGIN_NAME, "plugin_url": url,
                 "token": token_info(cfg.get("visual_api_key") or "")}


def _plugin_registry(cfg):
    """The shared Settings → Plugins registry {name: entry} (device url
    strings and build objects): config.json `plugins` once it owns the list,
    else the still-live MT_PLUGINS device entries (AI never
    joins: its address is visual_plugin_url)."""
    pc = _plugin_client()
    raw = cfg.get("plugins")
    if isinstance(raw, dict):
        return dict(raw)
    try:
        return {n: u for n, u in pc.parse_plugins(os.environ.get("MT_PLUGINS", ""))
                if not pc.is_ai_identity(n)}
    except pc.PluginError:
        return {}


def _ai_reported_name(cfg):
    """The name the AI plugin reports on /health right now
    (None when none is configured or it doesn't answer)."""
    url = ai_plugin_url(cfg)
    if not url:
        return None
    status, body = _get_json(f"{url.rstrip('/')}/health", timeout=3)
    if status != 200 or not isinstance(body, dict):
        return None
    return _plugin_client().plugin_names(body.get("plugin"))[0]


def rename_collision(new, own_key, cfg):
    """The name_taken message when `new` is already the name of ANOTHER
    registered row — a device or build plugin key in the registry, or the
    AI row (its reserved key, or the custom name it reports) —
    else None. `own_key` is the row being renamed (its own name is never a
    collision). Checked by the viewer before it calls the plugin."""
    pc = _plugin_client()
    ai = pc.AI_PLUGIN_NAME
    if own_key != ai:
        if new == ai:
            return f"{ai} is reserved for the vision-model plugin; pick another name"
        if new == _ai_reported_name(cfg):
            return f"the vision-model plugin is already named {new}; pick another name"
    registry = _plugin_registry(cfg)
    if new in registry and new != own_key:
        kind = "build" if isinstance(registry[new], dict) else "test"
        return f"a {kind} plugin named {new} is already registered; pick another name"
    return None


def ai_plugin_client(cfg=None):
    """(plugin_client module, PluginClient) for the AI plugin at
    its Settings address (config.json visual_plugin_url), authenticated with
    the pairing token (visual_api_key). Raises PluginError(code=
    "not_configured") when no address is set."""
    pc = _plugin_client()
    cfg = load_config() if cfg is None else cfg
    url = ai_plugin_url(cfg)
    if not url:
        raise pc.PluginError(AI_NOT_CONFIGURED, "not_configured")
    key = ai_pairing_token(cfg)
    return pc, pc.PluginClient(pc.AI_PLUGIN_NAME, url, token=key or None)


# ─── Devices page → Record test (recorder.py holds the recordings) ───
# The AI plugins a recording can use. Only the configured one for now
# (config.json visual_plugin_url); its id is the viewer's internal name for
# it, the label its /health plugin.name. The request field `plugin` and the
# dropdown already take a list, so a second AI plugin needs no page change.
RECORD_AI_TIMEOUT = 120  # seconds per AI call (a model may load first)


def record_ai_plugins():
    """GET /api/record/plugins → {plugins: [{id, label, ok, commands,
    error}], error}. ok = usable for recording (answers /health and
    advertises step commands); error says why not (shown on the page)."""
    pc = _plugin_client()
    try:
        _, client = ai_plugin_client()
    except pc.PluginError as e:
        return {"plugins": [], "error": e.message}
    entry = {"id": pc.AI_PLUGIN_NAME, "label": pc.AI_PLUGIN_NAME, "ok": False,
             "commands": [], "error": None}
    try:
        health = client.health(timeout=5)
    except pc.PluginError as e:
        entry["error"] = f"the AI plugin does not answer: {e.message}"
        return {"plugins": [entry], "error": None}
    name = (health.get("plugin") or {}).get("name") if isinstance(health.get("plugin"), dict) else None
    if isinstance(name, str) and recorder.PREFIX_RE.fullmatch(name):
        entry["label"] = name
    entry["commands"] = recorder.parse_commands(health)
    if not entry["commands"]:
        entry["error"] = ("this AI plugin advertises no step commands — update the AI plugin "
                          "(no_commands)")
    else:
        entry["ok"] = True
    return {"plugins": [entry], "error": None}


def record_start(user, data):
    """POST /api/record/start {device, plugin} → {recording: id}. Reads the
    plugin's /health now and keeps its commands + name with the recording."""
    if not isinstance(data, dict):
        raise recorder.RecorderError(400, "send a JSON object", "bad_request")
    device, plugin = data.get("device"), data.get("plugin")
    if not isinstance(device, str) or not DEVICE_ID_RE.fullmatch(device):
        raise recorder.RecorderError(400, "invalid device id", "bad_request")
    pc = _plugin_client()
    if plugin != pc.AI_PLUGIN_NAME:
        raise recorder.RecorderError(400, f"unknown AI plugin {plugin!r}", "unknown_plugin")
    try:
        _, client = ai_plugin_client()
        health = client.health(timeout=5)
    except pc.PluginError as e:
        status = 400 if e.code == "not_configured" else 502
        raise recorder.RecorderError(status, e.message, e.code) from None
    commands = recorder.parse_commands(health)
    if not commands:
        raise recorder.RecorderError(400, "the AI plugin advertises no step commands — update "
                                          "the AI plugin", "no_commands")
    name = (health.get("plugin") or {}).get("name") if isinstance(health.get("plugin"), dict) else None
    if not isinstance(name, str) or not recorder.PREFIX_RE.fullmatch(name):
        raise recorder.RecorderError(502, "the AI plugin's /health has no usable plugin.name",
                                     "bad_response")
    device_name = device
    for d in cached_controller_devices() or []:
        if isinstance(d, dict) and d.get("id") == device:
            device_name = device_display_name(d)
            break
    rec = recorder.start(user, device, device_name, plugin, name, commands)
    return {"recording": rec.id}


def record_describe(client):
    """describe(kind, frame, payload) for recorder.build_steps: one
    /v1/chat/completions call to the AI plugin with the frame as image and
    the recorder's prompt; returns the reply text."""
    import base64
    pc = _plugin_client()

    def describe(kind, frame, payload):
        content = [{"type": "text", "text": recorder.prompt_for(kind, frame, payload)},
                   {"type": "image_url", "image_url": {
                       "url": "data:image/png;base64," + base64.b64encode(frame).decode()}}]
        reply = client._request("POST", "/v1/chat/completions",
                                {"messages": [{"role": "user", "content": content}],
                                 "temperature": 0.0, "max_tokens": 120},
                                timeout=RECORD_AI_TIMEOUT)
        try:
            return str(reply["choices"][0]["message"]["content"] or "")
        except (KeyError, IndexError, TypeError):
            raise pc.PluginError("the AI plugin's reply has no choices[0].message.content",
                                 "bad_response") from None
    return describe


def record_stop(user, rid):
    """POST /api/record/<id>/stop → {steps, warnings}: the recording is
    removed, then converted in one batch (one AI call per tap/text/check)."""
    rec = recorder.stop(user, rid)
    pc = _plugin_client()
    failure = None
    client = None
    try:
        _, client = ai_plugin_client()
    except pc.PluginError as e:
        failure = e
    ai_describe = record_describe(client) if client is not None else None

    def describe(kind, frame, payload):
        if ai_describe is None:
            raise failure or pc.PluginError(AI_NOT_CONFIGURED, "not_configured")
        return ai_describe(kind, frame, payload)
    steps, warnings = recorder.build_steps(rec.actions, rec.prefix, rec.commands, describe)
    return {"steps": steps, "warnings": warnings}


def record_check(user, rid):
    """POST /api/record/<id>/check: grab a frame, log a `check` → {actions}."""
    rec = recorder.get(user, rid)
    recorder.ensure_room(rec)
    t_start = time.monotonic()
    png, err = fetch_device_frame(rec.device)
    if png is None:
        raise recorder.RecorderError(502, err or "screenshot failed", "frame_failed")
    return {"actions": recorder.append(rec, "check", {}, t_start, time.monotonic(), png)}


def record_pr(user, data):
    """POST /api/record/pr {project, base, case, new_case, file, content}:
    forwarded to the project's build plugin POST /repos/<o>/<r>/tests."""
    info = recorder.last_info(user)
    return _builds().write_tests(data, info.get("device_name", ""), info.get("plugin", ""))


def visual_plugin_info(timeout=6):
    """Live view of the AI plugin for the Device Plugins panel (GET /api/visual-model/plugin).

    The plugin owns its whole provider config (local models, remote server,
    Copilot, the pairing token): this checks the AI plugin at its
    Settings address (plugin contract /health plus a working GET /models) and
    proxies its /models and /config. Credentials (pairing token, remote API
    key, GitHub token) are only ever seen here as {configured, last4}.
    """
    pc = _plugin_client()
    cfg = load_config()
    url = ai_plugin_url(cfg)
    clients = {}
    if url:
        clients[pc.AI_PLUGIN_NAME] = pc.PluginClient(pc.AI_PLUGIN_NAME, url)

    def probe(client):
        entry, _body = pc._health_entry(client, 3)
        info = {"name": client.name, "url": client.url, "ok": False,
                "contract_version": entry["contract_version"],
                "plugin": entry["plugin"], "error": entry.get("error"),
                "models": [], "selected": "", "installed": []}
        if info["error"]:
            return info
        try:
            body = pc.ai_models(client, timeout=timeout)
        except pc.PluginError as e:
            info["error"] = (f"{e.message} — a plugin without /models is not "
                             "an AI plugin")
            return info
        for m in body.get("data") or body.get("models") or []:
            if isinstance(m, dict) and m.get("id"):
                info["models"].append(str(m["id"]))
            elif isinstance(m, str):
                info["models"].append(m)
        info["ok"] = True
        info["selected"] = str(body.get("selected") or "")
        info["installed"] = [str(x) for x in (body.get("installed") or [])]
        return info

    key = ai_pairing_token(cfg)
    for client in clients.values():
        client.token = key or None
    infos = pc._each_plugin(clients, probe)
    qualified = [i for i in infos if i["ok"]]
    saved = visual_plugin_name(cfg)
    chosen = None
    for want in [saved, pc.AI_PLUGIN_NAME]:
        if chosen:
            break
        for i in qualified:
            if i["name"] == want:
                chosen = i
                break
    if not chosen and len(qualified) == 1:
        chosen = qualified[0]
    token = token_info(key)
    provider, copilot, config_error = "local", pc.public_copilot({}), None
    remote = pc.public_remote({})
    # The name the plugin reports (/health plugin.name), its fixed default
    # and whether it accepts a rename: the Configure panel's Name section.
    cur_name, default_name, renamable = pc.plugin_names(chosen["plugin"] if chosen else None)
    if chosen:
        try:
            public = pc.ai_config(clients[chosen["name"]], timeout=timeout)
            token = public["token"]
            provider, copilot, remote = public["provider"], public["copilot"], public["remote"]
            model = public["model"]
            # /config's model block is the LOCAL provider's (Ollama) list and
            # selection; /models follows whichever provider is active, so with
            # Copilot active it lists Copilot models. Prefer /config here.
            chosen["selected"] = model["selected"] or chosen["selected"]
            chosen["installed"] = model["installed"] or chosen["installed"]
        except pc.PluginError as e:
            config_error = {"code": e.code, "message": e.message}  # keep what /models told us
    return {"ok": bool(chosen),
            "plugin": chosen["name"] if chosen else "",
            "url": chosen["url"] if chosen else "",
            "models": chosen["models"] if chosen else [],
            "selected": chosen["selected"] if chosen else "",
            "installed": chosen["installed"] if chosen else [],
            "token": token,
            "provider": provider,
            "copilot": copilot,
            "remote": remote,
            "config_error": config_error,
            "legacy_copilot": legacy_copilot_selected(),
            "legacy_hint": COPILOT_MOVED_MESSAGE if legacy_copilot_selected() else "",
            "plugins": infos,
            "configured": bool(url),
            "managed": bool(managed_ai_plugin()),
            "name": cur_name or pc.AI_PLUGIN_NAME,
            "default_name": default_name or pc.AI_PLUGIN_NAME,
            "renamable": bool(renamable),
            "error": None if chosen else (
                (infos[0].get("error") or "the AI plugin is not answering") if infos
                else AI_NOT_CONFIGURED)}


def has_path_traversal(path):
    """True if a URL path could step outside the directory it's joined to.

    Run names and file paths from URLs are joined onto Run/, so this is checked once
    for every request, before any route. Encoded slashes count, because routes decode
    their segments and an absolute segment would replace the base path entirely.
    """
    decoded = unquote(path)
    lowered = path.lower()
    return ("\\" in decoded or "\0" in decoded or "%2f" in lowered or "%5c" in lowered
            or ".." in decoded.split("/"))


def resolve_run_targets(fields):
    """Resolve launch targets while preserving the legacy explicit device field."""
    mode = (fields.get("device_mode") or "specific").strip().lower()
    if mode not in {"specific", "android", "ios", "all"}:
        return None, "Invalid device mode"

    explicit = (fields.get("device") or "").split()
    if mode == "specific":
        if not explicit:
            return None, "At least one device is required"
        for device in explicit:
            # Device ids reach the runner's argv: allowlisted, never option-like.
            if not sec.valid_device_id(device):
                return None, f"Invalid device id {device[:64]!r}"
        android = [device for device in explicit if ":" in device]
        ios = []
        # IP:PORT is always Android. Anything else (a USB serial or an iPhone
        # UDID) has to be a device the controller serves, which gives its platform.
        others = [device for device in explicit if ":" not in device]
        if others:
            devices, _ = get_controller_devices()
            platforms = {d["id"]: d.get("platform") for d in devices}
            for device in others:
                if platforms.get(device) == "android":
                    android.append(device)
                elif platforms.get(device) == "ios":
                    ios.append(device)
                else:
                    return None, f"Device {device} is not connected to the Mobile Controller"
        return {"android": android, "ios": ios, "ios_placeholder": False}, None

    android = []
    if mode in {"android", "all"}:
        android, error = get_active_android_devices()
        if error:
            return None, error
        if not android and mode == "android":
            return None, "No active Android devices were found"

    ios = []
    if mode in {"ios", "all"}:
        ios, error = get_connected_ios_devices()
        if error:
            return None, error
        if not ios and mode == "ios":
            return None, "No connected iOS devices were found (connect an iPhone via USB)"

    return {
        "android": android,
        "ios": ios,
        "ios_placeholder": (mode in {"ios", "all"}) and not ios,
    }, None


def with_device_requirements(data):
    """A /api/builds/cases answer plus `requirements` {case: {lines, error}}:
    each case's DEVICE lines parsed by the runner's parser (lines =
    [{raw, platform, kind, names}], error = no or a malformed line). Only
    when the build plugin sent `devices`; without it the requirements are
    unknown and the form neither preselects nor blocks."""
    devices = data.get("devices")
    if isinstance(devices, dict):
        requirements = {}
        for case in data.get("cases") or []:
            values = devices.get(case) or []
            reqs, error = device_requirements.parse_device_lines(values)
            requirements[case] = {"lines": reqs, "error": error}
        data = {**data, "requirements": requirements}
    return data


MT_TESTS_DIR = Path(__file__).parent / "mt-tests"
RUN_ON_DEVICE_SCRIPT = MT_TESTS_DIR / "scripts" / "run_on_device.py"
UPLOADS_DIR = TEST_DIR / ".uploads"  # staging area, inside the already-gitignored Run/
MAX_APK_BYTES = 500 * 1024 * 1024
MAX_TXT_BYTES = 2 * 1024 * 1024
# SNAPSHOT baselines uploaded with a case: snapshots/<platform>/<W>x<H>@<scale>x/<name>.png
SNAPSHOT_PATH_RE = re.compile(
    r"^snapshots/(android|ios)/\d{2,5}x\d{2,5}@\d+(\.\d+)?x/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\.png$")
MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
MAX_BUILD_LOG_BYTES = 2 * 1024 * 1024
MAX_SNAPSHOT_FILES = 1000
CASE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
# Payload files a case's tests reference with `@file:<rel>` (sent as `payloads`
# parts, staged next to the tests): each path segment is a safe name.
PAYLOAD_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}$")
MAX_PAYLOAD_BYTES = 4096
MAX_PAYLOAD_FILES_PER_CASE = 32
RUN_ID_PATTERN = re.compile(r"^run_\d+$")
RUN_EXIT_CODE_FILE = "exit_code"
_RUN_LAUNCH_LOCK = threading.Lock()
# Runs execute one after another in the order they were submitted (Android and
# iOS share the one ESP32 board): each new run is told the previous run's
# process and waits for it to finish before touching any device.
_PREVIOUS_RUN = {"proc": None, "run_id": None}

# ── Press-event overlay ──
# The test runner (action_executor / ios_action_executor) posts every
# tap/swipe to /api/press-event while a run is active. The run detail page
# polls /api/press-events/<run> and draws markers on the live stream at the
# exact device pixels where the test is pressing. Events are kept in memory
# only, per run, with a short TTL — they are a live visual aid, not history.
_PRESS_EVENTS = {}
_PRESS_LOCK = threading.Lock()
_PRESS_TTL_SECONDS = 30.0
_PRESS_MAX_PER_RUN = 200


def _press_prune_locked():
    """Drop expired events; runs with no events are removed entirely."""
    now = time.time()
    for run in list(_PRESS_EVENTS.keys()):
        evs = _PRESS_EVENTS[run]
        fresh = [e for e in evs if now - e.get("ts", 0) <= _PRESS_TTL_SECONDS]
        if fresh:
            _PRESS_EVENTS[run] = fresh[-_PRESS_MAX_PER_RUN:]
        else:
            del _PRESS_EVENTS[run]


def _press_add(event):
    run = event.get("run")
    if not run or not RUN_ID_PATTERN.match(run):
        return
    with _PRESS_LOCK:
        _press_prune_locked()
        _PRESS_EVENTS.setdefault(run, []).append(event)


# Read-modify-write of Run/config.json happens on several request threads
# (and once at start for the AI address import).
_CONFIG_LOCK = threading.RLock()


def load_config():
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE) as f:
            return json.load(f)
    return {"video_size": "100%"}


def save_config(data):
    """Write Run/config.json atomically (temp file + rename), so a runner
    reading it at import never sees a half-written file. Always mode 0600:
    it holds the AI pairing token and build-plugin tokens."""
    sec.write_private_json(CONFIG_FILE, data)


# Run/config.json keys that only their own route may write: each holds a
# token or decides where one is sent, and those routes validate the value
# (/health, GET /devices, GET /config with the token), gate renames to
# admins and refuse edits in managed mode. POST /api/config refuses them.
CONFIG_ROUTE_OWNED_KEYS = {
    "visual_api_key": "/api/config/visual-model",
    "visual_plugin_url": "/api/config/plugins",
    "visual_plugin": "/api/config/plugins",
    "plugins": "/api/config/plugins",
    "controller_url": "/api/config/controller",
}


def public_config(config):
    """Run/config.json as GET/POST /api/config show it: without the AI
    pairing token copy (visual_api_key) or any token left in a plugin
    entry. Tokens are never returned (SECURITY.md, "Secret files")."""
    out = dict(config)
    out.pop("visual_api_key", None)
    plugins = out.get("plugins")
    if isinstance(plugins, dict):
        out["plugins"] = {name: ({k: v for k, v in entry.items() if k != "token"}
                                 if isinstance(entry, dict) else entry)
                          for name, entry in plugins.items()}
    return out


def detect_file_type(filepath):
    ext = filepath.suffix.lower()
    if ext in (".mp4",):
        return "video"
    elif ext in (".png", ".jpg", ".jpeg", ".webp"):
        return "image"
    elif ext == ".json":
        return "json"
    elif ext == ".txt":
        return "text"
    try:
        with open(filepath, "rb") as f:
            header = f.read(16)
        if header[:8] == b"\x89PNG\r\n\x1a\n":
            return "image"
        elif header[:6] in (b"\xff\xd8\xff",):
            return "image"
        elif header[:4] in (b"\x1a\x45df", b"ftyp", b"\x00\x00\x00\x18ftyp"):
            return "video"
    except Exception:
        pass
    return "other"


def parse_multipart_form(handler, max_body_bytes=None):
    """Hand-rolled multipart/form-data parser (stdlib only).

    Returns (fields, files):
      fields: {name: str}                                   -- plain form fields
      files:  {name: [{"filename": str, "content": bytes}]} -- file parts,
              grouped by field name (an <input multiple> produces several
              parts sharing the same name).
    """
    ctype = handler.headers.get("Content-Type", "")
    if not ctype.startswith("multipart/form-data"):
        raise ValueError("Expected multipart/form-data request")

    boundary = None
    for chunk in ctype.split(";"):
        chunk = chunk.strip()
        if chunk.startswith("boundary="):
            boundary = chunk[len("boundary="):].strip('"')
    if not boundary:
        raise ValueError("Missing multipart boundary")

    if max_body_bytes is None:
        max_body_bytes = sec.max_upload_bytes()
    try:
        length = sec.body_length(handler.headers, max_body_bytes)
    except sec.BodyError as e:
        raise ValueError(e.message) from None
    if length <= 0:
        raise ValueError("Empty request body")

    body = handler.rfile.read(length)
    delimiter = b"--" + boundary.encode()

    fields, files = {}, {}
    for part in body.split(delimiter):
        if part in (b"", b"--\r\n", b"--"):
            continue
        part = part[2:] if part[:2] == b"\r\n" else part  # strip leading CRLF after delimiter
        header_blob, sep, content = part.partition(b"\r\n\r\n")
        if not sep:
            continue  # not a real part (e.g. trailing "--")
        if content.endswith(b"\r\n"):
            content = content[:-2]

        headers = {}
        for line in header_blob.split(b"\r\n"):
            if b":" in line:
                k, _, v = line.partition(b":")
                headers[k.strip().lower().decode()] = v.strip().decode()

        disp = headers.get("content-disposition", "")
        name_m = re.search(r'name="([^"]*)"', disp)
        file_m = re.search(r'filename="([^"]*)"', disp)
        if not name_m:
            continue
        field = name_m.group(1)

        if file_m and file_m.group(1):
            files.setdefault(field, []).append({
                "filename": os.path.basename(file_m.group(1)),  # strip any client-sent path
                "path": file_m.group(1),  # as sent; only for parts that validate it (snapshots, payloads)
                "content": content,
            })
        else:
            fields[field] = content.decode("utf-8", errors="replace")

    return fields, files


def _payload_rel_error(rel):
    """Why `rel` is not an acceptable payload path inside a case, or None.
    It must be relative, posix, normalized, made of safe names, and not a
    `.txt` at the case root (the runner would run that as a test)."""
    if not rel or "\\" in rel or rel.startswith("/"):
        return "must be a relative posix path"
    segments = rel.split("/")
    for seg in segments:
        if seg in ("", ".", ".."):
            return "must be normalized (no empty, '.' or '..' segments)"
        if not PAYLOAD_SEGMENT_RE.match(seg):
            return ("may only use letters, digits, _ . - in each path segment "
                    "(not starting with '.')")
    if len(segments) == 1 and seg.lower().endswith(".txt"):
        return "is a .txt at the case root, which would run as a test"
    return None


def _plan_payloads(payload_parts, multi, cases, staged_paths):
    """Check the `payloads` parts of an upload; return ([(rel_path, bytes)], None)
    or (None, error). In a multi-case upload each part's path is
    `<case>/<rel>` for an uploaded case, in a single-case upload `<rel>`."""
    files, per_case = [], {}
    taken = set(staged_paths)
    dirs = {"/".join(p.split("/")[:i]) for p in taken for i in range(1, p.count("/") + 1)}
    for f in payload_parts:
        sent = f.get("path") or ""
        if multi:
            case, sep, rel = sent.partition("/")
            if not sep or case not in cases:
                return None, f"Payload {sent!r} must be <case>/<path> for an uploaded case"
        else:
            case, rel = "", sent
        problem = _payload_rel_error(rel)
        if problem:
            return None, f"Payload {sent!r} {problem}"
        if len(f["content"]) > MAX_PAYLOAD_BYTES:
            return None, f"Payload {sent!r} is larger than {MAX_PAYLOAD_BYTES} bytes"
        if not f["content"]:
            return None, f"Payload {sent!r} is empty (boards stage 1-{MAX_PAYLOAD_BYTES} bytes)"
        dest = f"{case}/{rel}" if multi else rel
        parents = {"/".join(dest.split("/")[:i]) for i in range(1, dest.count("/") + 1)}
        if dest in taken or dest in dirs or parents & taken:
            return None, f"Payload {sent!r} collides with another uploaded file"
        per_case[case] = per_case.get(case, 0) + 1
        if per_case[case] > MAX_PAYLOAD_FILES_PER_CASE:
            where = f"case {case}" if multi else "the case"
            return None, f"At most {MAX_PAYLOAD_FILES_PER_CASE} payload files per case ({where})"
        taken.add(dest)
        dirs |= parents
        files.append((dest, f["content"]))
    return files, None


def plan_test_upload(txt_parts, snapshot_parts, payload_parts=()):
    """Check the test files of a /api/run-test upload and decide where each
    one is staged (relative to the run's tests dir).

    Two layouts:
    - single case: flat ``INSTRUCTION.txt`` + test ``.txt`` files, snapshots
      as ``snapshots/<platform>/<W>x<H>@<scale>x/<name>.png``;
    - multi-case (one run for every case of a CI build): every test file is
      sent as ``<case>/<file>.txt`` and every snapshot as
      ``<case>/snapshots/...``; each case needs its own INSTRUCTION.txt and at
      least one test.

    `payload_parts` are the files the tests reference with `@file:<rel>`:
    sent as ``<rel>`` (single case) or ``<case>/<rel>`` (multi-case) and
    staged at that path next to the case's tests (see _plan_payloads).

    Returns ({"cases": [names] or [], "files": [(rel_path, bytes)]}, None) or
    (None, error).
    """
    for f in txt_parts:
        if len(f["content"]) > MAX_TXT_BYTES:
            return None, f"{f['filename']} exceeds size limit"
    if len(snapshot_parts) > MAX_SNAPSHOT_FILES:
        return None, f"At most {MAX_SNAPSHOT_FILES} snapshot baselines per run"
    for f in snapshot_parts:
        if not (0 < len(f["content"]) <= MAX_SNAPSHOT_BYTES) or not f["content"].startswith(b"\x89PNG"):
            return None, f"Snapshot {f['path']} is not a PNG within the size limit"

    multi = any("/" in (f.get("path") or "") for f in txt_parts)
    files = []
    if not multi:
        names = [f["filename"] for f in txt_parts]
        if names.count("INSTRUCTION.txt") != 1:
            return None, "Exactly one INSTRUCTION.txt file is required"
        if len(names) < 2:
            return None, "At least one test .txt file (besides INSTRUCTION.txt) is required"
        for f in snapshot_parts:
            if not SNAPSHOT_PATH_RE.match(f["path"]):
                return None, (f"Snapshot {f['path']!r} must be "
                              f"snapshots/<android|ios>/<W>x<H>@<scale>x/<name>.png")
        files += [(f["filename"], f["content"]) for f in txt_parts]
        files += [(f["path"], f["content"]) for f in snapshot_parts]
        payloads, error = _plan_payloads(payload_parts, False, [], [p for p, _ in files])
        if error:
            return None, error
        return {"cases": [], "files": files + payloads}, None

    by_case = {}
    for f in txt_parts:
        path = f.get("path") or ""
        if path == "SETUP.txt" and f["filename"] == "SETUP.txt":
            # Older submit.py versions upload mt-tests/SETUP.txt; it is no
            # longer used (cases run in case_order order), so drop it.
            continue
        case, sep, name = path.partition("/")
        if not sep or not CASE_NAME_RE.match(case) or name != f["filename"] or "/" in name:
            return None, f"Test file {f.get('path')!r} must be <case>/<file>.txt in a multi-case upload"
        by_case.setdefault(case, []).append(f)
    for case, parts in sorted(by_case.items(), key=lambda kv: case_order.case_sort_key(kv[0])):
        names = [p["filename"] for p in parts]
        if names.count("INSTRUCTION.txt") != 1:
            return None, f"Case {case}: exactly one INSTRUCTION.txt file is required"
        if len(names) < 2:
            return None, f"Case {case}: at least one test .txt file (besides INSTRUCTION.txt) is required"
        files += [(f"{case}/{p['filename']}", p["content"]) for p in parts]
    for f in snapshot_parts:
        case, sep, rest = (f.get("path") or "").partition("/")
        if not sep or case not in by_case or not SNAPSHOT_PATH_RE.match(rest):
            return None, (f"Snapshot {f['path']!r} must be "
                          f"<case>/snapshots/<android|ios>/<W>x<H>@<scale>x/<name>.png for an uploaded case")
        files.append((f"{case}/{rest}", f["content"]))
    payloads, error = _plan_payloads(payload_parts, True, by_case, [p for p, _ in files])
    if error:
        return None, error
    return {"cases": case_order.sort_cases(by_case), "files": files + payloads}, None


def _setup_log_url(run, run_dir, log, device_id=None):
    """URL of the log an UNAVAILABLE test links to: the run's console log, or
    a log file (e.g. the uploaded build log) inside the run dir."""
    if not log:
        return None
    if log == "console":
        return "/api/logs/" + quote(run)
    path = (run_dir / log).resolve()
    try:
        rel = path.relative_to(run_dir.resolve())
    except ValueError:
        return None
    return "/static/" + run + "/" + quote(str(rel)) if path.is_file() else None


def _read_exit_code(run):
    try:
        return int((TEST_DIR / run / RUN_EXIT_CODE_FILE).read_text().strip())
    except (OSError, ValueError):
        return None


def get_run_result(run):
    """Outcome of a run for CI: status is "running", "passed" or "failed".

    "passed" must be proven: finished, runner exit 0 when known, at least one
    test, and no failures. Anything else that has finished is "failed".
    """
    meta = get_run_metadata(run) or {}
    exit_code = _read_exit_code(run)
    counts = {key: int(meta.get(key) or 0)
              for key in ("passed", "failed", "cancelled", "unavailable", "total")}
    meta_status = meta.get("status")
    if meta_status == "running" and not _is_running(run):
        # Stale: _is_running stamped it interrupted — re-read the metadata.
        meta = get_run_metadata(run) or meta
        meta_status = meta.get("status")
    finished = meta_status in ("completed", "completed_with_failures", "failed",
                               "interrupted", "aborted")

    # The runner's exit is authoritative. Without it (viewer restarted during
    # the run, or a run started elsewhere) rely on finalized metadata.
    if exit_code is None and not finished:
        return {"status": "running", "reason": None, **counts}
    if exit_code not in (None, 0):
        reason = meta.get("error") or f"runner exited with code {exit_code}"
    elif meta_status != "completed":
        reason = meta.get("error") or f"run ended with status {meta_status}"
    elif counts["failed"]:
        reason = f"{counts['failed']} test(s) failed"
    elif counts["unavailable"]:
        reason = f"{counts['unavailable']} test(s) unavailable (setup failed)"
    elif not counts["total"]:
        reason = "no tests were executed"
    elif meta.get("record_snapshots"):
        # Record mode captured baselines without comparing: never a pass.
        return {"status": "recording",
                "reason": "record mode: snapshots were saved as new baselines, not compared",
                **counts}
    else:
        return {"status": "passed", "reason": None, **counts}
    return {"status": "failed", "reason": reason, **counts}


# A run whose metadata still says "running" but which has written nothing for
# this long has lost its runner (host shutdown, crash, kill -9): nothing will
# ever finalize it, so the watchdog stamps it "interrupted" and it reports as
# an error instead of hanging on "Running" forever.
STALE_RUN_SECS = int(os.environ.get("MT_STALE_RUN_SECS", "3600"))
RUN_TERMINAL_STATUSES = ("completed", "completed_with_failures", "failed",
                         "interrupted", "aborted")
RUN_TERMINAL_PHASES = ("completed", "completed_with_failures", "failed",
                       "aborted", "interrupted")


def _run_last_activity(name):
    """Most recent file-modification time (epoch) anywhere in the run dir.

    The runner touches console.log, pending_tests.json and result files at
    every step, so a run with no recent write has no live process behind it.
    """
    newest = None
    for root, _dirs, files in os.walk(TEST_DIR / name):
        for fname in files:
            try:
                mtime = os.stat(os.path.join(root, fname)).st_mtime
            except OSError:
                continue
            if newest is None or mtime > newest:
                newest = mtime
    return newest


def _interrupt_stale_run(name):
    """Stamp a stalled "running" run as interrupted so its state sticks."""
    reason = ("interrupted: no run activity for over "
              f"{STALE_RUN_SECS // 60} minutes — the runner process died "
              "(host shutdown, crash or kill)")
    meta_path = TEST_DIR / name / "run_metadata.json"
    try:
        meta = json.loads(meta_path.read_text())
    except (OSError, ValueError):
        meta = None
    if meta is not None and meta.get("status") == "running":
        meta["status"] = "interrupted"
        meta["error"] = reason
        meta["completed"] = time.strftime("%Y-%m-%d %H:%M:%S")
        for dev in meta.get("devices", []):
            if dev.get("status") == "running":
                dev["status"] = "interrupted"
                dev["completed"] = meta["completed"]
        try:
            meta_path.write_text(json.dumps(meta, indent=2))
        except OSError:
            pass
    # Terminalize the progress files so the run page stops rendering rows as
    # running: the run-root file and every device's own file.
    run_dir = TEST_DIR / name
    pending_files = [run_dir / "pending_tests.json"]
    devices_dir = run_dir / "devices"
    if devices_dir.is_dir():
        pending_files += sorted(devices_dir.glob("*/pending_tests.json"))
    for pf in pending_files:
        try:
            pt = json.loads(pf.read_text())
        except (OSError, ValueError):
            continue
        progress = pt.get("progress")
        if progress and progress.get("phase") not in RUN_TERMINAL_PHASES:
            progress["phase"] = "interrupted"
            progress["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            try:
                pf.write_text(json.dumps(pt, indent=2))
            except OSError:
                pass


def _is_running(name):
    """Return True if a run is still in progress (metadata or pending state).

    A "running" run with no file activity for STALE_RUN_SECS is interrupted on
    the spot (see _interrupt_stale_run) and reported as finished.
    """
    # Check run_metadata.json
    meta = get_run_metadata(name)
    if meta and meta.get("status") == "running":
        last = _run_last_activity(name)
        if last is None or time.time() - last > STALE_RUN_SECS:
            _interrupt_stale_run(name)
            return False
        return True
    # A finalized root metadata means the run is done, even if a stale
    # pending_tests.json still claims a non-terminal phase. This happens
    # with multi-device runs: progress writes go to devices/<id>/
    # pending_tests.json, leaving the root file stuck at the last phase
    # written before the device loop started.
    if meta and meta.get("status") in RUN_TERMINAL_STATUSES:
        return False
    # Check pending_tests.json
    pending_files = []
    devices_dir = TEST_DIR / name / "devices"
    if devices_dir.is_dir():
        # Multi-device run: progress is tracked per device. Device dirs are
        # named device_N for Android AND ios_device_N for iOS — glob "*" or
        # iOS progress becomes invisible.
        pending_files = sorted(devices_dir.glob("*/pending_tests.json"))
    root_pf = TEST_DIR / name / "pending_tests.json"
    if root_pf.exists() and not pending_files:
        pending_files = [root_pf]
    for pf in pending_files:
        try:
            pt = json.loads(pf.read_text())
            phase = pt.get("progress", {}).get("phase")
            if phase and phase not in RUN_TERMINAL_PHASES:
                # A pending file untouched since the stale threshold has no
                # live runner either (run killed before it wrote any
                # metadata): terminalize and do not count as running.
                try:
                    stale = time.time() - pf.stat().st_mtime > STALE_RUN_SECS
                except OSError:
                    stale = False
                if stale:
                    pt.setdefault("progress", {})["phase"] = "interrupted"
                    pt["progress"]["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    try:
                        pf.write_text(json.dumps(pt, indent=2))
                    except OSError:
                        pass
                else:
                    return True
            for t in pt.get("tests", []):
                if t.get("status") in ("running", "pending"):
                    return True
        except Exception:
            pass
    return False


# ─── Projects ───
# A project is one repo (owner/repo) on one build plugin (Settings →
# Configuration → Build & Test). A run records its repo in run_metadata.json
# as `repo`; runs without one (uploads with no repo, and every run from
# before projects existed) are Unassigned.
UNASSIGNED_PROJECT = "_unassigned"
SUBMIT_SCRIPT = Path(__file__).parent / "ci" / "mt-submit" / "submit.py"


def run_repo(fields):
    """The repo a new run belongs to, or "".

    A run started by a viewer build takes the build's repo: the viewer chose
    it, so an upload can't file the run under another project. Otherwise the
    `repo` form field (submit.py --repo) is used when it looks like owner/repo.
    """
    build_request = (fields.get("build_request") or "").strip()
    if build_request:
        try:
            build = _builds().load_build(build_request)
        except Exception:
            build = None
        if build and build.get("repo"):
            return build["repo"]
    repo = (fields.get("repo") or "").strip().strip("/")
    return repo if builds.REPO_RE.match(repo) else ""


COMMIT_RE = re.compile(r"[0-9a-f]{7,64}")
COMMIT_MESSAGE_MAX = 4000


def clean_commit_message(text):
    """A commit message fit for run_metadata.json and the runner's env:
    control characters (bar newline and tab) dropped, trailing blanks
    trimmed, capped at COMMIT_MESSAGE_MAX characters."""
    text = re.sub(r"[^\S\n]*\r?\n", "\n", str(text or ""))
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text)
    return text.strip()[:COMMIT_MESSAGE_MAX]


def legacy_gitea_plugin(cfg, repo=""):
    """The build plugin the deprecated /api/config/gitea* routes act on: the
    repo's project plugin, else build-local when registered, else the only
    (or first) registered plugin, else "build-local"."""
    for p in cfg["projects"]:
        if repo and p["repo"] == repo:
            return p["plugin"]
    if builds.MIGRATED_PLUGIN in cfg["plugins"] or not cfg["plugins"]:
        return builds.MIGRATED_PLUGIN
    return next(iter(cfg["plugins"]))


def legacy_gitea_settings(settings):
    """/api/config/build's body plus the old /api/config/gitea fields
    (url, configured, user, last4, saved_at, repos, branches), read from the
    plugin the alias acts on. Deprecated."""
    cfg = builds.load_config()
    name = legacy_gitea_plugin(cfg)
    health = next((p for p in settings.get("plugins", []) if p.get("name") == name), {}) or {}
    forge = health.get("forge") or {}
    projects = settings.get("projects", [])
    return {**settings, "deprecated": "use /api/config/build",
            "url": forge.get("url") or "", "configured": bool(forge.get("configured")),
            "user": forge.get("user") or "", "last4": "", "saved_at": "",
            "repos": [p["repo"] for p in projects],
            "branches": {p["repo"]: p["branch"] for p in projects if p.get("branch")}}


def clean_test_variables(tv, label):
    """Validate a {KEY: value} map from Settings -> Test Variables.

    Returns (clean map with upper-cased keys, None) or (None, error message).
    """
    if not isinstance(tv, dict):
        return None, f"{label} must be a JSON object"
    clean = {}
    for key, value in tv.items():
        key = str(key).strip().upper()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            return None, f"bad variable name {key!r}"
        if not isinstance(value, str):
            return None, f"value of {key} must be a string"
        clean[key] = value
    return clean, None


def run_project(meta):
    """A run's repo from its metadata, or "" when Unassigned."""
    repo = str((meta or {}).get("repo") or "").strip()
    return repo if builds.REPO_RE.match(repo) else ""


def run_commit(meta):
    """{commit, commit_message} from a run's metadata; "" for runs that
    recorded none (older runs, uploads without a checkout)."""
    meta = meta or {}
    commit = str(meta.get("commit") or "").strip().lower()
    return {"commit": commit if COMMIT_RE.fullmatch(commit) else "",
            "commit_message": clean_commit_message(meta.get("commit_message"))}


def project_matches(meta, project):
    """True when a run belongs to the dashboard's project filter.

    project: "" (all), UNASSIGNED_PROJECT, or owner/repo.
    """
    if not project:
        return True
    repo = run_project(meta)
    if project == UNASSIGNED_PROJECT:
        return not repo
    return repo == project


def list_projects():
    """{projects: [...], unassigned: bool} for the dashboard filter.

    Projects from Settings -> Build & Test come first in their saved order,
    then any other repo a run recorded (e.g. CI from a repo not in the list).
    """
    try:
        configured = builds.repos()
    except Exception:
        configured = []
    seen, unassigned = [], False
    for d in TEST_DIR.iterdir():
        if not d.is_dir() or not re.match(r"^run_\d+$", d.name):
            continue
        repo = run_project(get_run_metadata(d.name))
        if not repo:
            unassigned = True
        elif repo not in seen:
            seen.append(repo)
    projects = configured + sorted(r for r in seen if r not in configured)
    return {"projects": projects, "unassigned": unassigned}


def get_runs(sort="newest", project=""):
    """Get list of run directories sorted by run index or name.
    Returns objects: {name, date, branch, repo, commit, commit_message,
    is_running, status}
    project filters like project_matches().
    """
    idx_pat = re.compile(r"^run_(\d+)$")
    all_dirs = []
    for d in TEST_DIR.iterdir():
        # Skip the viewer's own folders (.uploads, .locks, .builds, apps).
        if not d.is_dir() or d.name.startswith(".") or d.name == apps_dir().name:
            continue
        name = d.name
        m = idx_pat.match(name)
        if m:
            run_idx = int(m.group(1))
            meta = get_run_metadata(name)
            date_str = (meta or {}).get("timestamp", name)
            branch = (meta or {}).get("branch") or ""
        else:
            run_idx = -1
            meta = None
            date_str = name
            branch = ""
        if not project_matches(meta, project):
            continue
        all_dirs.append((name, run_idx, date_str, branch, run_project(meta), run_commit(meta)))

    # Sort
    if sort == "newest":
        all_dirs.sort(key=lambda x: x[1], reverse=True)
    elif sort == "oldest":
        all_dirs.sort(key=lambda x: x[1])
    elif sort == "name_asc":
        all_dirs.sort(key=lambda x: x[0])
    elif sort == "name_desc":
        all_dirs.sort(key=lambda x: x[0], reverse=True)

    # Determine running status and final status per run
    def _get_status(name, running, counts):
        """Return status badge text: Running, Fail, Pass, or Error."""
        # If currently running
        if running:
            return "Running"
        # Check metadata for final result
        meta = get_run_metadata(name)
        if meta:
            if meta.get("status") == "interrupted":
                return "Error"
            if counts["failed"] > 0:
                return "Fail"
            if meta.get("record_snapshots") and (counts["passed"] > 0 or counts["reported_total"] > 0):
                return "Recording"
            if counts["passed"] > 0 or counts["reported_total"] > 0:
                return "Pass"
        return "Error"

    def _get_counts(name):
        """Test-case results summed over every device in the run.

        Multi-device runs keep the aggregate at the run root, so the root
        metadata is enough for both single- and multi-device runs.
        """
        meta = get_run_metadata(name) or {}

        def _int(key):
            try:
                return max(int(meta.get(key) or 0), 0)
            except (TypeError, ValueError):
                return 0

        passed, failed = _int("passed"), _int("failed")
        return {"passed": passed, "failed": failed, "total": max(_int("total"), passed + failed),
                "reported_total": _int("total")}

    out = []
    for name, ts, date_str, branch, repo, commit in all_dirs:
        running = _is_running(name)
        counts = _get_counts(name)
        status = _get_status(name, running, counts)
        counts.pop("reported_total")
        out.append({"name": name, "date": date_str, "branch": branch, "repo": repo, **commit,
                    "is_running": running, "status": status, **counts})
    return out


def delete_runs(names):
    """Delete the given run directories from TEST_DIR.

    Returns {deleted: [...], skipped: [{name, reason}, ...]}.
    Guards: only deletes directories that actually live inside TEST_DIR
    (rejects path traversal / non-existent names) and refuses to delete a
    run that is still in progress.
    """
    deleted, skipped = [], []
    for name in names:
        if not sec.valid_run_id(name):
            # Only run_N directories: never the viewer's own .uploads/.builds/.locks.
            skipped.append({"name": str(name)[:100], "reason": "invalid name"})
            continue
        run_dir = (TEST_DIR / name).resolve()
        # Path-traversal guard: the resolved dir must be a direct child of TEST_DIR.
        if run_dir.parent != TEST_DIR.resolve() or not run_dir.is_dir():
            skipped.append({"name": name, "reason": "not a valid run directory"})
            continue
        if _is_running(name):
            skipped.append({"name": name, "reason": "run is still in progress"})
            continue
        try:
            shutil.rmtree(run_dir)
            deleted.append(name)
        except Exception as e:
            skipped.append({"name": name, "reason": str(e)})
    return {"deleted": deleted, "skipped": skipped}


def get_dashboard_data(period="days", range_=None, project=""):
    """Get dashboard data: all runs, for a fixed date range.

    Args:
        period: bucket granularity — 'days' or 'months' (legacy: 'years' → months)
        range_: '1y' | '6m' | '3m' | '1m' | '1w' — how far back to show.
                Defaults to '1m'. 'days' → '1m', 'months' → '6m', 'years' → '1y'.

    Returns:
        {
            'all_runs':     { 'labels': [...], 'passed': [...], 'failed': [...], 'running': [...] },
        }
    """
    # Normalize range
    range_map = {
        '1y': (365, 'months'), '6m': (182, 'days'), '3m': (91, 'days'),
        '1m': (30, 'days'), '1w': (7, 'days'),
        'days': (30, 'days'), 'months': (182, 'days'), 'years': (365, 'months'),
    }
    key = (range_ if range_ in range_map else period if period in range_map else '1m')
    days_back, bucket = range_map[key]

    from datetime import datetime, timedelta
    now = datetime.now()
    cutoff = (now - timedelta(days=days_back)).date()

    idx_pat = re.compile(r"^run_(\d+)$")
    all_runs = []

    # Collect all runs with metadata
    for d in TEST_DIR.iterdir():
        if not d.is_dir():
            continue
        name = d.name
        m = idx_pat.match(name)
        if not m:
            continue

        meta = get_run_metadata(name)
        if not meta or not project_matches(meta, project):
            continue

        date_str = meta.get('timestamp', '')  # "YYYY-MM-DD HH:MM:SS" from metadata
        try:
            run_date = datetime.strptime(date_str[:10], '%Y-%m-%d').date()
        except (ValueError, TypeError):
            continue

        # Only include runs within the selected range (or still running)
        status = meta.get('status', 'unknown')
        if run_date < cutoff and status != 'running':
            continue

        def _count(key):
            try:
                return max(int(meta.get(key) or 0), 0)
            except (TypeError, ValueError):
                return 0

        all_runs.append({
            'name': name,
            'ts': int(m.group(1)),
            'status': status,
            'passed': _count('passed'),
            'failed': _count('failed'),
            'total': _count('total'),
            'is_running': status == 'running',
            'date': run_date,
        })

    # Sort by run index
    all_runs.sort(key=lambda x: x['ts'])

    # Bucket label + key for a run date
    if bucket == 'days':
        def bucket_of(run):
            d = run['date']
            return (d.strftime('%m-%d'), d)
    else:
        def bucket_of(run):
            d = run['date']
            return (d.strftime('%Y-%m'), d)

    def aggregate(runs):
        """Aggregate runs into consecutive day/month buckets spanning the
        full selected window (cutoff → today); days without runs stay at
        zero so the chart scale reflects the selected range."""
        labels = {}
        if bucket == 'days':
            d = cutoff
            while d <= now.date():
                labels[d.strftime('%m-%d')] = {'passed': 0, 'failed': 0, 'running': 0}
                d += timedelta(days=1)
        else:
            d = cutoff.replace(day=1)
            while d <= now.date():
                labels[d.strftime('%Y-%m')] = {'passed': 0, 'failed': 0, 'running': 0}
                d = (d + timedelta(days=32)).replace(day=1)
        for run in runs:
            key, _ = bucket_of(run)
            if key in labels:
                labels[key]['passed'] += run['passed']
                labels[key]['failed'] += run['failed']
                if run['is_running']:
                    labels[key]['running'] += 1
        return labels

    def to_chart(aggregated):
        return {
            'labels': list(aggregated.keys()),
            'passed': [aggregated[k]['passed'] for k in aggregated],
            'failed': [aggregated[k]['failed'] for k in aggregated],
            'running': [aggregated[k]['running'] for k in aggregated],
        }

    return {
        'all_runs': to_chart(aggregate(all_runs)),
    }


def get_device_run_dir(run, device_id=None):
    """Return a selected multi-device artifact directory, if valid.

    A device id of "legacy" (single-device runs) maps to the run root, where
    the artifacts live.
    """
    if not sec.valid_run_id(run):
        return None
    run_dir = TEST_DIR / run
    if not device_id or device_id == "legacy":
        return run_dir
    if not re.fullmatch(r"(?:ios_)?device_\d+", device_id):
        return None
    device_dir = run_dir / "devices" / device_id
    return device_dir if device_dir.is_dir() else None


def get_pending_payload(run, device_id=None):
    """The /api/pending body: one device's pending_tests.json, with the run
    status panel's snapshot mismatches added to its progress."""
    run_dir = get_device_run_dir(run, device_id)
    pending_file = run_dir / "pending_tests.json" if run_dir else None
    if not pending_file or not pending_file.exists():
        return {"tests": []}
    try:
        data = json.loads(pending_file.read_text())
        progress = data.get("progress")
        if isinstance(progress, dict):
            order = [t.get("name") for t in data.get("tests", [])
                     if isinstance(t, dict)]
            progress["snapshot_mismatches"] = get_snapshot_mismatches(run_dir, order)
        return data
    except Exception:
        return {"tests": [], "error": "Failed to parse pending data"}


RUN_EVENTS_CHECK_SECS = 0.5   # how often /api/run-events looks for changes
RUN_EVENTS_KEEPALIVE_SECS = 15


def run_state_signature(run):
    """A cheap fingerprint of everything test.html shows for a run, on every
    device: metadata, pending tests, result files and which videos exist.
    It changes when any of them is written. console.log and screenshots are
    left out: they change constantly and the page doesn't show them."""
    if not sec.valid_run_id(run):
        return ()
    run_dir = TEST_DIR / run
    dirs = [run_dir]
    devices_dir = run_dir / "devices"
    if devices_dir.is_dir():
        dirs += sorted(d for d in devices_dir.iterdir() if d.is_dir())
    sig = []
    for d in dirs:
        files = [d / "run_metadata.json", d / "pending_tests.json"]
        results = d / "results"
        if results.is_dir():
            files += sorted(results.glob("*.json"))
        for f in files:
            try:
                st = f.stat()
            except OSError:
                continue
            sig.append((str(f.relative_to(run_dir)), st.st_mtime_ns, st.st_size))
        outputs = d / "outputs"
        if outputs.is_dir():
            # Name only: a recording grows while it's written.
            sig += sorted(str(f.relative_to(run_dir)) for f in outputs.glob("*.mp4"))
    return tuple(sig)


def get_snapshot_mismatches(artifact_dir, test_order=None):
    """SNAPSHOT steps whose capture did not match the baseline, for the Run
    status panel: [{test, label, name, screen_class, diff_percent, tolerance,
    message}]. diff_percent is None when the sizes differ (no pixel compare).
    Ordered like test_order (test names), then by file name."""
    results_dir = artifact_dir / "results" if artifact_dir else None
    if not results_dir or not results_dir.is_dir():
        return []
    rank = {name: i for i, name in enumerate(test_order or [])}
    found = []
    for result_file in sorted(results_dir.glob("*_result.json")):
        try:
            result = json.loads(result_file.read_text())
        except (OSError, ValueError):
            continue
        steps = result.get("steps") if isinstance(result, dict) else None
        if not isinstance(steps, list):
            continue
        test = result.get("test") or result_file.name[:-len("_result.json")]
        for step in steps:
            snap = step.get("snapshot") if isinstance(step, dict) else None
            if not isinstance(snap, dict) or snap.get("status") != "mismatch":
                continue
            found.append({
                "test": test,
                "label": result.get("label") or test,
                "name": snap.get("name"),
                "screen_class": snap.get("screen_class"),
                "diff_percent": snap.get("diff_percent"),
                "tolerance": snap.get("tolerance"),
                "message": snap.get("message"),
            })
    found.sort(key=lambda m: rank.get(m["test"], len(rank)))
    return found


def platform_from_serial(serial):
    """'ios' for an iPhone UDID (hex + dashes), 'android' for anything else.

    Mirrors the runner's `_device_platform` classifier, so the viewer can
    resolve a device's platform for legacy single-device runs whose
    metadata never recorded one."""
    s = str(serial or "")
    if re.fullmatch(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}|[0-9A-Fa-f-]{36,40}", s):
        return "ios"
    return "android"


def get_device_summary(run):
    """Return per-device run summaries, including a legacy single-device view."""
    metadata = get_run_metadata(run)
    if not metadata:
        return {"devices": [], "active_device_id": None}
    devices = metadata.get("devices")
    if isinstance(devices, list):
        return {
            "devices": [dict(d, name=_friendly_device_name(d),
                             log_url=_setup_log_url(run, TEST_DIR / run, d.get("log")))
                        for d in devices],
            "active_device_id": metadata.get("active_device_id"),
        }
    device = metadata.get("device") or {}
    serial = device.get("model") or device.get("serial") or "Test device"
    return {
        "devices": [{
            "id": "legacy",
            "name": _friendly_device_name(device) or serial,
            "serial": serial,
            "platform": platform_from_serial(device.get("serial") or device.get("model") or ""),
            "status": metadata.get("status", "unknown"),
            "passed": metadata.get("passed", 0),
            "failed": metadata.get("failed", 0),
            "total": metadata.get("total", 0),
            "started": metadata.get("timestamp"),
            "completed": metadata.get("completed") or metadata.get("end_time"),
        }],
        "active_device_id": "legacy" if metadata.get("status") == "running" else None,
    }


def get_case_summary(run):
    """Per test-case (suite) summaries, summed over the run's devices.

    Tests are grouped by the runner's `case` field (or the `<case>__` name
    prefix on old runs). A run with a single case — including legacy flat
    tests — returns single=True so the run page can keep its current flat
    row layout. Each entry counts one execution per device the run is on:
    {case, passed, failed, unavailable, cancelled, running, pending,
    total, status}.
    """
    run_dir = TEST_DIR / run
    if not sec.valid_run_id(run) or not run_dir.is_dir():
        return {"cases": [], "single": True}
    devices_dir = run_dir / "devices"
    scan_dirs = [d for d in sorted(devices_dir.iterdir()) if d.is_dir()] \
        if devices_dir.is_dir() else []
    if not scan_dirs:
        scan_dirs = [run_dir]
    per_case = {}

    def _bucket(case):
        return per_case.setdefault(case, {"passed": 0, "failed": 0,
                                          "unavailable": 0, "cancelled": 0,
                                          "running": 0, "pending": 0})

    def _case_of(name, entry=None):
        case = (entry or {}).get("case") if isinstance(entry, dict) else None
        if isinstance(case, str) and case:
            return case
        return name.split("__", 1)[0] if "__" in name else ""

    for scan in scan_dirs:
        # One status per test in THIS device dir: result file wins over
        # progress state.
        statuses = {}
        for rf in sorted(scan.glob("results/*_result.json")):
            try:
                data = json.loads(rf.read_text())
            except Exception:
                continue
            name = data.get("test") or rf.name[:-len("_result.json")]
            statuses[name] = (name, data, (data.get("status") or "").upper())
        pending_file = scan / "pending_tests.json"
        if pending_file.exists():
            try:
                pending = json.loads(pending_file.read_text())
            except Exception:
                pending = {}
            for t in pending.get("tests", []):
                name = t.get("name") if isinstance(t, dict) else None
                if not name or name in statuses:
                    continue
                st = (t.get("status") or "pending").upper()
                if st in ("COMPLETED", "FAILED"):
                    # Progress claims it ended but the result file is not
                    # here — no reliable status, skip rather than guess.
                    continue
                statuses[name] = (name, t, st)
        for name, entry, st in statuses.values():
            bucket = _bucket(_case_of(name, entry))
            if st == "PASS":
                bucket["passed"] += 1
            elif st == "FAIL":
                bucket["failed"] += 1
            elif st == "UNAVAILABLE":
                bucket["unavailable"] += 1
            elif st == "CANCELLED":
                bucket["cancelled"] += 1
            elif st == "RUNNING":
                bucket["running"] += 1
            else:
                bucket["pending"] += 1

    # Cases the run is queued for but has not reached yet still get a row
    # (from run_metadata.json's cases list).
    meta = get_run_metadata(run) or {}
    queued = [c for c in (meta.get("cases") or []) if isinstance(c, str) and c]
    order = list(queued)
    for case in case_order.sort_cases(per_case):
        if case not in order:
            order.append(case)

    cases = []
    for case in order:
        b = per_case.get(case, {"passed": 0, "failed": 0, "unavailable": 0,
                                "cancelled": 0, "running": 0, "pending": 0})
        total = (b["passed"] + b["failed"] + b["unavailable"] +
                 b["cancelled"] + b["running"] + b["pending"])
        done = total - b["running"] - b["pending"]
        if b["running"] or (b["pending"] and done):
            status = "running"
        elif b["pending"] or total == 0:
            status = "pending"
        elif b["failed"] or b["unavailable"] or b["cancelled"]:
            status = "fail"
        elif b["passed"] == total:
            status = "pass"
        else:
            status = "unknown"
        cases.append({"case": case, "status": status, **b, "total": total})
    return {"cases": cases, "single": len(cases) <= 1}


def get_run_files(run, device_id=None):
    """Get all files in a run directory.

    At the run root (no device_id) the devices/ subdirectory IS included so
    the run detail page can discover which tests ran (rows are grouped by
    result-file basename). get_test_data() separately refuses to resolve a
    test result from a device subdir for a root query.
    """
    run_dir = TEST_DIR / run
    scan_dir = get_device_run_dir(run, device_id)
    if not run_dir.is_dir() or not scan_dir:
        return []
    files = []
    for f in scan_dir.rglob("*"):
        if f.is_file():
            ftype = detect_file_type(f)
            rel = f.relative_to(run_dir)
            files.append({
                "name": str(rel),
                "type": ftype,
                "size": f.stat().st_size,
            })
    return files


def get_run_metadata(run, device_id=None):
    """Get run metadata from run_metadata.json: a dict, or None when the run
    has none or it can't be read as a JSON object (e.g. a damaged file), so
    one bad run never breaks the run list or the dashboards."""
    run_dir = get_device_run_dir(run, device_id)
    if not run_dir:
        return None
    meta_file = run_dir / "run_metadata.json"
    try:
        with open(meta_file) as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return None
    return meta if isinstance(meta, dict) else None


def get_run_stream_device(run, device_id=None):
    """Return how the run page should show a run's device live.

    Android streams MJPEG; iOS has no stream, so the page polls one screenshot
    at a time.
    """
    metadata = get_run_metadata(run, device_id) or {}
    device = metadata.get("device") or {}
    serial = str(device.get("serial") or metadata.get("adb_host") or "")
    serial = serial[len("ios:"):] if serial.startswith("ios:") else serial
    live = next((d for d in cached_controller_devices() if d.get("id") == serial), None)
    if not live:
        return {"status": "unavailable",
                "reason": f"{serial or 'This device'} is not connected to the "
                          "Mobile Controller."}
    name = device_display_name(live)
    if live.get("platform") == "ios":
        return {"status": "ios", "serial": serial, "label": f"iOS · {name}",
                "reason": "iOS live view polls device screenshots."}
    return {"status": "mapped", "device": {"path": serial, "name": name}}


def get_run_summary(run, device_id=None):
    """Get run summary text."""
    run_dir = get_device_run_dir(run, device_id)
    if not run_dir:
        return ""
    for name in ("run_metadata.json", "summary.txt"):
        sf = run_dir / name
        if sf.exists():
            return sf.read_text()
    return ""


def _add_snapshot_urls(steps, run, run_dir, artifact_dir):
    """SNAPSHOT step paths are relative to the device dir; add /static/ URLs."""
    for step in steps:
        snap = step.get("snapshot") if isinstance(step, dict) else None
        if not isinstance(snap, dict):
            continue
        for key in ("actual", "baseline", "diff"):
            rel = snap.get(key)
            if not rel:
                continue
            path = (artifact_dir / rel).resolve()
            try:
                snap[key + "_url"] = "/static/" + run + "/" + quote(str(path.relative_to(run_dir.resolve())))
            except ValueError:
                pass


def _iter_result_files(run_dir):
    yield from sorted(run_dir.glob("results/*_result.json"))
    yield from sorted(run_dir.glob("devices/*/results/*_result.json"))


def build_snapshot_bundle(run):
    """Zip of the candidates in a run (missing, mismatched or recorded
    snapshots), laid out as mt-tests/<case>/snapshots/... so it unpacks
    straight into the app repo. Returns (bytes, count), or (None, 0)."""
    run_dir = TEST_DIR / run
    meta = get_run_metadata(run) or {}
    case = meta.get("case") if CASE_NAME_RE.match(str(meta.get("case") or "")) else "CASE"
    entries = {}
    for result_path in _iter_result_files(run_dir):
        try:
            result = json.loads(result_path.read_text())
        except (OSError, ValueError):
            continue
        device_dir = result_path.parent.parent
        # Multi-case runs record each test's case in its result.
        result_case = result.get("case") if CASE_NAME_RE.match(str(result.get("case") or "")) else case
        for step in result.get("steps") or []:
            snap = step.get("snapshot") if isinstance(step, dict) else None
            if not isinstance(snap, dict) or snap.get("status") not in ("missing", "mismatch", "recorded"):
                continue
            rel = f"snapshots/{snap.get('baseline_path', '')}"
            actual = (device_dir / str(snap.get("actual") or "")).resolve()
            if not SNAPSHOT_PATH_RE.match(rel) or not actual.is_file():
                continue
            try:
                actual.relative_to(run_dir.resolve())
            except ValueError:
                continue
            entries[f"mt-tests/{result_case}/{rel}"] = actual
    if not entries:
        return None, 0
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, path in sorted(entries.items()):
            zf.write(path, name)
    return buf.getvalue(), len(entries)


# ─── The app files a run was started with: Run/run_N/apps/ ───
# Kept with the run (deleted with it) so test.html's Download menu can offer
# them (the Devices page's Upload app takes the downloaded file). One file per
# platform, stored as <platform><ext>; apps/meta.json keeps the uploaded
# file names. Runs from before this existed have no apps/ folder.

RUN_APPS_DIR = "apps"
RUN_APP_EXTS = {"android": (".apk",), "ios": (".ipa", ".zip")}
RUN_APP_CHUNK = 1024 * 1024
RUN_APP_ROUTE_RE = re.compile(r"^/api/runs/(run_\d+)/apps/(android|ios)$")


def save_run_apps(run, app_paths, filenames=None):
    """Keep the staged app files (``{platform: Path}``) in the run folder.
    A hard link when possible (the staging dir is on the same disk and is
    removed after the run), else a copy. Never raises: a run must start
    even if its apps can't be kept."""
    if not run or not RUN_ID_PATTERN.match(run) or not app_paths:
        return
    try:
        dest_dir = sec.safe_join(TEST_DIR / run, RUN_APPS_DIR)
        dest_dir.mkdir(exist_ok=True)
        names = {}
        for platform, src in app_paths.items():
            ext = os.path.splitext(str(src))[1].lower()
            if ext not in RUN_APP_EXTS.get(platform, ()):
                continue
            dest = dest_dir / f"{platform}{ext}"
            try:
                os.link(src, dest)
            except OSError:
                shutil.copyfile(src, dest)
            names[platform] = sanitize_app_filename((filenames or {}).get(platform) or dest.name)
        sec.write_private_json(dest_dir / "meta.json", {"filenames": names})
    except Exception as e:
        print(f"Could not keep the app files of {run}: {e}", flush=True)


def run_app_file(run, platform):
    """Path of the run's kept app file for `platform`, or None."""
    if not RUN_ID_PATTERN.match(str(run or "")) or platform not in RUN_APP_EXTS:
        return None
    for ext in RUN_APP_EXTS[platform]:
        path = TEST_DIR / run / RUN_APPS_DIR / f"{platform}{ext}"
        if path.is_file():
            return path
    return None


def _run_app_download_name(run, platform, path):
    """<repo>-run_N-<platform><ext>, e.g. TimeAppDemo-run_342-android.apk."""
    try:
        repo = str((get_run_metadata(run) or {}).get("repo") or "").rsplit("/", 1)[-1]
    except (OSError, ValueError, AttributeError):
        repo = ""
    repo = re.sub(r"[^A-Za-z0-9._-]", "_", repo).strip("._")[:60]
    return (f"{repo}-" if repo else "") + f"{run}-{platform}{path.suffix.lower()}"


def get_run_downloads(run):
    """What the run page's Download menu can offer: {snapshots: N, apps:
    {android|ios: {filename, download_name, size, ext} or None}}."""
    _, count = build_snapshot_bundle(run)
    try:
        names = json.loads((TEST_DIR / run / RUN_APPS_DIR / "meta.json").read_text()).get("filenames") or {}
    except (OSError, ValueError, AttributeError):
        names = {}
    apps = {}
    for platform in RUN_APP_EXTS:
        path = run_app_file(run, platform)
        if path is None:
            apps[platform] = None
            continue
        ext = path.suffix.lower()
        apps[platform] = {"filename": names.get(platform) or path.name,
                          "download_name": _run_app_download_name(run, platform, path),
                          "size": path.stat().st_size, "ext": ext}
    return {"snapshots": count, "apps": apps}


TEST_SOURCE_MAX_BYTES = 256 * 1024


def get_test_source(run_dir, test_name, case=None):
    """The .txt files a test ran from, as the runner saved them under
    <run>/tests/[<case>/]: {test_file, test, instruction}. ``instruction`` is
    the case's INSTRUCTION.txt or None. Returns None when the run has no
    saved copy (runs from before the runner saved them)."""
    root = run_dir / "tests"
    stem = test_name
    if case:
        if not CASE_NAME_RE.match(str(case)) or not test_name.startswith(f"{case}__"):
            return None
        root = root / case
        stem = test_name[len(case) + 2:]
    test_path = root / f"{stem}.txt"
    try:
        test_path.resolve().relative_to((run_dir / "tests").resolve())
    except ValueError:
        return None
    if not test_path.is_file() or test_path.name == "INSTRUCTION.txt":
        return None

    def read(path):
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(TEST_SOURCE_MAX_BYTES)

    instruction = root / "INSTRUCTION.txt"
    try:
        return {
            "test_file": test_path.name,
            "test": read(test_path),
            "instruction": read(instruction) if instruction.is_file() else None,
        }
    except OSError:
        return None


def get_test_data(run, test_name, device_id=None):
    """Get parsed test data: status, steps, screenshots, video."""
    if not sec.valid_test_name(test_name):
        return {"status": "", "steps": [], "screenshots": [], "video": None,
                "result_file": None}
    files = get_run_files(run, device_id)
    run_dir = TEST_DIR / run
    artifact_dir = get_device_run_dir(run, device_id)

    # Find the result JSON
    result_file = None
    video_file = None
    screenshots = []

    for f in files:
         basename = f['name'].split("/").pop()
         # A root query (no device) must not resolve artifacts that belong to
         # a multi-device run's devices/<id> subdirectory — those are only
         # reachable via their per-device queries.
         if device_id is None and f["name"].startswith("devices/"):
             continue
         if basename == f"{test_name}_result.json":
             result_file = f
         elif basename == f"{test_name}.mp4":
             video_file = f
         elif f['type'] == "image" and basename.startswith(test_name):
             screenshots.append(f)

    # Also read screenshots from result JSON (primary source, set by runner)
    if result_file:
        result_path = run_dir / result_file["name"]
        try:
            with open(result_path) as f:
                result_json = json.load(f)
            if 'screenshots' in result_json and result_json['screenshots']:
                # Build file entries from the result JSON's screenshot list
                screenshots = []
                for ss_name in result_json['screenshots']:
                    candidates = (
                        artifact_dir / ss_name,
                        artifact_dir / "outputs" / ss_name,
                    )
                    ss_path = next((path for path in candidates if path.exists()), None)
                    if ss_path:
                        ftype = detect_file_type(ss_path)
                        screenshots.append({
                            'name': str(ss_path.relative_to(run_dir)),
                            'type': ftype,
                            'size': ss_path.stat().st_size,
                        })
        except Exception:
            pass

    data = {
        "status": "",
        "steps": [],
        "screenshots": screenshots,
        "video": video_file,
        "result_file": result_file,
    }

    if result_file:
        result_path = run_dir / result_file["name"]
        try:
            with open(result_path) as f:
                result_json = json.load(f)
            data["status"] = result_json.get("status", "")
            data["steps"] = result_json.get("steps", [])
            if result_json.get("error"):
                data["error"] = result_json["error"]
            data["log_url"] = _setup_log_url(run, run_dir, result_json.get("log"), device_id)
            _add_snapshot_urls(data["steps"], run, run_dir, artifact_dir)
            data["test_source"] = get_test_source(run_dir, test_name, result_json.get("case"))

            # Prefer the video path recorded by the runner (per-test capture file).
            # Fall back to the "<test_name>.mp4" guess for older runs without this field.
            video_rel = result_json.get("video")
            if video_rel:
                video_path = artifact_dir / video_rel
                if video_path.exists():
                    data["video"] = {
                        "name": str(video_path.relative_to(run_dir)),
                        "type": detect_file_type(video_path),
                        "size": video_path.stat().st_size,
                    }
        except Exception:
            pass

    return data


def configured_device_name(serial):
    """Name set for a device id on the Device Config section of /plugins, or ''.

    Run metadata records iOS serials as "ios:<udid>"; the config is keyed by
    the bare controller id, so the prefix is stripped before the lookup.
    """
    serial = str(serial or "").strip()
    if serial.lower().startswith("ios:"):
        serial = serial[4:]
    if not serial:
        return ""
    return (load_device_names().get(serial) or "").strip()


def _friendly_device_name(entry):
    """Resolve a display name for one device metadata entry.

    A name set on the Device Config section of /plugins for the device's serial wins, so a
    rename shows up on every run, old ones included. Otherwise use the name
    the runner recorded (ro.product.model, e.g. "SM-A155F"; iOS entries carry
    one too), then the serial.
    """
    configured = configured_device_name(entry.get("serial"))
    if configured:
        return configured
    name = (entry.get("name") or "").strip()
    if name:
        return name
    serial = (entry.get("serial") or "").strip()
    if not serial:
        return entry.get("id", "")
    if serial.lower().startswith("ios:"):
        return "iOS " + serial[4:8]
    return serial


def _scan_test_artifacts(artifact_dir, run_dir, test_name):
    """Read one test's result JSON + pending status from an artifact dir.

    Returns (test_status, pending_status, video_rel) where video_rel is
    relative to the RUN dir (for /static/ URLs) or None.
    """
    test_status = None
    pending_status = None
    video_rel = None

    pending_file = artifact_dir / "pending_tests.json"
    if pending_file.exists():
        try:
            pending = json.loads(pending_file.read_text())
            for t in pending.get("tests", []):
                if t.get("name") == test_name:
                    pending_status = t.get("status")
                    break
        except Exception:
            pass

    result_file = artifact_dir / "results" / f"{test_name}_result.json"
    if result_file.exists():
        try:
            result_json = json.loads(result_file.read_text())
            test_status = result_json.get("status")
            video = result_json.get("video")
            if video:
                video_path = artifact_dir / video
                if video_path.exists():
                    video_rel = str(video_path.relative_to(run_dir))
        except Exception:
            pass

    return test_status, pending_status, video_rel


def get_test_device_videos(run, test_name):
    """Per-device status + video for one test case.

    Multi-device runs: one entry per device in the aggregate metadata, each
    pointing at its own artifacts under devices/<id>/. Single-device (legacy)
    runs: one "legacy" entry for the run root. Used by the run detail page to
    list, on the right of each test row, the devices the test ran on and to
    swap the video when a device is selected.
    """
    run_dir = TEST_DIR / run
    if not sec.valid_run_id(run) or not sec.valid_test_name(test_name) or not run_dir.is_dir():
        return {"test": test_name, "devices": []}

    metadata = get_run_metadata(run) or {}
    devices = []
    entries = metadata.get("devices")

    if isinstance(entries, list):
        for entry in entries:
            device_id = entry.get("id") or ""
            if isinstance(entry.get("tests"), list) and test_name not in entry["tests"]:
                continue  # its DEVICE lines don't select this test's case
            device_dir = get_device_run_dir(run, device_id) if device_id else None
            test_status, pending_status, video_rel = (None, None, None)
            if device_dir is not None and device_dir.is_dir():
                test_status, pending_status, video_rel = _scan_test_artifacts(
                    device_dir, run_dir, test_name)
            devices.append({
                "id": device_id,
                "name": _friendly_device_name(entry),
                "platform": entry.get("platform", "android"),
                "serial": entry.get("serial", ""),
                "device_status": entry.get("status", "unknown"),
                "test_status": test_status,
                "pending_status": pending_status,
                "video": video_rel,
                "video_url": ("/static/" + run + "/" + video_rel) if video_rel else None,
            })
    else:
        # Legacy single-device run — artifacts live at the run root.
        device = metadata.get("device") or {}
        test_status, pending_status, video_rel = _scan_test_artifacts(
            run_dir, run_dir, test_name)
        legacy_entry = {"id": "legacy",
                        "name": device.get("name") or device.get("model") or "",
                        "serial": device.get("serial", "")}
        devices.append({
            "id": "legacy",
            "name": _friendly_device_name(legacy_entry) or "Test device",
            "platform": platform_from_serial(device.get("serial", "")),
            "serial": device.get("serial", ""),
            "device_status": metadata.get("status", "unknown"),
            "test_status": test_status,
            "pending_status": pending_status,
            "video": video_rel,
            "video_url": ("/static/" + run + "/" + video_rel) if video_rel else None,
        })

    return {"test": test_name, "devices": devices}


def parse_summary_stats(summary):
    """Extract pass/fail/total counts from summary text."""
    passed = failed = total = 0
    for line in summary.split("\n"):
        line = line.strip()
        if "Passed:" in line:
            try:
                passed = int(line.split(":")[-1].strip())
            except ValueError:
                pass
        elif "Failed:" in line:
            try:
                failed = int(line.split(":")[-1].strip())
            except ValueError:
                pass
        elif "Total:" in line:
            try:
                total = int(line.split(":")[-1].strip())
            except ValueError:
                pass
    return passed, failed, total


# ─── Login, sessions and tokens (viewer_auth.py holds the stores) ───
# Login is always required. Open without a session: the login page and the
# fonts it uses, /health, /api/auth/status, POST /api/login, /api/logout,
# /api/theme, and GET /ci/submit.py (the upload script build plugins fetch;
# it is this repo's own source). The CI endpoints also take the CI token, and
# the runner posts press events with its own per-start token.
PUBLIC_GET = {"/health", "/login", "/api/auth/status", "/api/theme", "/ci/submit.py"}
# An old /<page>.html URL (one path segment); _redirect_html_page 301s it.
HTML_PAGE_RE = re.compile(r"^/([A-Za-z0-9_-]+)\.html$")
PUBLIC_POST = {"/api/login", "/api/logout", "/api/theme"}
# Not pages: an unauthenticated request gets 401 JSON instead of a redirect.
API_PREFIXES = ("/api/", "/static/", "/stream/", "/convert-video/")


def _session_cookie(name, token):
    return (f"{name}={token}; Path=/; Max-Age={auth.COOKIE_AGE}; "
            "HttpOnly; SameSite=Strict")


def _expired_cookie(name):
    return f"{name}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"


def _is_result_route(path):
    return path.startswith("/api/runs/") and path.endswith("/result")


def _is_test_runs_route(method, path):
    """The routes the API token opens: start a test run, read its state."""
    if method == "POST":
        return path == run_requests.ROUTE
    return method in ("GET", "HEAD") and path.startswith(run_requests.ROUTE + "/")


def build_upload_allowed(build):
    """True while a build the viewer started still waits for its upload: not
    finished and no run attached yet. Its id then works once as the upload's
    credential (the build plugins upload with it and no CI token)."""
    return isinstance(build, dict) and build.get("state") not in builds.TERMINAL_STATES \
        and not build.get("runs")


def import_service_tokens(env=None):
    """One-time: CONTROLLER_TOKEN / IOS_CONTROLLER_TOKEN, PLUGIN_TOKEN /
    MT_PLUGIN_TOKEN_<NAME>, MT_CI_TOKEN and any build plugin token still kept
    in config.json move into service_tokens.json (Settings owns them)."""
    with _CONFIG_LOCK:
        config = load_config()
        plugins = config.get("plugins") if isinstance(config.get("plugins"), dict) else {}
        auth.import_env_tokens(plugins, env)
        # Build plugin tokens never stay in config.json.
        moved = False
        for name, entry in plugins.items():
            if isinstance(entry, dict) and entry.get("token"):
                if not auth.plugin_token(name):
                    auth.set_service_token(f"plugin:{name}", str(entry["token"]))
                entry["token"] = ""
                moved = True
        if moved:
            save_config(config)


@sec.harden_handler
class TestViewerHandler(SimpleHTTPRequestHandler):

    # ─── Auth gate ───
    auth_user = None    # {"username", "role", "default_password"} of the session
    auth_via = None     # "session", "ci_token", "api_token", "runner", "build_request", None

    def _cookie_name(self):
        """This instance's session cookie name (mt_auth_<port>)."""
        return auth.cookie_name(self.server.server_address[1])

    def _session_token(self):
        """The session cookie's value, or "". The per-port cookie wins; the
        old shared mt_auth cookie is the fallback (it is checked against this
        instance's own sessions like any token, and /api/auth/status then
        moves it to the per-port name)."""
        cookies = {}
        for cookie in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = cookie.strip().partition("=")
            cookies.setdefault(name, value)
        return cookies.get(self._cookie_name()) or cookies.get(auth.LEGACY_COOKIE_NAME, "")

    def _origin_ok(self, required):
        """CSRF check: the Origin (else Referer) host must equal Host. With
        neither header, the answer is `not required`."""
        host = (self.headers.get("Host") or "").strip().lower()
        for header in ("Origin", "Referer"):
            value = self.headers.get(header)
            if value is not None:
                return bool(host) and urlparse(value.strip()).netloc.lower() == host
        return not required

    def _authorize(self, method):
        """Decide whether this request may go on; if not, answer it (302 to
        /login for pages, 401 for APIs, 403 for a cross-site write) and
        return False. Sets self.auth_user / self.auth_via."""
        path = urlparse(self.path).path.rstrip("/") or "/"
        self.auth_user = auth.session_user(self._session_token())
        self.auth_via = "session" if self.auth_user else None
        writes = method not in ("GET", "HEAD", "OPTIONS")
        public = (path in PUBLIC_POST) if writes else \
            (path in PUBLIC_GET or path == "/fonts" or path.startswith("/fonts/"))
        if public:
            if writes and not self._origin_ok(required=False):
                self.send_json_status(403, {"error": "cross-site request refused"})
                return False
            return True
        if method == "POST" and path == "/api/press-event" and self.headers.get(auth.RUNNER_HEADER):
            if auth.runner_token_valid(self.headers.get(auth.RUNNER_HEADER)):
                self.auth_via = "runner"
                return True
            self.send_json_status(401, {"error": "invalid runner token"})
            return False
        ci_route = (method == "GET" and _is_result_route(path)) or \
            (method == "POST" and path == "/api/run-test")
        if ci_route and self.headers.get("Authorization"):
            if auth.ci_token_valid(self.headers.get("Authorization")):
                self.auth_via = "ci_token"
                return True
            self.send_json_status(401, {"error": "invalid CI token"})
            return False
        if _is_test_runs_route(method, path) and self.headers.get("Authorization"):
            if auth.api_token_valid(self.headers.get("Authorization")):
                self.auth_via = "api_token"
                return True
            self.send_json_status(401, {"error": "invalid API token", "code": "unauthorized"})
            return False
        if self.auth_user:
            if writes and not self._origin_ok(required=True):
                self.send_json_status(403, {"error": "cross-site request refused "
                                                     "(Origin/Referer must match the Host)"})
                return False
            return True
        if method == "POST" and path == "/api/run-test":
            # handle_run_test accepts it only for a build still waiting for
            # its upload (see build_upload_allowed).
            self.auth_via = "build_request"
            return True
        if method in ("GET", "HEAD") and not path.startswith(API_PREFIXES) and path != "/devices":
            target = self.path if path != "/" else ""
            self.send_response(302)
            self.send_header("Location", "/login" + ("?next=" + quote(target, safe="") if target else ""))
            self.end_headers()
            return False
        self.send_json_status(401, {"error": "Authentication required", "login": "/login"})
        return False

    def _admin_required(self):
        if (self.auth_user or {}).get("role") == "admin":
            return True
        self.send_json_status(403, {"error": "Only an admin can do this"})
        return False

    def _send_json_with_cookie(self, cookie_value, data, status=200):
        """JSON plus Set-Cookie header(s) (written before the body).
        `cookie_value` is one Set-Cookie value or a list of them."""
        payload = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        for value in ([cookie_value] if isinstance(cookie_value, str) else cookie_value):
            self.send_header("Set-Cookie", value)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def send_text_status(self, status, text):
        body = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_login(self):
        """POST /api/login {username, password} -> session cookie. Per-IP
        throttle: after 5 failures each further one doubles the wait (429)."""
        ip = self.client_address[0]
        wait = auth.THROTTLE.wait_left(ip)
        if wait > 0:
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Retry-After", str(int(wait) + 1))
            self.end_headers()
            self.wfile.write(json.dumps({"error": f"Too many failed sign-ins; try again in "
                                                  f"{int(wait) + 1} s"}).encode())
            return
        data = self._read_json_body()
        if data is None:
            return
        token = auth.login(str(data.get("username") or ""), str(data.get("password") or ""))
        if not token:
            auth.THROTTLE.failed(ip)
            self.send_json_status(401, {"error": "Invalid username or password"})
            return
        auth.THROTTLE.succeeded(ip)
        self._send_json_with_cookie(_session_cookie(self._cookie_name(), token), {"success": True})

    def handle_logout(self):
        """End this browser's session (others stay signed in) and clear its cookie."""
        auth.logout(self._session_token())
        self._send_json_with_cookie(
            [_expired_cookie(self._cookie_name()), _expired_cookie(auth.LEGACY_COOKIE_NAME)],
            {"success": True})

    def handle_change_password(self):
        """POST /api/account/password {current_password, new_password}: any
        signed-in user, own account. Ends that user's other sessions; the
        browser that saved gets a fresh cookie."""
        data = self._read_json_body()
        if data is None:
            return
        try:
            token = auth.change_password(self.auth_user["username"],
                                         str(data.get("current_password") or ""),
                                         data.get("new_password"))
        except auth.AuthError as e:
            self.send_json_status(e.status, {"error": e.message})
            return
        self._send_json_with_cookie(_session_cookie(self._cookie_name(), token), {"success": True})

    def handle_users(self):
        """POST /api/users (admin), ONE action per request:
        {"create": {username, password, role?}}, {"reset_password": {username,
        password}}, {"delete": username}, {"set_role": {username, role}}."""
        data = self._read_json_body()
        if data is None:
            return
        if len(data) != 1:
            self.send_json_status(400, {"error": "send exactly one of create, reset_password, "
                                                 "delete, set_role"})
            return
        (action, arg), = data.items()
        try:
            if action == "create" and isinstance(arg, dict):
                auth.create_user(arg.get("username"), arg.get("password"), arg.get("role") or "user")
            elif action == "reset_password" and isinstance(arg, dict):
                auth.reset_password(str(arg.get("username") or ""), arg.get("password"))
            elif action == "delete" and isinstance(arg, str):
                auth.delete_user(arg, self.auth_user["username"])
            elif action == "set_role" and isinstance(arg, dict):
                auth.set_role(str(arg.get("username") or ""), arg.get("role"))
            else:
                self.send_json_status(400, {"error": f"unknown or malformed action {action!r}"})
                return
        except auth.AuthError as e:
            self.send_json_status(e.status, {"error": e.message})
            return
        self.send_json({"ok": True, "users": auth.list_users()})

    def handle_ci_token(self):
        """POST /api/config/ci-token (admin): {"generate": true} -> the new
        token, shown this once; {"remove": true}."""
        data = self._read_json_body()
        if data is None:
            return
        if data.get("generate") is True:
            token = auth.generate_ci_token()
            self.send_json({"token": token, **auth.ci_token_info()})
        elif data.get("remove") is True:
            auth.remove_ci_token()
            self.send_json(auth.ci_token_info())
        else:
            self.send_json_status(400, {"error": 'send {"generate": true} or {"remove": true}'})

    def handle_api_token(self):
        """POST /api/config/api-token (admin): {"generate": true} -> the new
        token, shown this once; {"remove": true}."""
        data = self._read_json_body()
        if data is None:
            return
        if data.get("generate") is True:
            token = auth.generate_api_token()
            self.send_json({"token": token, **auth.api_token_info()})
        elif data.get("remove") is True:
            auth.remove_api_token()
            self.send_json(auth.api_token_info())
        else:
            self.send_json_status(400, {"error": 'send {"generate": true} or {"remove": true}'})

    def service_tokens_view(self):
        """GET /api/config/service-tokens: {configured, last4, saved_at} per
        service — never a token."""
        cfg = load_config()
        plugins = cfg.get("plugins") if isinstance(cfg.get("plugins"), dict) else {}
        data = auth.load_tokens()
        return {
            "controller": {"url": _controller_url(), **auth.token_info(data.get("controller"))},
            "plugins": [{"name": n, "kind": "build" if isinstance(e, dict) else "device",
                         "url": e.get("url") if isinstance(e, dict) else e,
                         **auth.token_info(data["plugins"].get(n))}
                        for n, e in sorted(plugins.items())],
        }

    def handle_service_tokens(self):
        """POST /api/config/service-tokens (admin):
        {"set": {"service": "controller"|"plugin:<name>", "token"}} — checked
        against the service's authenticated endpoint first (Mobile-Controller
        GET /devices with X-Controller-Token; a device plugin GET /devices, a
        build plugin GET /config with X-Plugin-Token); nothing is stored if
        the check fails. {"remove": "controller"|"plugin:<name>"}."""
        data = self._read_json_body()
        if data is None:
            return
        if set(data) == {"remove"} and isinstance(data["remove"], str):
            service = data["remove"]
            if not self._known_service(service):
                return
            auth.set_service_token(service, "")
            self.send_json(self.service_tokens_view())
            return
        op = data.get("set")
        if set(data) != {"set"} or not isinstance(op, dict) or not isinstance(op.get("service"), str) \
                or not isinstance(op.get("token"), str) or not op["token"].strip():
            self.send_json_status(400, {"error": 'send {"set": {"service", "token"}} or {"remove": service}'})
            return
        service, token = op["service"], op["token"].strip()
        entry = self._known_service(service)
        if not entry:
            return
        error = self._check_service_token(service, entry, token)
        if error:
            self.send_json_status(error[0], {"error": error[1]})
            return
        auth.set_service_token(service, token)
        self.send_json(self.service_tokens_view())

    def _known_service(self, service):
        """The registry entry for a service name (True for the controller),
        or answer 400 and return None."""
        if service == "controller":
            return True
        if service.startswith("plugin:"):
            plugins = load_config().get("plugins")
            entry = plugins.get(service[len("plugin:"):]) if isinstance(plugins, dict) else None
            if entry:
                return entry
        self.send_json_status(400, {"error": f"unknown service {service!r}"})
        return None

    def _check_service_token(self, service, entry, token):
        """None when `token` opens the service's authenticated endpoint, else
        (status, message)."""
        if service == "controller":
            base = _controller_url()
            if not base:
                return 400, "CONTROLLER_URL is not set, so the token can't be checked"
            status, _ = _get_json(f"{base}/devices", headers={"X-Controller-Token": token}, timeout=5)
            if status == 200:
                return None
            if status in (401, 403):
                return 400, "the Mobile-Controller rejected the token (GET /devices: %d)" % status
            return 502, f"the Mobile-Controller did not answer GET /devices (status {status})"
        name = service[len("plugin:"):]
        if isinstance(entry, dict):
            bpc = builds.bpc
            try:
                bpc.validate(name, entry.get("url") or "", token=token, timeout=builds.HEALTH_TIMEOUT + 2)
            except bpc.BuildPluginError as e:
                return (400 if e.status in (401, 403) or e.code == "unauthorized" else 502), e.message
            return None
        pc = _plugin_client()
        try:
            pc.PluginClient(name, entry, token=token, timeout=5).devices(timeout=5)
        except pc.PluginError as e:
            if e.status in (401, 403):
                return 400, f"plugin {name} rejected the token (GET /devices: {e.status})"
            return 502, e.message
        return None

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        params = parse_qs(parsed.query)

        if has_path_traversal(parsed.path):
            self.send_json_status(400, {"error": "invalid path"})
            return
        if self._redirect_html_page(parsed):
            return
        if not self._authorize("GET"):
            return

        # For readiness checks: open to anyone, so it says nothing but that it's up.
        if path == "/health":
            self.send_json({"ok": True, "service": SERVICE_NAME, "api_version": API_VERSION})
            return
        if path == "/api/status":
            self.send_json(self.get_system_status())
            return

        # Serve HTML pages
        if path == "/" or path == "":
            self.serve_page("index.html")
        elif path == "/dashboard":
            self.serve_page("index.html")
        elif path == "/test":
            self.serve_page("test.html")
        elif path == "/test-b":
            self.serve_page("test.html")
        elif path == "/logs":
            self.serve_page("logs.html")
        elif path == "/player":
            self.serve_page("player.html")
        elif path == "/device-config":
            # Retired page: the Device Config options now live in their own
            # section on the Plugins page. Old bookmarks redirect, not 404.
            self.send_response(302)
            self.send_header("Location", "/plugins")
            self.end_headers()
        elif path == "/configuration":
            # Old Device Config URL; the section now lives on /plugins.
            self.send_response(302)
            self.send_header("Location", "/plugins")
            self.end_headers()
        elif path == "/config":
            # Configuration: Build & Test + Test Variables. The old single Settings
            # page was split into one page per settings section.
            self.serve_page("config.html")
        elif path == "/appearance":
            # Retired: the Light Mode toggle now lives on the Configuration page.
            self.send_response(302)
            self.send_header("Location", "/config")
            self.end_headers()
        elif path == "/plugins":
            self.serve_page("plugins.html")
        elif path.startswith("/plugins/docs/"):
            # A plugin's documentation page, fetched from the plugin by the
            # viewer (the /plugins rows' Documentation link opens it).
            self.serve_plugin_docs(path[len("/plugins/docs/"):])
        elif path == "/models":
            # The model picker now lives inside the Device Plugins panel:
            # clicking the AI plugin row configures it there. Old bookmarks
            # redirect instead of 404.
            self.send_response(302)
            self.send_header("Location", "/plugins")
            self.end_headers()
        elif path == "/copilot":
            # GitHub Copilot is configured on the AI plugin now (its Configure
            # panel inside Device Plugins). Old bookmarks redirect.
            self.send_response(302)
            self.send_header("Location", "/plugins")
            self.end_headers()
        elif path == "/run-status":
            self.serve_page("run-status.html")
        elif path == "/settings":
            # Retired: the settings sections are one page each (see NAV_SETTINGS_LINKS).
            self.send_response(302)
            self.send_header("Location", "/config")
            self.end_headers()
        elif path == "/build":
            # Builds start through the project's build plugin.
            self.serve_page("build.html")
        elif path == "/login":
            # Public. Already signed in: straight on to the app.
            if self.auth_user:
                self.send_response(302)
                self.send_header("Location", "/")
                self.end_headers()
            else:
                self.serve_page("login.html")
        elif path == "/users":
            # Settings → Users: admins only.
            if self.auth_user.get("role") != "admin":
                self.send_text_status(403, "Only an admin can manage users.\n")
            else:
                self.serve_page("users.html")
        elif path == "/api/users":
            if self._admin_required():
                self.send_json({"users": auth.list_users()})
        elif path == "/api/config/ci-token":
            if self._admin_required():
                self.send_json(auth.ci_token_info())
        elif path == "/api/config/api-token":
            if self._admin_required():
                self.send_json(auth.api_token_info())
        elif path == "/api/config/service-tokens":
            if self._admin_required():
                self.send_json(self.service_tokens_view())
        elif path == "/ci/submit.py":
            # The upload script build plugins run (curl ... && python3 ... --no-wait).
            self.send_file_bytes(SUBMIT_SCRIPT.read_bytes(), "text/x-python; charset=utf-8")

        # API endpoints
        elif path.startswith(run_requests.ROUTE + "/"):
            self.serve_test_run(path[len(run_requests.ROUTE) + 1:])
        elif path.startswith("/api/runs/") and path.endswith("/result"):
            run = path[len("/api/runs/"):-len("/result")]
            if not RUN_ID_PATTERN.match(run) or not (TEST_DIR / run).is_dir():
                self.send_json_status(404, {"error": "run not found"})
                return
            host = self.headers.get("Host", "")
            self.send_json({"run": run, "url": f"http://{host}/test?run={run[len('run_'):]}",
                            **get_run_result(run)})
        elif path.startswith("/api/runs/") and path.endswith("/downloads"):
            # test.html Download menu: snapshot candidates + the run's apps.
            run = path[len("/api/runs/"):-len("/downloads")]
            if not RUN_ID_PATTERN.match(run) or not (TEST_DIR / run).is_dir():
                self.send_json_status(404, {"error": "run not found"})
                return
            self.send_json(get_run_downloads(run))
        elif RUN_APP_ROUTE_RE.match(path):
            # The .apk / .ipa a run was started with (kept in Run/run_N/apps/).
            run, platform = RUN_APP_ROUTE_RE.match(path).groups()
            app_file = run_app_file(run, platform)
            if app_file is None:
                self.send_json_status(404, {"error": "this run has no saved app for that platform"})
                return
            self.send_file_stream(app_file, "application/octet-stream",
                                  _run_app_download_name(run, platform, app_file))
        elif path.startswith("/api/runs/") and path.endswith("/snapshots.zip"):
            run = path[len("/api/runs/"):-len("/snapshots.zip")]
            if not RUN_ID_PATTERN.match(run) or not (TEST_DIR / run).is_dir():
                self.send_json_status(404, {"error": "run not found"})
                return
            body, count = build_snapshot_bundle(run)
            if params.get("count"):
                self.send_json({"count": count})
                return
            if not body:
                self.send_json_status(404, {"error": "this run has no new or changed snapshots"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{run}-snapshots.zip"')
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Snapshot-Count", str(count))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/runs":
            sort = params.get("sort", ["newest"])[0]
            project = params.get("project", [""])[0]
            self.send_json(get_runs(sort, project))
        elif path == "/api/projects":
            self.send_json(list_projects())
        elif path.startswith("/api/run/"):
            run = path[len("/api/run/"):]
            device_id = params.get("device", [None])[0]
            self.send_json(get_run_files(run, device_id))
        elif path.startswith("/api/test/"):
            parts = path[len("/api/test/"):].split("/", 1)
            if len(parts) == 2 and sec.valid_run_id(parts[0]) and sec.valid_test_name(parts[1]):
                run, test = parts
                device_id = params.get("device", [None])[0]
                self.send_json(get_test_data(run, test, device_id))
            else:
                self.send_json_status(404, {"error": "unknown run or test"})
        elif path.startswith("/api/metadata/"):
            run = path[len("/api/metadata/"):]
            device_id = params.get("device", [None])[0]
            metadata = get_run_metadata(run, device_id)
            if isinstance(metadata, dict) and isinstance(metadata.get("device"), dict):
                device = metadata["device"]
                device["display_name"] = _friendly_device_name(device)
            self.send_json(metadata)
        elif path.startswith("/api/device-summary/"):
            run = path[len("/api/device-summary/"):]
            self.send_json(get_device_summary(run))
        elif path.startswith("/api/cases/"):
            run = path[len("/api/cases/"):]
            self.send_json(get_case_summary(run))
        elif path.startswith("/api/test-devices/"):
            parts = path[len("/api/test-devices/"):].split("/", 1)
            if len(parts) == 2 and sec.valid_run_id(parts[0]) and sec.valid_test_name(parts[1]):
                run, test = parts
                self.send_json(get_test_device_videos(run, test))
            else:
                self.send_json_status(404, {"error": "unknown run or test"})
        elif path.startswith("/api/stream-device/"):
            run = path[len("/api/stream-device/"):]
            device_id = params.get("device", [None])[0]
            self.send_json(get_run_stream_device(run, device_id))
        elif path.startswith("/api/summary/"):
            run = path[len("/api/summary/"):]
            device_id = params.get("device", [None])[0]
            summary = get_run_summary(run, device_id)
            if summary:
                self.send_text(summary)
            else:
                self.send_json({})
        elif path.startswith("/api/stats/"):
            run = path[len("/api/stats/"):]
            device_id = params.get("device", [None])[0]
            metadata = get_run_metadata(run, device_id) or {}
            if metadata:
                passed = metadata.get("passed", 0)
                failed = metadata.get("failed", 0)
                total = metadata.get("total", 0)
            else:
                summary = get_run_summary(run, device_id)
                passed, failed, total = parse_summary_stats(summary)
            self.send_json({"passed": passed, "failed": failed, "total": total})
        elif path.startswith("/api/press-events/"):
            run = path[len("/api/press-events/"):]
            if not RUN_ID_PATTERN.match(run):
                self.send_json_status(400, {"error": "invalid run name"})
                return
            with _PRESS_LOCK:
                _press_prune_locked()
                events = list(_PRESS_EVENTS.get(run, []))
            self.send_json({"run": run, "events": events})
        elif path.startswith("/api/frame/"):
            # /api/frame/<id> — one fresh screenshot from the controller.
            device_id = unquote(path[len("/api/frame/"):])
            if not DEVICE_ID_RE.fullmatch(device_id):
                self.send_json_status(400, {"error": "invalid device id"})
                return
            png, err = fetch_device_frame(device_id)
            if png is None:
                self.send_json_status(502, {"error": err or "screenshot failed"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(png)))
            self.end_headers()
            self.wfile.write(png)
        elif path == "/api/record/plugins":
            # Devices page → Record test: the AI plugins to record with.
            self.send_json(record_ai_plugins())
        elif path == "/api/record/projects":
            # Record test → Open PR: projects whose build plugin can write tests.
            self._build_call(lambda: _builds().record_projects())
        elif path.startswith("/api/device-screen/"):
            # /api/device-screen/<id> — {width, height, scale} in device pixels,
            # so stream.html maps clicks right even on a downscaled stream.
            device_id = unquote(path[len("/api/device-screen/"):])
            if not DEVICE_ID_RE.fullmatch(device_id):
                self.send_json_status(400, {"error": "invalid device id"})
                return
            screen, err = fetch_device_screen(device_id)
            if screen is None:
                self.send_json_status(502, {"error": err})
                return
            self.send_json(screen)
        elif path.startswith("/api/pending/"):
            run = path[len("/api/pending/"):]
            device_id = params.get("device", [None])[0]
            self.send_json(get_pending_payload(run, device_id))
        elif path.startswith("/api/run-events/"):
            run = path[len("/api/run-events/"):]
            if not RUN_ID_PATTERN.match(run) or not (TEST_DIR / run).is_dir():
                self.send_json_status(404, {"error": "unknown run"})
                return
            self.stream_run_events(run, params.get("device", [None])[0])
        elif path.startswith("/api/logs/"):
            run = path[len("/api/logs/"):]
            device_id = params.get("device", [None])[0]
            run_dir = get_device_run_dir(run, device_id)
            log_file = run_dir / "console.log" if run_dir else None
            if log_file and log_file.exists():
                self.send_text(log_file.read_text())
            else:
                self.send_json({"error": "No console log found for this run"})

        # Device name configuration
        elif path == "/api/config/devices":
            self.send_json(self.get_device_names())

        # Controller Plugin: the Mobile Controller's registration
        elif path == "/api/config/controller":
            self.send_json(controller_plugin_state())

        # Static files (run outputs)
        elif path.startswith("/static/"):
            self.serve_run_file(path)

        # Self-hosted web fonts for the shared theme (fonts/*.woff2).
        # do_GET strips the trailing slash, so a bare "/fonts/" arrives as "/fonts".
        elif path == "/fonts" or path.startswith("/fonts/"):
            self.serve_font(path[len("/fonts/"):])

        # Serve converted video (for web compatibility)
        elif path.startswith("/convert-video/"):
            self.serve_converted_video(path)

        # Theme endpoint — public: the index/build pages read the saved theme
        elif path == "/api/theme":
            self.send_json(theme_info(saved_theme()))

        # Config endpoint
        elif path == "/api/config":
            self.send_json(public_config(load_config()))

        # Dashboard endpoint
        elif path == "/api/dashboard":
            period = params.get("period", ["days"])[0]
            rng = params.get("range", [None])[0]
            project = params.get("project", [""])[0]
            self.send_json(get_dashboard_data(period, rng, project))

        # Live stream — proxied from the Mobile Controller
        elif path == "/stream":
            self.serve_page("stream.html")
        elif path.startswith("/stream/"):
            self.proxy_device_stream(unquote(path[len("/stream/"):]))

        elif path == "/devices":
            self.send_json(list_devices_for_ui())
        elif path == "/api/devices/events":
            self.stream_device_events()
        elif path == "/api/config/visual-model":
            self.send_json(self.get_visual_model_config())
        elif path == "/api/visual-model/plugin":
            self.send_json(visual_plugin_info())

        # Build & Test: build plugin settings, projects and builds
        elif path == "/api/config/build":
            self._build_call(lambda: _builds().settings_with_checks())
        elif path == "/api/config/build/branches":
            # Branch picker in the Settings project table; the repo may not
            # be saved yet.
            repo, plugin = params.get("repo", [""])[0], params.get("plugin", [""])[0]
            self._build_call(lambda: _builds().settings_branches(repo, plugin))
        elif path == "/api/config/build/template":
            self.serve_build_template(params.get("plugin", [""])[0], params.get("platform", [""])[0])
        elif path.startswith("/api/config/build/plugins/") and path.endswith("/config"):
            name = unquote(path[len("/api/config/build/plugins/"):-len("/config")])
            self._build_call(lambda: _builds().plugin_config(name))
        elif path.startswith("/api/config/plugins/") and path.endswith("/device-config"):
            # A device_config plugin's Configure panel: the plugin's GET /config.
            if self._admin_required():
                self.handle_device_config_get(
                    unquote(path[len("/api/config/plugins/"):-len("/device-config")]))
        elif path.startswith("/api/config/plugins/") and "/device-job/" in path:
            # Poll a board operation the panel started (plugin GET /jobs/<id>?wait=20).
            row, _, job_id = path[len("/api/config/plugins/"):].partition("/device-job/")
            if self._admin_required():
                self.handle_device_job_get(unquote(row), unquote(job_id))
        # Deprecated aliases of the built-in Gitea client's settings routes.
        elif path == "/api/config/gitea":
            self._build_call(lambda: legacy_gitea_settings(_builds().settings_with_checks()))
        elif path == "/api/config/gitea/branches":
            repo = params.get("repo", [""])[0]
            self._build_call(lambda: _builds().settings_branches(
                repo, legacy_gitea_plugin(_builds().load_config(), repo)))
        elif path == "/api/builds":
            self._build_call(lambda: {"builds": _builds().list_builds(get_run_result)})
        elif path == "/api/builds/repos":
            cfg = _builds().load_config()
            self.send_json({"configured": bool(cfg["projects"]),
                            "repos": [p["repo"] for p in cfg["projects"]],
                            "projects": [dict(p) for p in cfg["projects"]]})
        elif path == "/api/builds/branches":
            repo = params.get("repo", [""])[0]
            self._build_call(lambda: _builds().list_branches(repo))
        elif path == "/api/builds/cases":
            repo, ref = params.get("repo", [""])[0], params.get("ref", [""])[0]
            self._build_call(lambda: with_device_requirements(_builds().list_cases(repo, ref)))
        elif path == "/api/builds/workflow-template":
            # Deprecated: the build plugins serve per-platform build scripts now.
            cfg = _builds().load_config()
            repo = params.get("repo", [""])[0]
            plugin = params.get("plugin", [""])[0] or legacy_gitea_plugin(cfg, repo)
            platform = params.get("platform", [""])[0] or "android"
            self.send_response(302)
            self.send_header("Location", "/api/config/build/template?plugin=" + quote(plugin, safe="") +
                             "&platform=" + quote(platform, safe=""))
            self.end_headers()
        elif path.startswith("/api/builds/") and path.endswith("/log"):
            self.serve_build_log(path[len("/api/builds/"):-len("/log")], params.get("offset", ["0"])[0])
        elif path.startswith("/api/builds/"):
            build_id = path[len("/api/builds/"):]
            self._build_call(lambda: _builds().refresh_build(
                _builds().load_build(build_id), get_run_result, force=True))

        # Llama-server loaded model info
        elif path == "/api/llama-loaded-model":
            self.send_json(self.get_llama_loaded_model())

        # Run status — active runs + queued tests
        elif path == "/api/run-status":
            self.send_json(self.get_run_status())

        # Active device plugins for the Settings page: same source as PLUGIN steps.
        elif path == "/api/plugins":
            self.send_json(plugins_overview())

        # Who is signed in, plus the viewer flags for the nav. Public (the
        # login page asks it too).
        elif path == "/api/auth/status":
            user = self.auth_user
            status = {
                "signed_in": bool(user),
                "username": user["username"] if user else "",
                "role": user["role"] if user else "",
                # Admins see a warning banner while their password is still
                # the seeded default (admin/admin).
                "default_password": bool(user and user["role"] == "admin"
                                         and user["default_password"]),
                # True when MT_NATIVE_BACK is set: the frontend shows an
                # in-page back button instead of relying on browser chrome.
                "native_back": _native_back(),
                # True when MT_DISABLE_WEB_RUNS is set: the nav hides
                # "Build & Test".
                "web_runs_disabled": _web_runs_disabled(),
            }
            if user:
                # Every page asks for this: re-send the cookie so the
                # browser's 400-day cap keeps moving and the login never ends.
                self._send_json_with_cookie(
                    _session_cookie(self._cookie_name(), self._session_token()), status)
            else:
                self.send_json(status)

    def add_cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self):
        self.send_response(204)
        self.add_cors_headers()
        self.end_headers()

    def _redirect_html_page(self, parsed):
        """Page URLs have no extension (/test, /stream, /config, ...). An old
        /<page>.html link or bookmark gets a 301 to the clean URL, query kept
        (/test.html?run=12 -> /test?run=12, /index.html -> /). Runs before the
        login gate: the redirect says nothing a page URL doesn't."""
        m = HTML_PAGE_RE.match(parsed.path)
        if not m:
            return False
        name = m.group(1)
        target = "/" if name == "index" else "/" + name
        if parsed.query:
            target += "?" + parsed.query
        self.send_response(301)
        self.send_header("Location", target)
        self.send_header("Content-Length", "0")
        self.end_headers()
        return True

    def do_HEAD(self):
        parsed = urlparse(self.path)
        if self._redirect_html_page(parsed):
            return
        if not self._authorize("HEAD"):
            return
        path = parsed.path.rstrip("/")
        if path == "/" or path == "":
            self._head_page("index.html")
        elif path == "/stream":
            self._head_page("stream.html")
        else:
            self._head_page("index.html")

    def do_DELETE(self):
        """DELETE routes, behind the same login + same-origin write gate as POST."""
        if not self._authorize("DELETE"):
            return
        parsed = urlparse(self.path)
        if has_path_traversal(parsed.path):
            self.send_json_status(400, {"error": "invalid path"})
            return
        try:
            length = sec.body_length(self.headers, sec.MAX_JSON_BODY_BYTES)
        except sec.BodyError as e:
            self.close_connection = True
            self.send_json_status(e.status, {"error": e.message})
            return
        if length:
            self.rfile.read(length)  # unused; read so keep-alive stays in step
        path = parsed.path.rstrip("/")
        self.send_json_status(404, {"error": "not found"})

    def _head_page(self, filename):
        filepath = PAGE_DIR / filename
        if filepath.exists():
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(filepath.stat().st_size))
            self.add_cors_headers()
            self.end_headers()
        else:
            self.send_error(404)

    def serve_page(self, filename):
        filepath = PAGE_DIR / filename
        if filepath.exists():
            content_type = "text/html"
            body = filepath.read_text()
            body = body.replace("{{CSS}}", SHARED_CSS + THEMES_CSS)
            body = body.replace("{{SETTINGS_CSS}}", SETTINGS_CSS)
            body = body.replace("{{JS}}", SHARED_JS)
            # Apply the saved theme before first paint: the server knows the
            # theme, so a light-mode page never flashes dark on page switches —
            # no dependence on this browser's localStorage.
            theme = saved_theme()
            if theme != "dark":
                body = body.replace('<html lang="en">',
                                    f'<html lang="en" data-theme="{theme}">', 1)
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.add_cors_headers()
            self.end_headers()
            self.wfile.write(body.encode())
        else:
            self.send_error(404)

    def serve_plugin_docs(self, name):
        """GET /plugins/docs/<name>: the plugin's GET /docs page, proxied with
        its saved token and served under a sandbox CSP (PLUGIN_DOCS_CSP), so
        nothing in it can run on the viewer's origin. Unknown name or no
        documentation → 404 page; fetch failure → 502 page."""
        try:
            body = fetch_plugin_docs(name)
        except PluginDocsError as e:
            self.send_plugin_docs_error(name, e.status, e.message)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", PLUGIN_DOCS_CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_plugin_docs_error(self, name, status, message):
        """Small self-contained HTML page for a docs failure, everything escaped."""
        import html as _html
        shown = name if PLUGIN_DOCS_NAME_RE.fullmatch(name or "") else "this plugin"
        if status == 404:
            title = "No documentation"
            text = message
        else:
            title = "Documentation unavailable"
            text = f"Couldn't load the documentation for {shown}: {message}"
        page = ("<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
                f"<title>{_html.escape(title)}</title><style>body{{font-family:sans-serif;"
                "max-width:640px;margin:40px auto;padding:0 16px;line-height:1.5}</style>"
                f"</head><body><h1>{_html.escape(title)}</h1><p>{_html.escape(text)}</p>"
                "<p><a href=\"/plugins\">Back to Plugins</a></p></body></html>").encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        # Its own CSP without `sandbox`: the page is the viewer's own (no
        # plugin bytes), and its Back link must keep the session cookie.
        self.send_header("Content-Security-Policy", PLUGIN_DOCS_ERROR_CSP)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(page)

    def serve_font(self, name):
        """GET /fonts/<name>.woff2 — one of the woff2 files in fonts/.

        Only a bare file name present in fonts/ is served, so the route can't
        reach anything else on disk. Fonts never change between deploys
        without a file rename, so browsers may cache them for a day.
        """
        if not re.fullmatch(r"[A-Za-z0-9_-]+\.woff2", name):
            self.send_error(404)
            return
        try:
            filepath = sec.safe_join(FONT_DIR, name)
        except sec.UnsafePath:
            self.send_error(404)
            return
        if not filepath.is_file():
            self.send_error(404)
            return
        data = filepath.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "font/woff2")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.add_cors_headers()
        self.end_headers()
        self.wfile.write(data)

    def serve_run_file(self, rel_path):
        parts = [p for p in rel_path.split("/") if p]  # remove empty strings
        if not parts or parts[0] != "static":
            self.send_error(404)
            return

        # /static/<run>/<rest_of_path>: only inside a run_N directory.
        if len(parts) < 3 or not sec.valid_run_id(parts[1]):
            self.send_error(404)
            return
        try:
            filepath = sec.safe_join(TEST_DIR / parts[1], *parts[2:])
        except sec.UnsafePath:
            self.send_error(404)
            return

        if not filepath.is_file():
            self.send_error(404)
            return

        ext = filepath.suffix.lower()
        content_type = {
            ".mp4": "video/mp4",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".json": "application/json",
            ".txt": "text/plain",
        }.get(ext)

        if not content_type:
            try:
                with open(filepath, "rb") as f:
                    header = f.read(8)
                if header[:8] == b"\x89PNG\r\n\x1a\n":
                    content_type = "image/png"
                elif header[:6] in (b"\xff\xd8\xff",):
                    content_type = "image/jpeg"
            except Exception:
                pass
            if not content_type:
                content_type = "application/octet-stream"

        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", filepath.stat().st_size)
        self.send_header("Accept-Ranges", "bytes")
        self.add_cors_headers()
        self.end_headers()
        with open(filepath, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def serve_converted_video(self, rel_path):
        """Convert Android MP4 to WebM for better Firefox compatibility."""
        import subprocess
        import hashlib
        import time
        
        parts = [p for p in rel_path.split("/") if p]
        if not parts or parts[0] != "convert-video":
            self.send_error(404)
            return

        # /convert-video/<run>/<video_filename>
        if len(parts) < 3 or not sec.valid_run_id(parts[1]):
            self.send_error(404)
            return
        try:
            video_path = sec.safe_join(TEST_DIR / parts[1], *parts[2:])
        except sec.UnsafePath:
            self.send_error(404)
            return


        if not video_path.is_file():
            self.send_error(404)
            return

        # Always convert to WebM (VP9 + Opus) for web compatibility
        cache_dir = TEST_DIR / ".cache"
        cache_dir.mkdir(exist_ok=True)
        
        # Create cache key
        stat = video_path.stat()
        cache_key = hashlib.md5(f"{video_path}{stat.st_mtime}{stat.st_size}".encode(),
                                usedforsecurity=False).hexdigest()
        cache_file = cache_dir / f"{cache_key}.webm"

        if not cache_file.exists() or os.path.getsize(cache_file) < 1000:
            # Full conversion to WebM, into a temp file renamed in only once
            # ffmpeg succeeded: a failed, timed-out or concurrent conversion
            # never leaves a partial file that later requests would serve.
            part_file = cache_dir / f"{cache_key}.{uuid.uuid4().hex[:8]}.part"
            # argv list, no shell; video_path is an absolute path under Run/.
            try:
                proc = subprocess.run(  # nosec B603,B607
                    ['ffmpeg', '-nostdin', '-y', '-i', str(video_path),
                     '-c:v', 'libvpx-vp9', '-b:v', '150k', '-minrate', '50k', '-maxrate', '250k',
                     '-pix_fmt', 'yuv420p', '-c:a', 'libopus',
                     '-f', 'webm', str(part_file)],
                    capture_output=True, text=True, timeout=300
                )
                error = proc.stderr[:200] if proc.returncode != 0 else None
            except (OSError, subprocess.TimeoutExpired) as e:
                error = str(e)[:200]
            if error is None:
                os.replace(part_file, cache_file)
            else:
                part_file.unlink(missing_ok=True)
                print(f"CONVERT ERROR: {error}", file=sys.stderr, flush=True)
                self.send_error(500)
                return

        # Serve converted WebM
        self.send_response(200)
        self.send_header("Content-Type", "video/webm")
        self.send_header("Content-Length", cache_file.stat().st_size)
        self.send_header("Accept-Ranges", "bytes")
        self.add_cors_headers()
        self.end_headers()
        with open(cache_file, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)


    def get_device_names(self):
        """Return current device name mappings."""
        return load_device_names()

    def save_device_names_from_request(self):
        """Handle POST to /api/config/devices — body: {device id: name}, every
        name a string (DEVICE_NAME_MAX characters at most)."""
        body = self._body()
        try:
            data = json.loads(body)
            if not isinstance(data, dict):
                self.send_json_status(400, {"error": "Expected a JSON object"})
                return
            for key, name in data.items():
                if not key or len(key) > 128 or not isinstance(name, str) \
                        or len(name) > DEVICE_NAME_MAX:
                    self.send_json_status(400, {"error": f"the name of {key[:64]!r} must be a "
                                                         f"string of at most {DEVICE_NAME_MAX} "
                                                         "characters"})
                    return
            save_device_names(data)
            self.send_json(data)
        except Exception:
            self.send_error(400)

    def stream_device_events(self):
        """Relay the controller's device list changes to a page as server-sent events."""
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        last = None
        try:
            for payload in controller_device_events():
                body = None if payload is None else json.dumps(device_event_for_ui(payload))
                if body is None or body == last:
                    self.wfile.write(b": keepalive\n\n")
                else:
                    self.wfile.write(f"event: devices\ndata: {body}\n\n".encode())
                    last = body
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # page closed

    def stream_run_events(self, run, device_id):
        """Push a run's state to test.html as server-sent events, instead of
        the page polling /api/pending. A `run` event carries the selected
        device's /api/pending body; one is sent on connect and again whenever
        any device's files for the run change. Otherwise a keepalive comment
        goes out every RUN_EVENTS_KEEPALIVE_SECS, which is also how a closed
        page is noticed."""
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        last_sig = None
        last_write = 0.0
        try:
            while True:
                sig = run_state_signature(run)
                now = time.monotonic()
                if sig != last_sig:
                    body = json.dumps({"pending": get_pending_payload(run, device_id)})
                    self.wfile.write(f"event: run\ndata: {body}\n\n".encode())
                    self.wfile.flush()
                    last_sig, last_write = sig, now
                elif now - last_write >= RUN_EVENTS_KEEPALIVE_SECS:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_write = now
                time.sleep(RUN_EVENTS_CHECK_SECS)
        except (BrokenPipeError, ConnectionResetError):
            pass  # page closed

    def proxy_device_stream(self, device_id):
        """Proxy /stream/<id> to the controller's per-device MJPEG stream."""
        import urllib.request

        base = _controller_url()
        if not base or not DEVICE_ID_RE.fullmatch(device_id):
            self.send_error(502 if not base else 400, "Stream unavailable")
            return
        headers_sent = False
        try:
            req = urllib.request.Request(
                sec.check_http_url(f"{base}/devices/{quote(device_id, safe=':')}/stream"),
                headers=_controller_headers())
            with urllib.request.urlopen(req, timeout=15) as upstream:  # nosec B310
                self.send_response(200)
                self.send_header("Content-Type", upstream.headers.get("Content-Type", "multipart/x-mixed-replace"))
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                headers_sent = True
                while True:
                    chunk = upstream.read1(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # viewer closed the page
        except Exception as e:
            print(f"Device stream proxy error for {device_id}: {e}", file=sys.stderr, flush=True)
            if not headers_sent:
                self.send_error(502, "Stream proxy failed")

    def do_POST(self):
        if not self._authorize("POST"):
            return
        parsed = urlparse(self.path)
        self._mt_body = None
        if has_path_traversal(parsed.path):
            self.send_json_status(400, {"error": "invalid path"})
            return
        # Size check before anything is read: uploads have their own cap
        # (MT_MAX_UPLOAD_MB), every other POST is a small JSON body.
        upload = parsed.path in ("/api/run-test", "/api/apps")
        limit = sec.max_upload_bytes() if upload else sec.MAX_JSON_BODY_BYTES
        try:
            self._mt_body_length = sec.body_length(self.headers, limit)
        except sec.BodyError as e:
            self.close_connection = True  # the unread body must not be parsed as a request
            self.send_json_status(e.status, {"error": e.message})
            return
        if parsed.path == "/api/theme":
            self.update_theme()
        elif parsed.path == "/api/login":
            self.handle_login()
        elif parsed.path == "/api/logout":
            self.handle_logout()
        elif parsed.path == "/api/account/password":
            self.handle_change_password()
        elif parsed.path == "/api/users":
            if self._admin_required():
                self.handle_users()
        elif parsed.path == "/api/config/ci-token":
            if self._admin_required():
                self.handle_ci_token()
        elif parsed.path == "/api/config/api-token":
            if self._admin_required():
                self.handle_api_token()
        elif parsed.path == "/api/config/service-tokens":
            if self._admin_required():
                self.handle_service_tokens()
        # /api/config merges keys into Run/config.json, except the ones a
        # dedicated route owns (CONFIG_ROUTE_OWNED_KEYS: tokens and the
        # addresses tokens are sent to).
        elif parsed.path == "/api/config":
            self.update_config()
        elif parsed.path == "/api/config/devices":
            self.save_device_names_from_request()
        elif parsed.path == "/api/config/controller":
            # Settings → Plugins → Controller Plugin: add/edit/remove the
            # Mobile Controller's address (config.json controller_url).
            self.handle_controller_config()
        elif parsed.path == "/api/config/plugins":
            # Settings → Device Plugins: add/remove/edit device-plugin
            # registrations (config.json `plugins`).
            self.handle_plugin_config()
        elif parsed.path.startswith("/api/config/plugins/") and parsed.path.endswith("/device-config"):
            # Read only: the device config is saved by Build & Flash
            # (POST .../device-job), there is nothing to POST here.
            self._body()  # drain it, so keep-alive stays in step
            self.send_response(405)
            self.send_header("Allow", "GET")
            self.send_header("Content-Type", "application/json")
            self.add_cors_headers()
            self.end_headers()
            self.wfile.write(json.dumps({
                "error": "device-config is read only; Build & Flash saves (POST .../device-job)",
                "code": "method_not_allowed"}).encode())
        elif parsed.path.startswith("/api/config/plugins/") and parsed.path.endswith("/device-job"):
            # A device_config plugin's Configure panel: Build & Flash
            # (the plugin's POST /jobs, action flash only).
            rest = parsed.path[len("/api/config/plugins/"):]
            if self._admin_required():
                self.handle_device_job_post(unquote(rest[:-len("/device-job")]))
        elif parsed.path.startswith("/api/config/plugins/") and parsed.path.endswith("/config"):
            # A device plugin's Configure panel (Name section): rename.
            if self._admin_required():
                self.handle_device_plugin_config(
                    unquote(parsed.path[len("/api/config/plugins/"):-len("/config")]))
        elif parsed.path == "/api/config/visual-model":
            self.save_visual_model_config()
        elif parsed.path == "/api/visual-model/models":
            self.handle_local_models()
        elif parsed.path == "/api/visual-model/plugin/copilot/device/start":
            # GitHub Copilot sign-in lives on the AI plugin; the viewer only relays.
            self._ai_plugin_call(lambda pc, c: pc.ai_copilot_device_start(c))
        elif parsed.path == "/api/visual-model/plugin/copilot/device/poll":
            self._ai_plugin_call(lambda pc, c: pc.ai_copilot_device_poll(c))
        elif parsed.path == "/api/visual-model/plugin/copilot/remove":
            self._ai_plugin_call(lambda pc, c: {"copilot": pc.ai_copilot_remove(c)})
        elif parsed.path == "/api/visual-model/test":
            # Spends model calls with the saved API key.
            self.test_visual_model()
        elif parsed.path == "/api/run-test":
            self.handle_run_test()
        elif parsed.path == "/api/runs/delete":
            self.handle_delete_runs()
        elif parsed.path == "/api/press-event":
            self.handle_press_event()
        elif parsed.path.startswith("/api/device-action/"):
            # stream.html remote control: tap/swipe/long-press/text/home/back/recents/swipe-back.
            self.handle_device_action(unquote(parsed.path[len("/api/device-action/"):]))
        elif parsed.path.startswith("/api/record/"):
            # Devices page → Record test: start, check, stop, Open PR.
            self.handle_record_post(parsed.path)
        elif parsed.path == "/api/apps":
            # Devices page → Apps: raw .apk/.ipa upload, streamed to disk.
            self.handle_app_upload(parse_qs(parsed.query))
        elif parsed.path.startswith("/api/apps/") and parsed.path.endswith("/install"):
            entry_id = parsed.path[len("/api/apps/"):-len("/install")]
            data = self._read_json_body()
            if data is not None:
                self.send_json_status(*install_app_entry(entry_id, data))
        elif parsed.path == "/api/config/build":
            self.handle_build_projects()
        elif parsed.path.startswith("/api/config/build/plugins/") and parsed.path.endswith("/config"):
            name = unquote(parsed.path[len("/api/config/build/plugins/"):-len("/config")])
            data = self._read_json_body()
            if data is not None:
                self._build_call(lambda: _builds().save_plugin_config(name, data))
        # Deprecated aliases of the built-in Gitea client's settings routes.
        elif parsed.path == "/api/config/gitea":
            self.handle_legacy_gitea_settings()
        elif parsed.path == "/api/config/gitea/remove-token":
            self._build_call(lambda: _builds().save_plugin_config(
                legacy_gitea_plugin(_builds().load_config()), {"token": None}))
        elif parsed.path == "/api/builds":
            self.handle_start_build()
        elif parsed.path == run_requests.ROUTE:
            self.handle_test_run_request()
        elif parsed.path.startswith("/api/builds/") and parsed.path.endswith("/cancel"):
            build_id = parsed.path[len("/api/builds/"):-len("/cancel")]
            self._build_call(lambda: _builds().cancel_build(build_id, get_run_result))
        else:
            self.send_error(404)

    def handle_device_action(self, device_id):
        """POST /api/device-action/<id> {action, ...}: one remote-control input
        relayed to the controller's POST /devices/<id>/actions (see
        validate_device_action for what passes). Any signed-in user; the
        session + same-origin check is the shared _authorize gate."""
        if not DEVICE_ID_RE.fullmatch(device_id):
            self.send_json_status(400, {"error": "invalid device id"})
            return
        data = self._read_json_body()
        if data is None:
            return
        try:
            payload = validate_device_action(data)
        except ValueError as e:
            self.send_json_status(400, {"error": str(e)})
            return
        kind = payload["action"]
        user = (self.auth_user or {}).get("username")
        rec = recorder.active(user, device_id) if user else None
        if rec is None:
            status, body = post_device_action(device_id, payload)
            self.send_json_status(status, body)
            return
        # Record test: log it with the frame from before the action
        # (tap/text need it for the AI; the rest convert without one).
        # Only successful relays are kept.
        t_start = time.monotonic()
        try:
            recorder.ensure_room(rec)
        except recorder.RecorderError as e:
            self.send_json_status(e.status, e.body())
            return
        frame = None
        if kind in ("tap", "text", "long-press"):
            frame, _err = fetch_device_frame(device_id)
        status, body = post_device_action(device_id, payload)
        if status == 200:
            try:
                count = recorder.append(rec, kind, payload, t_start, time.monotonic(), frame)
                body = {**body, "recording": {"id": rec.id, "actions": count}}
            except recorder.RecorderError as e:
                body = {**body, "recording": {"id": rec.id, "error": e.message}}
        self.send_json_status(status, body)

    def handle_record_post(self, path):
        """POST /api/record/start, /api/record/<id>/check, /api/record/<id>/stop,
        /api/record/pr (Devices page → Record test). Signed-in users; the
        shared _authorize gate (session + same-origin) already ran."""
        user = (self.auth_user or {}).get("username")
        if not user:
            self.send_json_status(401, {"error": "sign in first"})
            return
        try:
            if path == "/api/record/start":
                data = self._read_json_body()
                if data is not None:
                    self.send_json(record_start(user, data))
            elif path == "/api/record/pr":
                data = self._read_json_body()
                if data is not None:
                    self._build_call(lambda: record_pr(user, data))
            elif path.endswith("/check"):
                self.send_json(record_check(user, path[len("/api/record/"):-len("/check")]))
            elif path.endswith("/stop"):
                self.send_json(record_stop(user, path[len("/api/record/"):-len("/stop")]))
            else:
                self.send_json_status(404, {"error": "not found"})
        except recorder.RecorderError as e:
            self.send_json_status(e.status, e.body())

    def handle_app_upload(self, params):
        """POST /api/apps?filename=<name>: the raw body (an .apk or .ipa) is
        staged for one install (store_app_upload) → {"app": meta}.
        Content-Length is required; the cap (MT_MAX_UPLOAD_MB) was checked
        in do_POST before anything was read."""
        if self.headers.get("Content-Length") is None:
            self.close_connection = True
            self.send_json_status(411, {"error": "Content-Length is required (send the file "
                                                 "as the raw request body)"})
            return
        if not self._mt_body_length:
            self.send_json_status(400, {"error": "the file is empty"})
            return
        filename = (params.get("filename") or [""])[0]
        try:
            meta = store_app_upload(self.rfile, self._mt_body_length, filename,
                                    (self.auth_user or {}).get("username"))
        except AppUploadError as e:
            self.close_connection = True  # the rest of the body may be unread
            self.send_json_status(e.status, {"error": e.message})
            return
        self._mt_body = b""  # consumed
        self.send_json({"app": meta})

    def _send_plugin_error(self, e):
        """A PluginError from the AI plugin, with the plugin's own code and message
        so the page can show them. A 400 from the plugin (e.g. Copilot picked
        while signed out) stays 400; everything else — including the plugin
        rejecting the pairing token — is 502, so it can't be mistaken for the
        viewer's own errors."""
        status = 400 if e.status == 400 or e.code in ("not_configured", "invalid_request",
                                                       "bad_request") else 502
        self.send_json_status(status, {"error": e.message, "code": e.code,
                                       "plugin": e.plugin, "plugin_status": e.status})

    def _ai_plugin_call(self, fn):
        """Send fn(plugin_client, AI plugin client)'s result as JSON."""
        pc = _plugin_client()
        try:
            _, client = ai_plugin_client()
            self.send_json(fn(pc, client))
        except pc.PluginError as e:
            self._send_plugin_error(e)

    def handle_local_models(self):
        """POST {endpoint, api_key?}: the models a local endpoint offers. The saved
        key is only sent to the saved endpoint, never to a URL typed on the page."""
        data = self._read_json_body()
        if data is None:
            return
        endpoint = (data.get("endpoint") or "").strip()
        cfg = load_config()
        if not endpoint:
            endpoint = (cfg.get("visual_endpoint") or os.environ.get("VISION_MODEL_API_URL") or "").strip()
        if urlparse(endpoint).scheme not in ("http", "https"):
            self.send_json_status(400, {"error": "Endpoint must be an http(s) URL"})
            return
        api_key = (data.get("api_key") or "").strip()
        if not api_key:
            saved_ep, saved_key, _ = vision_settings()
            if endpoint == saved_ep:
                api_key = saved_key
        self.send_json(list_local_models(endpoint, api_key))

    def _build_call(self, fn):
        """Send fn()'s result as JSON; BuildError becomes its status (default
        502) with {error, code?, ...} (a failed project save adds `checks`)."""
        try:
            self.send_json(fn())
        except builds.BuildError as e:
            body = {"error": str(e), **e.extra}
            if e.code:
                body["code"] = e.code
            self.send_json_status(e.status or 502, body)

    def _body(self):
        """The request body, read once (its length was checked in do_POST)."""
        if getattr(self, "_mt_body", None) is None:
            length = getattr(self, "_mt_body_length", None)
            if length is None:
                length = sec.body_length(self.headers, sec.MAX_JSON_BODY_BYTES)
            self._mt_body = self.rfile.read(length) if length else b""
        return self._mt_body

    def _read_json_body(self):
        try:
            data = json.loads(self._body() or b"{}")
        except (ValueError, TypeError):
            data = None
        if not isinstance(data, dict):
            self.send_json_status(400, {"error": "Invalid JSON"})
            return None
        return data

    def handle_build_projects(self):
        """POST /api/config/build {projects: [{repo, plugin, branch}]}: each
        project is checked with its build plugin first; nothing is stored if
        any check fails (400 {error, checks})."""
        data = self._read_json_body()
        if data is None:
            return
        self._build_call(lambda: _builds().save_projects(data))

    def serve_build_template(self, plugin, platform):
        """GET /api/config/build/template?plugin=&platform= — the plugin's
        example build script for that platform (its GET /template), as a
        download named after the script's path in the app repo."""
        try:
            text, filename = _builds().template(plugin, platform)
        except builds.BuildError as e:
            body = {"error": str(e), **e.extra}
            self.send_json_status(e.status or 502, body)
            return
        self.send_file_bytes(text.encode(), "text/plain; charset=utf-8", filename)

    def serve_build_log(self, build_id, offset):
        """GET /api/builds/<id>/log?offset= — the build plugin's log from byte
        offset (text/plain), with X-Log-Size (total size) and X-Log-Complete
        (1 once the build has finished), so build.html can tail it."""
        try:
            log = _builds().build_log(build_id, offset)
        except builds.BuildError as e:
            body = {"error": str(e), **e.extra}
            if e.code:
                body["code"] = e.code
            self.send_json_status(e.status or 502, body)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(log["text"])))
        self.send_header("X-Log-Size", str(log["size"]))
        self.send_header("X-Log-Complete", "1" if log["complete"] else "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(log["text"])

    def handle_legacy_gitea_settings(self):
        """Deprecated POST /api/config/gitea {url?, token?, repos, branches?}:
        url/token go to the alias plugin's /config (forge_kind gitea with a
        token), repos + branches become the projects (a repo keeps its
        plugin, new ones get the alias plugin)."""
        data = self._read_json_body()
        if data is None:
            return
        b = _builds()
        try:
            cfg = b.load_config()
            plugin = legacy_gitea_plugin(cfg)
            forge = {}
            if (data.get("token") or "").strip():
                forge["token"] = data["token"].strip()
                forge["forge_kind"] = "gitea"
            if (data.get("url") or "").strip():
                forge["forge_url"] = data["url"].strip()
            if forge:
                b.save_plugin_config(plugin, forge)
            if "repos" in data:
                repos = data["repos"]
                if isinstance(repos, str):
                    repos = re.split(r"[\s,]+", repos)
                picks = data.get("branches") if isinstance(data.get("branches"), dict) else None
                current = {p["repo"]: p for p in cfg["projects"]}
                projects = []
                for repo in repos or []:
                    repo = str(repo).strip().strip("/")
                    if not repo:
                        continue
                    old = current.get(repo, {})
                    branch = (picks or {}).get(repo, "") if picks is not None else old.get("branch", "")
                    projects.append({"repo": repo, "plugin": old.get("plugin") or plugin, "branch": branch})
                result = b.save_projects({"projects": projects})
            else:
                result = b.settings_with_checks()
        except builds.BuildError as e:
            body = {"error": str(e), **e.extra}
            if e.code:
                body["code"] = e.code
            self.send_json_status(e.status or 502, body)
            return
        self.send_json(legacy_gitea_settings(result))

    def handle_start_build(self):
        """Start a build: {repo, branch, platforms: [...], cases: [...],
        devices: [ids]}. devices (optional) are the ticked device ids, kept
        on the record and passed to the run as its devices."""
        data = self._read_json_body()
        if data is None:
            return
        user = (self.auth_user or {}).get("username", "")
        self._build_call(lambda: _builds().create_build(
            data.get("repo"), data.get("branch"), data.get("platforms"), data.get("cases"), user,
            devices=data.get("devices")))

    def _send_build_error(self, e):
        body = {"error": str(e), **e.extra}
        if e.code:
            body["code"] = e.code
        self.send_json_status(e.status or 502, body)

    def handle_test_run_request(self):
        """POST /api/v1/test-runs {repo, branch, platforms?, cases?, devices?}
        (API token or a session): check the project, branch, cases, build
        scripts and devices (run_requests.prepare), then start a Build & Test
        build. 202 with the run's state; any failed check is an error answer
        and nothing is recorded (see run_requests for the codes)."""
        data = self._read_json_body()
        if data is None:
            return
        try:
            plan = run_requests.prepare(data, get_controller_devices, load_device_names())
            user = (self.auth_user or {}).get("username") or "api"
            build = _builds().create_build(plan["repo"], plan["branch"], plan["platforms"], plan["cases"],
                                           user, devices=plan["devices"])
        except builds.BuildError as e:
            self._send_build_error(e)
            return
        body = {**run_requests.view(build, get_run_result, self.headers.get("Host", "")),
                "warnings": plan["warnings"]}
        if build.get("state") == "dispatch_failed":
            # The plugin refused the start after every check passed (or went
            # away): the build is recorded with the reason, like the form's.
            self.send_json_status(502, {**body, "code": "dispatch_failed",
                                        "error": build.get("error") or "the build plugin refused the build"})
            return
        self.send_json_status(202, body)

    def serve_test_run(self, build_id):
        """GET /api/v1/test-runs/<build id> (API token or a session): the
        build refreshed from its plugin, with each attached run's result."""
        try:
            build = _builds().refresh_build(_builds().load_build(build_id), get_run_result, force=True)
        except builds.BuildError as e:
            if e.status == 404:
                e.code = e.code or "not_found"
            self._send_build_error(e)
            return
        self.send_json(run_requests.view(build, get_run_result, self.headers.get("Host", "")))

    def _wait_for_new_run_dir(self, existing_names, timeout=15.0):
        """Poll TEST_DIR for a run_N directory that didn't exist before
        we launched run_on_device.py. Directory creation happens in the first
        fraction of a second of run_on_device.py's startup (well before APK
        install/test execution), so a short poll is sufficient."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            after = {d.name for d in TEST_DIR.iterdir() if d.is_dir()}
            new = sorted(n for n in (after - existing_names) if RUN_ID_PATTERN.match(n))
            if new:
                return new[-1]
            time.sleep(0.2)
        return None

    def handle_run_test(self):
        """Accept an uploaded APK + test files (INSTRUCTION.txt + .txt test
        cases) and launch mt-tests/scripts/run_on_device.py as a detached
        background subprocess against a wireless-ADB device."""
        try:
            fields, files = parse_multipart_form(self, max_body_bytes=sec.max_upload_bytes())
        except ValueError as e:
            self.send_json_status(400, {"error": str(e)})
            return

        # Runs come from a Build & Test build (the viewer's build, or CI
        # submitting for one), or from CI with the CI token and no
        # build_request (an app repo's own PR workflow). A manual upload of an
        # app is not accepted, and an unknown build_request is refused even
        # with the token.
        build_request = (fields.get("build_request") or "").strip()
        try:
            known_build = bool(build_request) and _builds().load_build(build_request)
        except builds.BuildError:
            known_build = False
        ci_without_build = not build_request and self.auth_via == "ci_token"
        if not known_build and not ci_without_build:
            self.send_json_status(400, {
                "error": "Runs start from Build & Test: send a build_request naming a build"})
            return
        if self.auth_via == "build_request" and not build_upload_allowed(known_build):
            # No session and no CI token: only a build the viewer started that
            # is still waiting for its upload may send one (the build-local
            # plugin uploads with its build's id, which only it and the
            # viewer know). Anything else needs the CI token.
            self.send_json_status(401, {
                "error": "Authentication required: send the CI token "
                         "(Authorization: Bearer <token>, Settings → Configuration → CI token)"})
            return

        # App files: the "apk" part (an .apk, or for iOS-only runs an .ipa/.zip,
        # as before) and an optional "ios_app" part. One run can carry one
        # Android app and one iOS app; each platform's devices get its own.
        app_parts = (files.get("apk") or []) + (files.get("ios_app") or [])
        if not app_parts and not any((fields.get(f"build_failed_{p}") or "").strip()
                                     for p in ("android", "ios")):
            self.send_json_status(400, {"error": "An app file is required"})
            return
        android_app = ios_app = None
        for part in app_parts:
            name = part["filename"].lower()
            if name.endswith(".apk"):
                if android_app:
                    self.send_json_status(400, {"error": "Only one Android .apk per run"})
                    return
                android_app = part
            elif name.endswith((".ipa", ".zip")):
                if ios_app:
                    self.send_json_status(400, {"error": "Only one iOS app (.ipa or .zip) per run"})
                    return
                ios_app = part
            else:
                self.send_json_status(400, {
                    "error": "App file must be a .apk (Android), or a .ipa or .zip holding the .app (iOS)"})
                return
            if not (0 < len(part["content"]) <= MAX_APK_BYTES):
                self.send_json_status(400, {"error": f"{part['filename']} is empty or exceeds size limit"})
                return
        mode = (fields.get("device_mode") or "specific").strip().lower()
        wait_platforms = []
        build_failed = {}
        build_logs = {}
        if mode in {"android", "ios", "all"}:
            # Platform modes: the run itself picks the devices when its turn
            # comes, waiting up to MT_DEVICE_CONNECT_WAIT_SECS (5 min) for a
            # missing phone to connect. The upload is accepted either way.
            if mode == "android" and not android_app and not fields.get("build_failed_android"):
                self.send_json_status(400, {"error": "Android runs need an .apk"})
                return
            if mode == "ios" and not ios_app and not fields.get("build_failed_ios"):
                self.send_json_status(400, {
                    "error": "iOS runs need an .ipa or a .zip containing the .app bundle (not an APK)"})
                return
            if mode == "android" and ios_app or mode == "ios" and android_app:
                self.send_json_status(400, {
                    "error": f"device_mode {mode} was given an app for the other platform; use device_mode all"})
                return
            wait_platforms = [p for p, part in (("android", android_app), ("ios", ios_app)) if part]
            targets = {"android": [], "ios": [], "ios_placeholder": False}
            # CI: a platform whose app didn't build (e.g. signing) is sent as
            # build_failed_<platform>=<error>; its devices are shown failed.
            for platform, part in (("android", android_app), ("ios", ios_app)):
                message = (fields.get(f"build_failed_{platform}") or "").strip()
                if not message:
                    continue
                if part:
                    self.send_json_status(400, {
                        "error": f"build_failed_{platform} was given with an app for {platform}"})
                    return
                if mode not in ("all", platform):
                    self.send_json_status(400, {
                        "error": f"build_failed_{platform} needs device_mode all or {platform}"})
                    return
                build_failed[platform] = message[:2000]
            for platform in ("android", "ios"):
                logs = files.get(f"build_log_{platform}") or []
                if logs and platform not in build_failed:
                    self.send_json_status(400, {
                        "error": f"build_log_{platform} needs build_failed_{platform}"})
                    return
                if logs and len(logs[0]["content"]) > MAX_BUILD_LOG_BYTES:
                    # Keep the end: that's where xcodebuild/gradle report the error.
                    logs[0]["content"] = logs[0]["content"][-MAX_BUILD_LOG_BYTES:]
                if logs:
                    build_logs[platform] = logs[0]["content"]
        else:
            targets, target_error = resolve_run_targets(fields)
            if target_error:
                self.send_json_status(400, {"error": target_error})
                return
            if android_app and ios_app:
                if not targets.get("android") or not targets.get("ios"):
                    self.send_json_status(400, {
                        "error": "With an .apk and an iOS app, pick an Android device and an iPhone"})
                    return
            elif ios_app and targets.get("android"):
                self.send_json_status(400, {
                    "error": "Android devices need an .apk: upload one alongside the iOS app"})
                return
            elif ios_app and not targets.get("ios"):
                self.send_json_status(400, {"error": f"{ios_app['filename']} needs an iOS device target"})
                return
            elif android_app and targets.get("ios"):
                self.send_json_status(400, {
                    "error": "iOS runs need an .ipa or a .zip containing the .app bundle (not an APK)"})
                return

        txt_parts = [f for f in (files.get("tests") or []) if f["filename"].lower().endswith(".txt")]
        snapshot_parts = files.get("snapshots") or []
        payload_parts = files.get("payloads") or []
        layout, layout_error = plan_test_upload(txt_parts, snapshot_parts, payload_parts)
        if layout_error:
            self.send_json_status(400, {"error": layout_error})
            return
        case_name = (fields.get("case") or "").strip()
        if case_name and not CASE_NAME_RE.match(case_name):
            self.send_json_status(400, {"error": "case may only use letters, digits, _ . -"})
            return
        if layout["cases"]:
            case_name = ""  # a multi-case run records every case itself
        # Values that reach the runner's argv: allowlisted, never option-like.
        ios_bundle_id = (fields.get("ios_bundle_id") or "").strip()
        if ios_bundle_id and not sec.valid_bundle_id(ios_bundle_id):
            self.send_json_status(400, {"error": "ios_bundle_id must be a reverse-DNS id "
                                                 "(letters, digits, _ - separated by dots)"})
            return
        branch = (fields.get("branch") or "").strip()
        if branch and not sec.valid_branch(branch):
            self.send_json_status(400, {"error": "branch is not a valid git branch name"})
            return
        commit = (fields.get("commit") or "").strip().lower()
        if commit and not COMMIT_RE.fullmatch(commit):
            self.send_json_status(400, {"error": "commit must be a hex commit id"})
            return
        commit_message = clean_commit_message(fields.get("commit_message"))

        # Stage uploaded files under Run/.uploads/<upload_id>/
        upload_id = time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
        stage_dir = UPLOADS_DIR / upload_id
        tests_dir = stage_dir / "tests"
        tests_dir.mkdir(parents=True, exist_ok=True)
        app_paths = {}
        try:
            for key, part in (("android", android_app), ("ios", ios_app)):
                if part:
                    (stage_dir / key).mkdir()
                    app_paths[key] = sec.safe_join(stage_dir / key, sec.safe_filename(part["filename"]))
                    app_paths[key].write_bytes(part["content"])
            for rel, content in layout["files"]:
                dest = sec.safe_join(tests_dir, rel)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)
        except sec.UnsafePath as e:
            shutil.rmtree(stage_dir, ignore_errors=True)
            self.send_json_status(400, {"error": f"unsafe upload path: {e}"})
            return

        cmd = [
            sys.executable, str(RUN_ON_DEVICE_SCRIPT),
            "--test-dir", str(tests_dir),
            "--output-dir", str(TEST_DIR),
        ]
        if "android" in app_paths:
            cmd += ["--apk", str(app_paths["android"])]
        if "ios" in app_paths:
            cmd += ["--ios-app", str(app_paths["ios"])]
        all_targets = [*targets["android"], *targets.get("ios", [])]
        if not all_targets and wait_platforms + list(build_failed) and isinstance(known_build, dict):
            # Platform mode from a Build & Test build: the devices ticked in
            # its form are the run's devices (none = the cases' DEVICE lines
            # pick them). Re-checked: they reach the runner's argv.
            all_targets = [d for d in known_build.get("devices") or [] if sec.valid_device_id(d)]
        if all_targets:
            cmd += ["--device", *all_targets]
        for platform in wait_platforms:
            cmd += ["--wait-for-platform", platform]
        for platform, message in build_failed.items():
            cmd += ["--build-failed", f"{platform}={message}"]
        for platform, content in build_logs.items():
            log_path = stage_dir / f"build_log_{platform}.txt"
            log_path.write_bytes(content)
            cmd += ["--build-log", f"{platform}={log_path}"]
        if targets.get("ios_placeholder"):
            cmd.append("--ios-placeholder")
        if (targets.get("ios") or "ios" in wait_platforms) and ios_bundle_id:
            cmd += ["--ios-bundle-id", ios_bundle_id]
        if fields.get("debug") == "on":
            cmd.append("--debug")
        if fields.get("no_video") == "on":
            cmd.append("--no-video")
        if fields.get("record_snapshots") == "on":
            cmd.append("--record-snapshots")
        if case_name:
            cmd += ["--case", case_name]
        if branch:
            cmd += ["--branch", branch]
        repo = run_repo(fields)


        # Environment for the runner:
        #  - VIEWER_URL lets the runner report press events (tap/swipe markers)
        #    back to THIS viewer instance, so the overlay works whether the
        #    viewer runs on the same host or on a different machine.
        #  - CONTROLLER_URL is inherited from this process.
        #  - The service tokens come from Settings: os.environ mirrors
        #    service_tokens.json (viewer_auth.apply_to_environ).
        #  - MT_RUNNER_TOKEN lets the runner post press events back; it is
        #    made fresh at each viewer start and accepted only there.
        env = auth.apply_to_environ(os.environ.copy())
        env["MT_RUNNER_TOKEN"] = auth.RUNNER_TOKEN
        # Settings → Plugins → Controller Plugin owns the Mobile Controller's
        # address once config.json has the key; re-export the resolved value
        # so the runner talks to the same controller the viewer proxies.
        env["CONTROLLER_URL"] = _controller_url()
        try:
            port = self.server.server_address[1]
            env.setdefault("VIEWER_URL", f"http://127.0.0.1:{port}")
        except Exception:
            pass
        #  - MT_REPO names the run's project: recorded in run_metadata.json and
        #    used to pick that project's Test Variables. Never inherited, so a
        #    run with no repo is Unassigned.
        env.pop("MT_REPO", None)
        if repo:
            env["MT_REPO"] = repo
        #  - MT_COMMIT / MT_COMMIT_MESSAGE: the commit under test (submit.py
        #    reads it from the checkout), recorded in run_metadata.json and
        #    shown on the run list. Never inherited, like MT_REPO.
        for key, value in (("MT_COMMIT", commit), ("MT_COMMIT_MESSAGE", commit_message)):
            env.pop(key, None)
            if value:
                env[key] = value

        with _RUN_LAUNCH_LOCK:
            prev = _PREVIOUS_RUN["proc"]
            if prev is not None and prev.poll() is None:
                cmd += ["--after-pid", str(prev.pid)]
                if _PREVIOUS_RUN["run_id"]:
                    cmd += ["--after-run", _PREVIOUS_RUN["run_id"]]
            existing = {d.name for d in TEST_DIR.iterdir() if d.is_dir()}
            # argv list (no shell); every request-derived value above is
            # allowlisted (device ids, case, branch, bundle id) or a path we built.
            proc = subprocess.Popen(  # nosec B603
                cmd,
                cwd=str(RUN_ON_DEVICE_SCRIPT.parent),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                start_new_session=True,
            )
            run_id = self._wait_for_new_run_dir(existing, timeout=15.0)
            _PREVIOUS_RUN.update(proc=proc, run_id=run_id)

        # Keep the app files with the run, for test.html's Download menu.
        # Before _cleanup starts: it removes stage_dir when the run ends.
        save_run_apps(run_id, app_paths, {k: part["filename"] for k, part in
                                          (("android", android_app), ("ios", ios_app)) if part})

        # Clean up the staged upload once run_on_device.py exits — it only reads
        # from stage_dir at startup, nothing references it afterward. If the run
        # FAILED (non-zero exit), keep the staged files so the user can inspect
        # the exact APK/tests that were submitted.
        def _cleanup(p=proc, d=stage_dir, run=run_id):
            rc = p.wait()
            if run:
                try:
                    (TEST_DIR / run / RUN_EXIT_CODE_FILE).write_text(f"{rc}\n")
                except OSError as e:
                    print(f"Could not record exit code for {run}: {e}", flush=True)
            if rc == 0:
                shutil.rmtree(d, ignore_errors=True)
            else:
                print(f"Run failed (exit {rc}); keeping staged upload: {d}", flush=True)
        threading.Thread(target=_cleanup, daemon=True).start()

        build_request = (fields.get("build_request") or "").strip()
        if build_request and run_id:
            # This upload comes from a build started in the viewer.
            _builds().attach_run(build_request, run_id, case_name or ", ".join(layout["cases"]),
                                [p for p, part in (("android", android_app), ("ios", ios_app)) if part])

        if not run_id:
            self.send_json_status(202, {
                "run_id": None,
                "warning": "Test run started but its run directory wasn't detected yet; check the run list shortly.",
            })
            return

        self.send_json({"run_id": run_id})

    def handle_press_event(self):
        """Receive one tap/swipe from the test runner for the press overlay."""
        try:
            event = json.loads(self._body().decode() or "{}")
        except Exception:
            self.send_json_status(400, {"error": "invalid press event"})
            return
        if not isinstance(event, dict) or event.get("kind") not in ("tap", "swipe"):
            self.send_json_status(400, {"error": "kind must be tap or swipe"})
            return
        _press_add(event)
        self.send_json({"ok": True})

    def send_json_status(self, status, data):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.add_cors_headers()
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def update_theme(self):
        """POST /api/theme — body: {"theme": <a THEMES id>}.

        Public: every page offers a theme toggle, and the theme is a
        cosmetic preference, not sensitive state.
        """
        body = self._body()
        try:
            data = json.loads(body)
            theme = data.get("theme")
            if theme not in THEMES:
                self.send_json_status(400, {"error": "unknown theme"})
                return
            with _CONFIG_LOCK:
                config = load_config()
                config["theme"] = theme
                save_config(config)
            self.send_json(theme_info(theme))
        except Exception:
            self.send_error(400)

    def update_config(self):
        body = self._body()
        try:
            data = json.loads(body)
            if not isinstance(data, dict):
                self.send_json_status(400, {"error": "Expected a JSON object"})
                return
            if "theme" in data and data["theme"] not in THEMES:
                self.send_json_status(400, {"error": "unknown theme"})
                return
            owned = sorted(k for k in data if k in CONFIG_ROUTE_OWNED_KEYS)
            if owned:
                self.send_json_status(400, {"error": f"{owned[0]} is saved through "
                                                     f"{CONFIG_ROUTE_OWNED_KEYS[owned[0]]}, "
                                                     "not /api/config"})
                return
            # Settings -> Test Variables: `test_variables` is the one key with
            # a shape to check, so a mistyped save is rejected with a message
            # the settings page can show instead of poisoning every later run.
            if "test_variables" in data:
                clean, error = clean_test_variables(data["test_variables"], "test_variables")
                if error:
                    self.send_json_status(400, {"error": error})
                    return
                data["test_variables"] = clean
            # `project_variables` ({owner/repo: {KEY: value}}) is merged per
            # repo, so saving one project's variables leaves the others alone.
            # An empty map removes that project's entry.
            project_vars = None
            if "project_variables" in data:
                pv = data.pop("project_variables")
                if not isinstance(pv, dict):
                    self.send_json_status(400, {"error": "project_variables must be a JSON object"})
                    return
                project_vars = {}
                for repo, tv in pv.items():
                    repo = str(repo).strip().strip("/")
                    if not builds.REPO_RE.match(repo):
                        self.send_json_status(400, {"error": f"{repo!r} is not owner/repo"})
                        return
                    clean, error = clean_test_variables(tv, f"variables of {repo}")
                    if error:
                        self.send_json_status(400, {"error": error})
                        return
                    project_vars[repo] = clean
            with _CONFIG_LOCK:
                config = load_config()
                config.update(data)
                if project_vars is not None:
                    merged = dict(config.get("project_variables") or {})
                    for repo, clean in project_vars.items():
                        if clean:
                            merged[repo] = clean
                        else:
                            merged.pop(repo, None)
                    config["project_variables"] = merged
                save_config(config)
            self.send_json(public_config(config))
        except Exception:
            self.send_error(400)

    def handle_controller_config(self):
        """POST /api/config/controller — ONE action per request:
        {"set": {"url": u}} registers/updates the Mobile Controller — the
        address must answer GET <u>/devices with 200 (a 401/403 wall says
        the service token has to be saved first), nothing is stored on
        failure and the controller's own state shows in the reply, mirroring
        the strict plugin-save rule. The write adds the controller_url key,
        after which the CONTROLLER_URL environment is ignored.
        {"remove": true} forgets the address (writes "" — the key stays, so
        Settings keeps owning the slot and a later env value cannot sneak
        back in)."""
        try:
            data = json.loads(self._body())
        except ValueError:
            data = None
        if not isinstance(data, dict):
            self.send_json_status(400, {"error": "Invalid JSON: expected an object",
                                        "code": "bad_request"})
            return

        def bad(msg, code="bad_request"):
            self.send_json_status(400, {"error": msg, "code": code})

        if set(data) == {"remove"}:
            if data["remove"] is not True:
                bad('remove must be true')
                return
            with _CONFIG_LOCK:
                config = load_config()
                if "controller_url" not in config and not _controller_url():
                    bad("no Mobile Controller is registered", "nothing_to_remove")
                    return
                config["controller_url"] = ""
                save_config(config)
            self.send_json({"ok": True, "removed": "mobile-controller",
                            "controller": controller_plugin_state()})
            return
        if set(data) == {"set"}:
            op = data["set"]
            if not isinstance(op, dict) or set(op) != {"url"}:
                bad('set must be {"url": ...}')
                return
            url = str(op["url"] or "").strip().rstrip("/")
            if not url or not url.startswith(("http://", "https://")):
                bad("url must be an http(s):// address", "bad_url")
                return
            status, body = _get_json(f"{url}/devices", headers=_controller_headers(),
                                     timeout=5)
            if status is None:
                bad(f"the Mobile-Controller at {url} did not answer GET /devices",
                    "unreachable")
                return
            if status in (401, 403):
                bad("the Mobile-Controller rejected the request (GET /devices: %d) — "
                    "save its token first in Settings → Configuration → Service tokens" % status,
                    "token_required")
                return
            if status != 200:
                bad(f"the Mobile-Controller answered GET /devices with status {status}",
                    "not_a_controller")
                return
            with _CONFIG_LOCK:
                config = load_config()
                config["controller_url"] = url
                save_config(config)
            self.send_json({"ok": True, "set": url,
                            "controller": controller_plugin_state()})
            return
        bad('one action per request: {"set": {"url": ...}} or {"remove": true}')

    def handle_plugin_config(self):
        """POST /api/config/plugins — one action per request, in the shared
        Settings → Plugins registry (config.json `plugins`):
        {"set": {"url": u[, "token": t]}} registers/updates one plugin under
        the name its GET /health reports (`plugin.name`, or the string form
        `"plugin": "x"`, matching PLUGIN_NAME_RE — the only source of the
        name; a "name" key in set is refused, a /health without a usable
        name is 400 no_plugin_name). That name already registered at another
        address is 400 name_taken; the same name at the same address is an
        idempotent update. {"set": {...}, "row": current} edits that row's
        address (400 nothing_to_edit when `row` is not registered); when the
        new address reports another name the row is RENAMED: the key moves,
        the service token plugin:<old> moves to plugin:<new> (unless the op
        brings a token), build projects on the old name are re-pointed, and
        the response carries "renamed_from"; renaming onto another existing
        row is name_taken. The /health contract decides the kind: a device plugin
        (contract 'monkeytester-plugin') is stored as name: url, a build
        plugin (contract 'monkeytester-build-plugin') as name: {"url", "token"}
        (token: a string sets the pairing token, null clears it, absent or
        blank keeps the saved one; device-plugin tokens stay env-based).
        {"remove": name} forgets either entry; a build plugin still used by
        a project refuses. The first write seeds the map from the MT_PLUGINS
        entries still live then, and afterwards Settings owns the list.
        AI goes through the same Add row: a set op whose
        address's /health names plugin AI (or whose row is
        AI) is stored the AI way (_ai_plugin_address_op:
        visual_plugin_url + visual_plugin, token -> visual_api_key), and
        {"remove": "AI"} clears it; managed mode refuses (409).
        Editing another row onto an AI address, or the
        AI row onto a non-AI address, is 400 bad_request (the
        vision-model plugin is added/removed through the Add row)."""
        try:
            data = json.loads(self._body())
        except ValueError:
            data = None
        if not isinstance(data, dict):
            self.send_json_status(400, {"error": "Invalid JSON: expected an object",
                                        "code": "bad_request"})
            return
        pc = _plugin_client()
        bpc = builds.bpc  # build_plugin_client, the build-plugin contract's

        def bad(msg, code="bad_request"):
            self.send_json_status(400, {"error": msg, "code": code})

        def safe_plugins(base):
            """The registry for the response: a build entry's raw pairing token
            never goes back out — only {configured, last4}, like every token view."""
            return {n: ({**{k: v for k, v in e.items() if k != "token"},
                          "token": builds.token_info(auth.plugin_token(n))}
                        if isinstance(e, dict) else e)
                    for n, e in base.items()}

        def env_entries():
            try:
                return {name.upper(): url for name, url in
                        pc.parse_plugins(os.environ.get("MT_PLUGINS", ""))
                        if not pc.is_ai_identity(name)}
            except pc.PluginError:
                return {}

        def base_and_save(config) -> dict:
            """The list to write on: config.json `plugins` when it owns the
            list (entries kept as-is: url strings AND build objects), else the
            still-live MT_PLUGINS entries (first write seeds)."""
            raw = config.get("plugins")
            return dict(raw) if isinstance(raw, dict) else env_entries()

        if set(data) == {"remove"}:
            name = data["remove"]
            # Any case: build plugin rows keep their own (lowercase) names.
            if not pc.loose_plugin_name(name):
                bad(f"plugin name {name!r} must match {pc.PLUGIN_NAME_RE.pattern}")
                return
            if name == pc.AI_PLUGIN_NAME:
                # The AI row on Settings → Plugins: same as
                # /api/config/visual-model {"plugin_url": ""}.
                if managed_ai_plugin():
                    self.send_json_status(409, {"error": MANAGED_AI_MESSAGE})
                    return
                with _CONFIG_LOCK:
                    if not ai_plugin_url(load_config()):
                        bad(f"no plugin {name!r} registered", "nothing_to_remove")
                        return
                    status, body = _ai_plugin_address_op("")
                self.send_json({"ok": True, "removed": name, "ai": body})
                return
            with _CONFIG_LOCK:
                config = load_config()
                base = base_and_save(config)
                if name not in base:
                    bad(f"no plugin {name!r} registered")
                    return
                entry = base[name]
                if isinstance(entry, dict):
                    used = [p["repo"] for p in _builds().load_config()["projects"]
                            if p["plugin"] == name]
                    if used:
                        bad(f"{name} is used by {', '.join(used)}; "
                            "move or remove those projects first", "in_use")
                        return
                base.pop(name)
                config["plugins"] = base
                save_config(config)
            if auth.plugin_token(name):
                auth.set_service_token(f"plugin:{name}", "")
            self.send_json({"ok": True, "removed": name, "plugins": safe_plugins(base)})
            return
        if set(data) in ({"set"}, {"set", "row"}):
            self._plugin_set_op(data, pc, bpc, bad, safe_plugins, base_and_save)
            return
        bad('expected exactly one of {"set": ...} (plus an optional "row") / {"remove": ...}')

    def _plugin_set_op(self, data, pc, bpc, bad, safe_plugins, base_and_save):
        """The set op of POST /api/config/plugins (see handle_plugin_config):
        {"set": {"url", "token"?}[, "row": current name]}. The plugin's
        /health `plugin.name` is its registry name; with `row` the existing
        row's address is edited, and a different health name renames it."""
        op = data["set"]
        if isinstance(op, dict) and "name" in op:
            bad('plugin names come from the plugin\'s /health; drop "name"')
            return
        if not isinstance(op, dict) or "url" not in op or set(op) - {"url", "token"}:
            bad('set must be {"url": ...} (plus an optional "token")')
            return
        url = op["url"]
        if not isinstance(url, str) or not url.strip():
            bad("url must be an http(s):// address", "bad_url")
            return
        row = data.get("row")
        if "row" in data and not pc.loose_plugin_name(row):
            bad(f"row {row!r} must be the name of a registered plugin")
            return
        token_given = "token" in op
        token_val = op.get("token")
        if token_given and not (token_val is None or isinstance(token_val, str)):
            bad("token must be a string or null")
            return
        ai = pc.AI_PLUGIN_NAME
        same_addr = url.strip().rstrip("/")
        # One /health read: the contract decides the kind, plugin.name the name.
        status, health = _get_json(f"{same_addr}/health", timeout=5)
        answered = status is not None and status < 300 and isinstance(health, dict)
        contract = health.get("contract") if answered else None
        hplugin = health.get("plugin") if answered else None
        hname = hplugin.get("name") if isinstance(hplugin, dict) else hplugin
        # Read in any case here: the AI from before uppercase names reports
        # monkeytester-ai, and build plugins keep their own name rule. A test
        # plugin's name must be uppercase (checked below).
        if not pc.loose_plugin_name(hname):
            hname = None
        # The AI is recognised by its fixed ID (plugin.default_name, else
        # plugin.name for older builds), never by a name the user changed.
        hident = pc.plugin_identity(hplugin) if hname else None
        if hident == ai or row == ai:
            # AI is added through the same Add row, but it is
            # stored the AI way (config.json visual_plugin_url +
            # visual_plugin, the op's token becomes visual_api_key) and
            # validated by ai_validate_address — never in `plugins`.
            if managed_ai_plugin():
                self.send_json_status(409, {"error": MANAGED_AI_MESSAGE})
                return
            if row is not None and (row != ai or (hident is not None and hident != ai)):
                bad("the vision-model plugin is added/removed through the Add row")
                return
            with _CONFIG_LOCK:
                current = ai_plugin_url(load_config())
                if row == ai and not current:
                    bad(f"no plugin {row!r} registered", "nothing_to_edit")
                    return
                if row is None and current and current.rstrip("/") != same_addr:
                    bad(f"a plugin named {ai} is already registered at {current}; "
                        "edit that row's address instead", "name_taken")
                    return
                status, body = _ai_plugin_address_op(
                    url, token_val if isinstance(token_val, str) else None)
            if status != 200:
                self.send_json_status(status, body)
                return
            self.send_json({"ok": True, "ai": True,
                            "plugin": {"name": ai, "url": body["plugin_url"],
                                       "display_name": hname or ai,
                                       "token": body["token"]}})
            return
        if hname is None:
            if not answered or contract not in (pc.CONTRACT, bpc.CONTRACT):
                # Unreachable / not a plugin: the contract check says why.
                try:
                    pc.validate_device_plugin(row or "plugin", url)
                except pc.PluginError as e:
                    bad(e.message, e.code)
                    return
            bad(f"{same_addr}/health reports no plugin name: a plugin names itself "
                f"with plugin.name matching {pc.PLUGIN_NAME_RE.pattern}", "no_plugin_name")
            return
        name = hname
        build = contract == bpc.CONTRACT
        if not build:
            # A test plugin's name is a step command (`ESP32-SERVER: expect`):
            # uppercase (400 bad_request) and not a built-in (400 reserved_name).
            problem = pc.plugin_name_problem(name)
            if problem:
                bad(f"{same_addr}/health reports {problem[0]}", problem[1])
                return
            if name == ai or name == _ai_reported_name(load_config()):
                bad(f"{name} is the vision-model plugin's name; a test plugin can't take it",
                    "name_taken")
                return
        b = _builds()
        # A build-plugin rename re-points projects: hold builds' lock too.
        with _CONFIG_LOCK, (b._LOCK if build else threading.RLock()):
            config = load_config()
            base = base_and_save(config)
            if row is not None and row not in base:
                bad(f"no plugin {row!r} registered", "nothing_to_edit")
                return
            old = row if row is not None else name

            def entry_url(entry):
                return (entry.get("url") if isinstance(entry, dict) else entry) or ""

            if name in base and (name != old or (row is None and
                                 entry_url(base[name]).rstrip("/") != same_addr)):
                bad(f"a plugin named {name} is already registered at "
                    f"{entry_url(base[name])}; edit that row's address instead", "name_taken")
                return
            if row is not None and isinstance(base[row], dict) != build:
                bad(f"{row} is a {'build' if isinstance(base[row], dict) else 'test'} plugin "
                    f"but {same_addr} is a {'build' if build else 'test'} plugin; "
                    "add it with the other section's Add row")
                return
            saved_token = auth.plugin_token(old)  # carried across a rename
            if not token_given or token_val == "":
                use = saved_token
            elif token_val is None:
                use = ""
            else:
                use = str(token_val).strip()
            try:
                if build:
                    url, body = bpc.validate(name, url, token=use or None,
                                             timeout=builds.HEALTH_TIMEOUT + 2)
                    # The pairing token lives in service_tokens.json (0600),
                    # never in config.json.
                    entry = {"url": url, "token": ""}
                else:
                    url, body = pc.validate_device_plugin(name, url, token=use or None)
                    if use and use != saved_token:
                        # The token must open an authenticated route, not just /health.
                        pc.PluginClient(name, url, token=use, timeout=5).devices(timeout=5)
                    entry = url
            except bpc.BuildPluginError as e:
                bad(e.message, e.code)
                return
            except pc.PluginError as e:
                if e.status == 401:
                    bad("the plugin rejected the token (GET /devices: 401)", "unauthorized")
                else:
                    bad(e.message, e.code)
                return
            renamed = old != name
            # Rebuilt in order so a renamed row keeps its place.
            base = {(name if k == old else k): (entry if k == old else v)
                    for k, v in base.items()}
            base[name] = entry
            config["plugins"] = base
            save_config(config)
            if renamed:
                if build:
                    bcfg = b.load_config()
                    moved = [p for p in bcfg["projects"] if p["plugin"] == old]
                    for p in moved:
                        p["plugin"] = name
                    if moved:
                        b.save_config(bcfg)
                if auth.plugin_token(old):
                    auth.set_service_token(f"plugin:{old}", "")
                if use != auth.plugin_token(name):
                    auth.set_service_token(f"plugin:{name}", use)
                _PLUGIN_SELECTED_CACHE.pop(old, None)
                print(f"plugin {old} renamed to {name} (its /health name) at {url}",
                      file=sys.stderr, flush=True)
            elif use != saved_token:
                auth.set_service_token(f"plugin:{name}", use)
        info = {"name": name, "url": url, "ok": bool(body.get("ok")),
                "contract_version": body.get("contract_version"),
                "plugin": body.get("plugin")}
        if build:
            info.update(forge=body.get("forge"), token=builds.token_info(use))
        else:
            info["token"] = auth.token_info({"token": use})
        out = {"ok": True, "plugin": info, "plugins": safe_plugins(base)}
        if renamed:
            out["renamed_from"] = old
        self.send_json(out)

    def handle_device_plugin_config(self, row):
        """POST /api/config/plugins/<row>/config — a device plugin's Configure
        panel, relayed to the plugin's POST /config. Admins only. The only
        relayed setting is the rename {"name": new} (PLUGIN_API.md): the
        plugin must say renamable: true on /health (else 400 not_renamable),
        the name must match PLUGIN_NAME_RE (400 bad_request), a name another
        registered row uses is 400 name_taken before the plugin is called,
        and the plugin's current name is a no-op. On success the registry row
        is RE-KEYED like an address-edit rename: key moved in place, service
        token plugin:<old> -> plugin:<new>, response renamed_from. The
        AI row renames through /api/config/visual-model."""
        pc = _plugin_client()

        def bad(msg, code="bad_request", status=400):
            self.send_json_status(status, {"error": msg, "code": code})

        data = self._read_json_body()
        if data is None:
            return
        if not pc.loose_plugin_name(row):
            bad(f"no plugin {row!r} registered", "not_found", 404)
            return
        if row == pc.AI_PLUGIN_NAME:
            bad("the vision-model plugin is renamed in its Configure panel "
                "(POST /api/config/visual-model {\"name\"})")
            return
        if set(data) != {"name"}:
            bad('body must be {"name": "<new name>"}: the rename is the only setting the '
                "viewer relays to a device plugin")
            return
        new = data["name"]
        problem = pc.plugin_name_problem(new)
        if problem:
            bad(*problem)
            return
        with _CONFIG_LOCK:
            cfg = load_config()
            base = _plugin_registry(cfg)
            if row not in base:
                bad(f"no plugin {row!r} registered", "not_found", 404)
                return
            if isinstance(base[row], dict):
                bad(f"{row} is a build plugin; build plugins can't be renamed")
                return
            try:
                url = pc.normalize_plugin_url(base[row])
                devices = pc.load_plugins(cfg)
            except pc.PluginError as e:
                bad(e.message, e.code)
                return
            token = auth.plugin_token(row) or (devices[row].token if row in devices else "") or ""
            client = pc.PluginClient(row, url, token=token or None, timeout=5)
            try:
                health = client.health(timeout=5)
            except pc.PluginError as e:
                self._send_plugin_error(e)
                return
            current, default, renamable = pc.plugin_names(health.get("plugin"))
            if not renamable:
                bad(f"{current or row} can't be renamed (its /health doesn't say renamable: true)",
                    "not_renamable")
                return
            info = {"name": row, "url": url, "default_name": default or row}
            if new == current and new == row:
                self.send_json({"ok": True, "unchanged": True, "plugin": info,
                                "config": {"name": current, "default_name": default or ""}})
                return
            taken = rename_collision(new, row, cfg)
            if taken:
                bad(taken, "name_taken")
                return
            if new != current:
                try:
                    reply = pc.rename_plugin(client, new)
                except pc.PluginError as e:
                    self._send_plugin_error(e)
                    return
            else:
                reply = {"name": current, "default_name": default or ""}
            if new != row:
                # Re-key in place, like an address-edit rename (#19).
                base = {(new if k == row else k): v for k, v in base.items()}
                cfg["plugins"] = base
                save_config(cfg)
                saved = auth.plugin_token(row)
                if saved:
                    auth.set_service_token(f"plugin:{row}", "")
                    auth.set_service_token(f"plugin:{new}", saved)
                _PLUGIN_SELECTED_CACHE.pop(row, None)
                print(f"plugin {row} renamed to {new} at {url} (its Configure panel)",
                      file=sys.stderr, flush=True)
        info["name"] = new
        out = {"ok": True, "plugin": info, "config": reply}
        if new != row:
            out["renamed_from"] = row
        self.send_json(out)

    # ── Device config (Configure panel of a device_config plugin) ──
    # GET /api/config/plugins/<row>/device-config, POST .../device-job (Build
    # & Flash), then GET .../device-job/<id>. Admins only. The row resolves to
    # its registered address and pairing token here; every plugin call is in
    # plugin_client (device_config, device_job_start, device_job_get), which
    # also refuses every action but flash and drops any password value from
    # what comes back. POST .../device-config is 405 (see do_POST).

    def _send_device_plugin_error(self, e):
        """A PluginError from a device-config relay: 400/404/409 keep their
        status (bad value, unknown board, board busy), everything else —
        including a rejected pairing token — is 502."""
        status = e.status if e.status in (400, 404, 409) else (
            400 if e.code in ("bad_request", "not_device_config") else 502)
        self.send_json_status(status, {"error": e.message, "code": e.code,
                                       "plugin": e.plugin, "plugin_status": e.status})

    def _device_config_client(self, row):
        """The PluginClient for a registered device-plugin row, or None after
        sending 404 (unknown row) / 400 (the AI row, a build row)."""
        pc = _plugin_client()
        if not pc.loose_plugin_name(row):
            self.send_json_status(404, {"error": f"no plugin {row!r} registered",
                                        "code": "not_found"})
            return None
        if row == pc.AI_PLUGIN_NAME:
            self.send_json_status(400, {"error": "the vision-model plugin has no device config",
                                        "code": "bad_request"})
            return None
        cfg = load_config()
        base = _plugin_registry(cfg)
        if row not in base:
            self.send_json_status(404, {"error": f"no plugin {row!r} registered",
                                        "code": "not_found"})
            return None
        if isinstance(base[row], dict):
            self.send_json_status(400, {"error": f"{row} is a build plugin; it has no device config",
                                        "code": "bad_request"})
            return None
        try:
            url = pc.normalize_plugin_url(base[row])
            devices = pc.load_plugins(cfg)
        except pc.PluginError as e:
            self.send_json_status(400, {"error": e.message, "code": e.code})
            return None
        token = auth.plugin_token(row) or (devices[row].token if row in devices else "") or ""
        return pc.PluginClient(row, url, token=token or None, timeout=10)

    def _device_config_call(self, row, fn):
        """Send fn(plugin_client module, client)'s result as JSON, plugin
        errors through _send_device_plugin_error."""
        client = self._device_config_client(row)
        if client is None:
            return
        pc = _plugin_client()
        try:
            self.send_json(fn(pc, client))
        except pc.PluginError as e:
            self._send_device_plugin_error(e)

    def handle_device_config_get(self, row):
        """GET /api/config/plugins/<row>/device-config → the plugin's GET
        /config (10 s: it reads every board live), no password value."""
        self._device_config_call(row, lambda pc, c: pc.device_config(c))

    def handle_device_job_post(self, row):
        """POST /api/config/plugins/<row>/device-job {device, action, params,
        timeout_ms} → the plugin's POST /jobs; only flash (400 otherwise,
        checked before the plugin is called). → {job}."""
        data = self._read_json_body()
        if data is None:
            return
        pc = _plugin_client()
        try:
            pc.validate_device_job(data)
        except pc.PluginError as e:
            self._send_device_plugin_error(e)
            return
        self._device_config_call(row, lambda pc, c: {"job": pc.device_job_start(c, data)})

    def handle_device_job_get(self, row, job_id):
        """GET /api/config/plugins/<row>/device-job/<id> → the plugin's GET
        /jobs/<id>?wait=20 (the panel polls until the job is terminal)."""
        self._device_config_call(row, lambda pc, c: pc.device_job_get(c, job_id))

    def handle_delete_runs(self):
        """POST /api/runs/delete — body: {"runs": ["run_1", "run_2", ...]}.

        Deletes the named run directories.
        """
        data = self._read_json_body()
        if data is None:
            return
        runs = data.get("runs")
        if not isinstance(runs, list) or not runs:
            self.send_json_status(400, {"error": "Expected a non-empty 'runs' array"})
            return
        result = delete_runs(runs)
        self.send_json(result)

    def send_json(self, data):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def send_text(self, text):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(text.encode())

    def send_file_bytes(self, body, content_type, filename=None):
        """200 with a raw body; filename makes the browser save it."""
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file_stream(self, path, content_type, filename):
        """200 with a file streamed in chunks (apps can be hundreds of MB)."""
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with open(path, "rb") as f:
            shutil.copyfileobj(f, self.wfile, RUN_APP_CHUNK)

    def log_message(self, format, *args):
        pass

    def get_system_status(self):
        """Whether each component this viewer depends on is usable."""
        controller = controller_status()
        vision = vision_status()
        return {"ok": controller["ok"] and vision["ok"], "service": SERVICE_NAME,
                "api_version": API_VERSION, "controller": controller, "vision": vision,
                "plugins": plugins_status()}

    def get_visual_model_config(self):
        """Return the saved visual model config. default_endpoint is what's used
        when nothing is saved, such as the model the launcher app runs itself.

        The new provider stores no endpoint or model: it names the AI plugin
        (visual_plugin) whose Settings address (visual_plugin_url) is the
        endpoint. The pairing token is reported read-only as {configured,
        last4}. Legacy endpoint/model keys are still echoed for old configs."""
        cfg = load_config()
        plugin = visual_plugin_name(cfg)
        legacy = legacy_copilot_selected(cfg)
        return {
            "provider": "local",
            "legacy_copilot": legacy,
            "legacy_hint": COPILOT_MOVED_MESSAGE if legacy else "",
            "plugin": plugin,
            "plugin_url": ai_plugin_url(cfg),
            "managed": bool(managed_ai_plugin()),
            "token": token_info(ai_pairing_token(cfg)),
            "endpoint": cfg.get("visual_endpoint", ""),
            "model_name": cfg.get("visual_model", ""),
            "has_api_key": bool(ai_pairing_token(cfg)),
            "default_endpoint": (os.environ.get("VISION_MODEL_API_URL") or "").strip(),
        }

    def get_llama_loaded_model(self):
        """Query llama-server for the currently loaded model alias."""
        import urllib.request
        try:
            req = urllib.request.Request("http://127.0.0.1:8080/v1/models")
            with urllib.request.urlopen(req, timeout=5) as resp:  # nosec B310
                data = json.loads(resp.read())
            for m in data.get("data", []):
                if m.get("status", {}).get("value") == "loaded":
                    return {"loaded_alias": m.get("id", ""), "loaded_model": m.get("meta", {}).get("n_params", 0)}
            return {"loaded_alias": "", "loaded_model": 0}
        except Exception:
            return {"loaded_alias": "", "loaded_model": 0}

    def save_visual_model_config(self):
        """Save the vision configuration. The AI plugin owns it, so most of a
        save is forwarded to the plugin's POST /config.

        Address shape: {plugin_url, api_key?} sets or removes the
        AI plugin's address (see _save_ai_plugin_address).
        Token shape {set_token}: first-time "Set pairing token" — stores only
        the viewer's copy (the service already holds it), no plugin call.

        New shape (the Device Plugins → AI → Configure panel):
        {provider?, model?, copilot_model?, remote_url?, remote_model?,
        remote_resize?, remote_api_key?, plugin?, generate_token?,
        clear_token?}. provider ("local" | "remote" | "copilot") picks which
        provider the plugin uses; model is its local Ollama model,
        copilot_model its GitHub Copilot model, remote_* the remote
        OpenAI-compatible server (the remote_* keys go in one POST, the API
        key is stored by the plugin and never comes back). Changes are POSTed
        to the plugin in the order model, copilot_model, remote_*, provider —
        so a provider switch comes last and the plugin refuses Copilot while
        signed out or Remote without an address and model (its 400 and
        message reach the page). config.json records only visual_plugin,
        visual_plugin_url and the pairing token copy (visual_api_key):
        generate_token asks the plugin to rotate it — the plugin returns it
        once and the viewer never echoes it; clear_token removes only the
        viewer's copy. The viewer stores no GitHub token.

        name (admins only): renames a plugin whose /health says renamable:
        true — sent FIRST as POST /config {name}; the current name is a
        no-op, a name another registered row uses is 400 name_taken and a
        non-renamable plugin 400 not_renamable, both before any plugin call.

        The old local shape ({endpoint, model_name, api_key, clear_api_key})
        still works for old setups and logs a deprecation.
        """
        data = self._read_json_body()
        if data is None:
            return
        if managed_ai_plugin() and _changes_managed_ai_plugin(data):
            # The launcher app supplies the address and token on every launch:
            # changing or removing them here would go stale (or break the
            # running plugin's pairing), so refuse instead of storing.
            self.send_json_status(409, {"error": MANAGED_AI_MESSAGE})
            return
        with _CONFIG_LOCK:
            if "plugin_url" in data:
                self._save_ai_plugin_address(data)
            elif "set_token" in data:
                self._set_ai_pairing_token(data)
            else:
                self._save_visual_model_config(data)

    def _set_ai_pairing_token(self, data):
        """POST /api/config/visual-model {set_token}: the Configure panel's
        first-time "Set pairing token". The AI service already holds the token
        (it printed it when installed); the viewer only pairs by keeping its
        own copy in config.json (visual_api_key) — no plugin call. Replacing a
        set token is generate_token (rotation via the plugin) and removing the
        copy is clear_token, both on the existing save path."""
        value = data.get("set_token")
        if not isinstance(value, str) or not value.strip():
            self.send_json_status(400, {"error": "set_token must be a non-empty string",
                                        "code": "invalid_request"})
            return
        cfg = load_config()
        cfg["visual_api_key"] = value.strip()
        save_config(cfg)
        print("pairing token set (viewer copy only, no plugin call)",
              file=sys.stderr, flush=True)
        self.send_json({"saved": True,
                        "plugin": (cfg.get("visual_plugin") or "").strip(),
                        "plugin_url": ai_plugin_url(cfg),
                        "token": token_info(cfg.get("visual_api_key") or "")})

    def _save_ai_plugin_address(self, data):
        """POST /api/config/visual-model {plugin_url, api_key?}: set the
        AI plugin's address (Settings → Device Plugins).
        Validate first — GET <url>/health must speak the plugin contract and
        name plugin AI, and GET <url>/config with the pairing
        token (api_key if given, else the stored one) must answer 200 — and
        store nothing when that fails. "plugin_url": "" removes the plugin
        (visual_plugin_url and visual_plugin)."""
        url = data.get("plugin_url")
        if not isinstance(url, str):
            self.send_json_status(400, {"error": "plugin_url must be a string",
                                        "code": "invalid_request"})
            return
        status, body = _ai_plugin_address_op(url, data.get("api_key"))
        if status == 200:
            self.send_json(body)
        else:
            self.send_json_status(status, body)

    def _save_visual_model_config(self, data):
        provider = (data.get("provider") or "").strip().lower() if "provider" in data else None
        if provider is not None and provider not in ("local", "remote", "copilot"):
            self.send_json_status(400, {"error": "provider must be local, remote or copilot",
                                        "code": "invalid_request"})
            return
        cfg = load_config()
        was_legacy_copilot = legacy_copilot_selected(cfg)
        plugin_name = (data.get("plugin") or "").strip()
        legacy_shape = any(k in data for k in ("endpoint", "model_name", "api_key", "clear_api_key"))
        remote_keys = _plugin_client().REMOTE_KEYS
        new_shape = plugin_name or any(k in data for k in (
            "model", "copilot_model", "generate_token", "clear_token", "name", *remote_keys)) or (
            provider is not None and not legacy_shape)
        plugin_config = None
        if legacy_shape and provider in ("copilot", "remote"):
            self.send_json_status(400, {"error": COPILOT_MOVED_MESSAGE, "code": "invalid_request"})
            return
        if new_shape and not legacy_shape:
            pc = _plugin_client()
            if plugin_name and plugin_name != pc.AI_PLUGIN_NAME:
                self.send_json_status(400, {"error": f"plugin must be {pc.AI_PLUGIN_NAME}",
                                            "code": "invalid_request"})
                return
            try:
                _, client = ai_plugin_client(cfg)
            except pc.PluginError as e:
                self.send_json_status(400, {"error": e.message, "code": e.code})
                return
            name = client.name
            changes = []
            if "name" in data:
                # Rename (PLUGIN_API.md): only a plugin whose /health says
                # renamable: true gets POST /config {name}; a name another
                # registered row already uses is refused before any call.
                # It goes first, so a refused name sends nothing else.
                if not self._admin_required():
                    return
                new_name = data.get("name")
                problem = pc.plugin_name_problem(new_name)
                if problem:
                    self.send_json_status(400, {"error": problem[0], "code": problem[1]})
                    return
                try:
                    health = client.health(timeout=5)
                except pc.PluginError as e:
                    self._send_plugin_error(e)
                    return
                current, _default, renamable = pc.plugin_names(health.get("plugin"))
                if not renamable:
                    self.send_json_status(400, {"error": f"{current or name} can't be renamed "
                                                         "(its /health doesn't say renamable: true)",
                                                "code": "not_renamable"})
                    return
                if new_name != current:  # the current name is a no-op
                    taken = rename_collision(new_name, pc.AI_PLUGIN_NAME, cfg)
                    if taken:
                        self.send_json_status(400, {"error": taken, "code": "name_taken"})
                        return
                    changes.append({"name": new_name})
            for field in ("model", "copilot_model"):
                if field in data:
                    value = (data.get(field) or "").strip()
                    if not value:
                        self.send_json_status(400, {"error": f"{field} must not be empty",
                                                    "code": "invalid_request"})
                        return
                    changes.append({field: value})
            # The remote server's settings go to the plugin in ONE request, so
            # it can validate remote_url with a remote_api_key sent alongside.
            remote = {}
            for field in remote_keys:
                if field not in data:
                    continue
                value = data[field]
                if field == "remote_resize":
                    if not isinstance(value, bool):
                        self.send_json_status(400, {"error": "remote_resize must be true or false",
                                                    "code": "invalid_request"})
                        return
                elif field == "remote_api_key":
                    if value is not None and not isinstance(value, str):
                        self.send_json_status(400, {"error": "remote_api_key must be a string or null",
                                                    "code": "invalid_request"})
                        return
                    value = value.strip() if isinstance(value, str) else None
                    value = value or None  # "" and null both remove the key
                else:
                    if not isinstance(value, str):
                        self.send_json_status(400, {"error": f"{field} must be a string",
                                                    "code": "invalid_request"})
                        return
                    value = value.strip()
                remote[field] = value
            if remote:
                changes.append(remote)
            if provider is not None:
                changes.append({"provider": provider})
            if data.get("generate_token"):
                changes.append({"generate": True})
            for change in changes:
                try:
                    plugin_config, new_token = pc.ai_save_config(client, change)
                except pc.PluginError as e:
                    # Earlier changes of this save already reached the plugin;
                    # nothing more is written locally.
                    self._send_plugin_error(e)
                    return
                if "generate" in change:
                    if not new_token:
                        self.send_json_status(502, {"error": "the plugin returned no new token",
                                                    "code": "bad_response"})
                        return
                    cfg["visual_api_key"] = new_token
                    client.token = new_token
                    print("pairing token rotated; shown by the plugin once", file=sys.stderr, flush=True)
            cfg["visual_plugin"] = name
            # The viewer always calls the plugin; "local" here means "through
            # the AI plugin" — the plugin itself decides local, remote or Copilot.
            cfg["visual_provider"] = "local"
            if was_legacy_copilot:
                log_deprecation('config.json visual_provider "copilot" was replaced; '
                                "the AI plugin now decides between its local model and Copilot")
            cfg.pop("copilot_model", None)
            for legacy_key in ("visual_endpoint", "visual_model"):
                if cfg.pop(legacy_key, None) is not None:
                    log_deprecation(
                        f"config.json key {legacy_key} was dropped; the AI "
                        "plugin now owns the vision endpoint and models")
            if data.get("clear_token"):
                cfg.pop("visual_api_key", None)
            _PLUGIN_SELECTED_CACHE.pop(name, None)
        else:
            # Old shape: works exactly as before for the local endpoint.
            cfg["visual_provider"] = "local"
            if "endpoint" in data or "model_name" in data:
                log_deprecation(
                    "saving visual_endpoint/visual_model for the local provider is deprecated; "
                    "Settings → Device Plugins now selects a model on the AI plugin")
            if "endpoint" in data:
                cfg["visual_endpoint"] = (data.get("endpoint") or "").strip()
            if "model_name" in data:
                cfg["visual_model"] = (data.get("model_name") or "").strip()
            key_val = (data.get("api_key") or "").strip()
            if key_val:
                cfg["visual_api_key"] = key_val
            elif data.get("clear_api_key"):
                cfg.pop("visual_api_key", None)
        save_config(cfg)
        plugin = visual_plugin_name(cfg)
        out = {
            "provider": plugin_config["provider"] if plugin_config else "local",
            "plugin": plugin,
            "plugin_url": plugin_base_url(plugin),
            "model_name": plugin_selected(plugin) if plugin else cfg.get("visual_model", ""),
            "endpoint": cfg.get("visual_endpoint", ""),
            "token": token_info(ai_pairing_token(cfg)),
            "has_api_key": bool(ai_pairing_token(cfg)),
            "saved": True,
        }
        if plugin_config:
            out["config"] = plugin_config
        self.send_json(out)

    def test_visual_model(self):
        """Proxy a test chat completions request to the configured visual model endpoint."""
        import urllib.request
        import urllib.error

        body = self._body()
        try:
            request = json.loads(body or b"{}")
        except ValueError:
            self.send_json_status(400, {"error": "Invalid JSON"})
            return
        if not isinstance(request, dict):
            self.send_json_status(400, {"error": "Invalid JSON: expected an object"})
            return
        # The AI plugin routes the request to its active provider (local or Copilot).
        endpoint, api_key, default_model = vision_settings()

        if not endpoint:
            self.send_json({"error": "No endpoint configured"})
            return

        try:
            data = json.loads(body)
            # Fill in model from config if not in request
            model = data.get("model") or default_model
            if not model:
                self.send_json({"error": "No model name provided"})
                return
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = "Bearer " + api_key
            req = urllib.request.Request(
                sec.check_http_url(endpoint),
                data=body,
                headers=headers,
                method="POST",
            )
            # Long enough for a model that has to load into memory first.
            with urllib.request.urlopen(req, timeout=120) as resp:  # nosec B310
                resp_data = json.loads(resp.read())
                # Strip streaming tokens for cleaner display
                if isinstance(resp_data, dict):
                    resp_data = {k: v for k, v in resp_data.items() if k not in ("usage", "system_fingerprint")}
                self.send_json({"ok": True, "status": resp.status, "response": resp_data})
        except urllib.error.HTTPError as e:
            err_body = e.read().decode()
            self.send_json({"ok": False, "status": e.code, "error": err_body})
        except Exception as e:
            self.send_json({"ok": False, "error": str(e)})

    def get_run_status(self):
        """Return summary of active runs, queued tests, and run-level details."""
        idx_pat = re.compile(r"^run_(\d+)$")
        active_runs = 0
        active_tests = 0
        queued_tests = 0
        details = []

        for d in TEST_DIR.iterdir():
            if not d.is_dir():
                continue
            name = d.name
            m = idx_pat.match(name)
            if not m:
                continue

            meta = get_run_metadata(name)
            running = _is_running(name)

            if not running:
                continue

            active_runs += 1
            run_active = 0
            run_queued = 0
            run_tests = []
            run_phase = ""

            pf = d / "pending_tests.json"
            if pf.exists():
                try:
                    pt = json.loads(pf.read_text())
                    progress = pt.get("progress", {})
                    run_phase = progress.get("phase", "")
                    for t in pt.get("tests", []):
                        tstatus = t.get("status", "pending")
                        run_tests.append({
                            "name": t.get("name", ""),
                            "status": tstatus,
                        })
                        if tstatus == "running":
                            run_active += 1
                        elif tstatus == "pending":
                            run_queued += 1
                except Exception:
                    pass

            active_tests += run_active
            queued_tests += run_queued

            details.append({
                "run": name,
                "is_running": running,
                "active_steps": run_active,
                "queued_tests": run_queued,
                "phase": run_phase,
                "tests": run_tests,
            })

        return {
            "active_runs": active_runs,
            "active_tests": active_tests,
            "queued_tests": queued_tests,
            "details": details,
        }

    # ─── Shared CSS & JS template string for all pages ───

# ─── Colour themes (Settings → Configuration → Appearance) ───
# "dark" and "light" are the MonkeyTester palettes in SHARED_CSS. The others
# are common editor themes mapped onto the same tokens: each keeps its own
# accent and status colours, but any colour that missed WCAG 4.5:1 on the
# theme's backgrounds had only its lightness moved until it passed, and every
# accent stays clearly apart from PASS/FAIL (ThemeRegistryTests). "pair" is
# the opposite-mode theme of the same family (the login page's toggle).
THEMES = {
    "dark": {"label": "MonkeyTester Dark", "mode": "dark", "pair": "light"},
    "light": {"label": "MonkeyTester Light", "mode": "light", "pair": "dark"},
    "catppuccin-latte": {"label": "Catppuccin Latte", "mode": "light", "pair": "catppuccin-mocha", "vars": {
        "--bg": "#eff1f5", "--surface": "#e6e9ef", "--card": "#dce0e8", "--card-hover": "#ccd0da",
        "--text": "#4c4f69", "--text-muted": "#5e6175", "--accent": "#7f31e1", "--accent-dim": "#d5c3f3",
        "--acid": "#8839ef", "--on-acid": "#eff1f5", "--border": "#bcc0cc", "--border-strong": "#4c4f69",
        "--shadow": "#4c4f69", "--grid": "rgba(76,79,105,0.045)", "--pass": "#1e7105", "--fail": "#c50032",
        "--running": "#1357dd", "--warn": "#8f5300", "--pass-bg": "rgba(30,113,5,0.12)", "--fail-bg": "rgba(197,0,50,0.1)",
        "--skip": "#5e6175", "--skip-bg": "rgba(94,97,117,0.15)", "--on-status": "#ffffff", "--pop": "#8839ef",
        "--brand-2": "#c50032",
    }},
    "catppuccin-frappe": {"label": "Catppuccin Frappé", "mode": "dark", "pair": "catppuccin-latte", "vars": {
        "--bg": "#303446", "--surface": "#292c3c", "--card": "#414559", "--card-hover": "#51576d",
        "--text": "#c6d0f5", "--text-muted": "#adb5d5", "--accent": "#d0a5ec", "--accent-dim": "#524b69",
        "--acid": "#ca9ee6", "--on-acid": "#303446", "--border": "#51576d", "--border-strong": "#c6d0f5",
        "--shadow": "#c6d0f5", "--grid": "rgba(198,208,245,0.035)", "--pass": "#a6d189", "--fail": "#fb9b9c",
        "--running": "#98b5f8", "--warn": "#e5c890", "--pass-bg": "rgba(166,209,137,0.15)", "--fail-bg": "rgba(251,155,156,0.15)",
        "--skip": "#adb5d5", "--skip-bg": "rgba(173,181,213,0.15)", "--on-status": "#303446", "--pop": "#ca9ee6",
        "--brand-2": "#fb9b9c",
    }},
    "catppuccin-macchiato": {"label": "Catppuccin Macchiato", "mode": "dark", "pair": "catppuccin-latte", "vars": {
        "--bg": "#24273a", "--surface": "#1e2030", "--card": "#363a4f", "--card-hover": "#494d64",
        "--text": "#cad3f5", "--text-muted": "#a5adcb", "--accent": "#c6a0f6", "--accent-dim": "#484263",
        "--acid": "#c6a0f6", "--on-acid": "#24273a", "--border": "#494d64", "--border-strong": "#cad3f5",
        "--shadow": "#cad3f5", "--grid": "rgba(202,211,245,0.035)", "--pass": "#a6da95", "--fail": "#ee8998",
        "--running": "#8aadf4", "--warn": "#eed49f", "--pass-bg": "rgba(166,218,149,0.15)", "--fail-bg": "rgba(238,137,152,0.15)",
        "--skip": "#a5adcb", "--skip-bg": "rgba(165,173,203,0.15)", "--on-status": "#24273a", "--pop": "#c6a0f6",
        "--brand-2": "#ee8998",
    }},
    "catppuccin-mocha": {"label": "Catppuccin Mocha", "mode": "dark", "pair": "catppuccin-latte", "vars": {
        "--bg": "#1e1e2e", "--surface": "#181825", "--card": "#313244", "--card-hover": "#45475a",
        "--text": "#cdd6f4", "--text-muted": "#a6adc8", "--accent": "#cba6f7", "--accent-dim": "#443c5a",
        "--acid": "#cba6f7", "--on-acid": "#1e1e2e", "--border": "#45475a", "--border-strong": "#cdd6f4",
        "--shadow": "#cdd6f4", "--grid": "rgba(205,214,244,0.035)", "--pass": "#a6e3a1", "--fail": "#f38ba8",
        "--running": "#89b4fa", "--warn": "#f9e2af", "--pass-bg": "rgba(166,227,161,0.15)", "--fail-bg": "rgba(243,139,168,0.15)",
        "--skip": "#a6adc8", "--skip-bg": "rgba(166,173,200,0.15)", "--on-status": "#1e1e2e", "--pop": "#cba6f7",
        "--brand-2": "#f38ba8",
    }},
    "dracula": {"label": "Dracula", "mode": "dark", "pair": "light", "vars": {
        "--bg": "#282a36", "--surface": "#21222c", "--card": "#343746", "--card-hover": "#44475a",
        "--text": "#f8f8f2", "--text-muted": "#a3acd0", "--accent": "#bd93f9", "--accent-dim": "#494161",
        "--acid": "#bd93f9", "--on-acid": "#282a36", "--border": "#44475a", "--border-strong": "#f8f8f2",
        "--shadow": "#f8f8f2", "--grid": "rgba(248,248,242,0.035)", "--pass": "#50fa7b", "--fail": "#ff7a75",
        "--running": "#8be9fd", "--warn": "#f1fa8c", "--pass-bg": "rgba(80,250,123,0.15)", "--fail-bg": "rgba(255,122,117,0.15)",
        "--skip": "#a3acd0", "--skip-bg": "rgba(163,172,208,0.15)", "--on-status": "#282a36", "--pop": "#bd93f9",
        "--brand-2": "#ff7a75",
    }},
    "nord": {"label": "Nord", "mode": "dark", "pair": "light", "vars": {
        "--bg": "#2e3440", "--surface": "#3b4252", "--card": "#3b4252", "--card-hover": "#434c5e",
        "--text": "#eceff4", "--text-muted": "#d8dee9", "--accent": "#95b4d2", "--accent-dim": "#404c5c",
        "--acid": "#81a1c1", "--on-acid": "#2e3440", "--border": "#4c566a", "--border-strong": "#eceff4",
        "--shadow": "#eceff4", "--grid": "rgba(236,239,244,0.035)", "--pass": "#a3be8c", "--fail": "#ee999f",
        "--running": "#c9a5c2", "--warn": "#ebcb8b", "--pass-bg": "rgba(163,190,140,0.15)", "--fail-bg": "rgba(238,153,159,0.15)",
        "--skip": "#d8dee9", "--skip-bg": "rgba(216,222,233,0.15)", "--on-status": "#2e3440", "--pop": "#81a1c1",
        "--brand-2": "#ee999f",
    }},
    "gruvbox-dark": {"label": "Gruvbox Dark", "mode": "dark", "pair": "gruvbox-light", "vars": {
        "--bg": "#282828", "--surface": "#1d2021", "--card": "#3c3836", "--card-hover": "#504945",
        "--text": "#ebdbb2", "--text-muted": "#b1a28e", "--accent": "#8aab9e", "--accent-dim": "#3c4441",
        "--acid": "#83a598", "--on-acid": "#282828", "--border": "#504945", "--border-strong": "#ebdbb2",
        "--shadow": "#ebdbb2", "--grid": "rgba(235,219,178,0.035)", "--pass": "#b8bb26", "--fail": "#ff7d66",
        "--running": "#da8ea3", "--warn": "#fabd2f", "--pass-bg": "rgba(184,187,38,0.15)", "--fail-bg": "rgba(255,125,102,0.15)",
        "--skip": "#b1a28e", "--skip-bg": "rgba(177,162,142,0.15)", "--on-status": "#282828", "--pop": "#83a598",
        "--brand-2": "#ff7d66",
    }},
    "gruvbox-light": {"label": "Gruvbox Light", "mode": "light", "pair": "gruvbox-dark", "vars": {
        "--bg": "#fbf1c7", "--surface": "#f9f5d7", "--card": "#ebdbb2", "--card-hover": "#d5c4a1",
        "--text": "#3c3836", "--text-muted": "#685d53", "--accent": "#076678", "--accent-dim": "#beceb3",
        "--acid": "#076678", "--on-acid": "#fbf1c7", "--border": "#d5c4a1", "--border-strong": "#3c3836",
        "--shadow": "#3c3836", "--grid": "rgba(60,56,54,0.045)", "--pass": "#676200", "--fail": "#9d0006",
        "--running": "#8f3f71", "--warn": "#885400", "--pass-bg": "rgba(103,98,0,0.12)", "--fail-bg": "rgba(157,0,6,0.1)",
        "--skip": "#685d53", "--skip-bg": "rgba(104,93,83,0.15)", "--on-status": "#ffffff", "--pop": "#076678",
        "--brand-2": "#9d0006",
    }},
    "solarized-dark": {"label": "Solarized Dark", "mode": "dark", "pair": "solarized-light", "vars": {
        "--bg": "#002b36", "--surface": "#00212b", "--card": "#073642", "--card-hover": "#0a4252",
        "--text": "#93a1a1", "--text-muted": "#8c9d9f", "--accent": "#8d94e1", "--accent-dim": "#183a55",
        "--acid": "#6c71c4", "--on-acid": "#000000", "--border": "#0a4252", "--border-strong": "#93a1a1",
        "--shadow": "#93a1a1", "--grid": "rgba(147,161,161,0.035)", "--pass": "#90a426", "--fail": "#fe6a5e",
        "--running": "#4aa1e4", "--warn": "#bf9427", "--pass-bg": "rgba(144,164,38,0.15)", "--fail-bg": "rgba(254,106,94,0.15)",
        "--skip": "#8c9d9f", "--skip-bg": "rgba(140,157,159,0.15)", "--on-status": "#002b36", "--pop": "#6c71c4",
        "--brand-2": "#fe6a5e",
    }},
    "solarized-light": {"label": "Solarized Light", "mode": "light", "pair": "solarized-dark", "vars": {
        "--bg": "#fdf6e3", "--surface": "#fffbf0", "--card": "#eee8d5", "--card-hover": "#e4ddc8",
        "--text": "#546a70", "--text-muted": "#556971", "--accent": "#5c60ac", "--accent-dim": "#d9d5db",
        "--acid": "#6c71c4", "--on-acid": "#000000", "--border": "#d6cfb8", "--border-strong": "#546a70",
        "--shadow": "#546a70", "--grid": "rgba(84,106,112,0.045)", "--pass": "#5e6e00", "--fail": "#c62524",
        "--running": "#086ba8", "--warn": "#856100", "--pass-bg": "rgba(94,110,0,0.12)", "--fail-bg": "rgba(198,37,36,0.1)",
        "--skip": "#556971", "--skip-bg": "rgba(85,105,113,0.15)", "--on-status": "#ffffff", "--pop": "#6c71c4",
        "--brand-2": "#c62524",
    }},
    "tokyo-night": {"label": "Tokyo Night", "mode": "dark", "pair": "light", "vars": {
        "--bg": "#1a1b26", "--surface": "#16161e", "--card": "#24283b", "--card-hover": "#292e42",
        "--text": "#c0caf5", "--text-muted": "#a9b1d6", "--accent": "#bb9af7", "--accent-dim": "#3d3754",
        "--acid": "#bb9af7", "--on-acid": "#1a1b26", "--border": "#3b4261", "--border-strong": "#c0caf5",
        "--shadow": "#c0caf5", "--grid": "rgba(192,202,245,0.035)", "--pass": "#9ece6a", "--fail": "#f7768e",
        "--running": "#7aa2f7", "--warn": "#e0af68", "--pass-bg": "rgba(158,206,106,0.15)", "--fail-bg": "rgba(247,118,142,0.15)",
        "--skip": "#a9b1d6", "--skip-bg": "rgba(169,177,214,0.15)", "--on-status": "#1a1b26", "--pop": "#bb9af7",
        "--brand-2": "#f7768e",
    }},
    "one-dark": {"label": "One Dark", "mode": "dark", "pair": "light", "vars": {
        "--bg": "#282c34", "--surface": "#21252b", "--card": "#2c313c", "--card-hover": "#3b4048",
        "--text": "#abb2bf", "--text-muted": "#9da5b4", "--accent": "#c97ce0", "--accent-dim": "#4b3d59",
        "--acid": "#c678dd", "--on-acid": "#282c34", "--border": "#3e4451", "--border-strong": "#abb2bf",
        "--shadow": "#abb2bf", "--grid": "rgba(171,178,191,0.035)", "--pass": "#98c379", "--fail": "#ea7981",
        "--running": "#61afef", "--warn": "#e5c07b", "--pass-bg": "rgba(152,195,121,0.15)", "--fail-bg": "rgba(234,121,129,0.15)",
        "--skip": "#9da5b4", "--skip-bg": "rgba(157,165,180,0.15)", "--on-status": "#282c34", "--pop": "#c678dd",
        "--brand-2": "#ea7981",
    }},
    "github-dark": {"label": "GitHub Dark", "mode": "dark", "pair": "github-light", "vars": {
        "--bg": "#0d1117", "--surface": "#010409", "--card": "#161b22", "--card-hover": "#1c2128",
        "--text": "#e6edf3", "--text-muted": "#8d96a0", "--accent": "#58a6ff", "--accent-dim": "#1e324a",
        "--acid": "#58a6ff", "--on-acid": "#0d1117", "--border": "#30363d", "--border-strong": "#e6edf3",
        "--shadow": "#e6edf3", "--grid": "rgba(230,237,243,0.035)", "--pass": "#3fb950", "--fail": "#f85149",
        "--running": "#a371f7", "--warn": "#d29922", "--pass-bg": "rgba(63,185,80,0.15)", "--fail-bg": "rgba(248,81,73,0.15)",
        "--skip": "#8d96a0", "--skip-bg": "rgba(141,150,160,0.15)", "--on-status": "#0d1117", "--pop": "#58a6ff",
        "--brand-2": "#f85149",
    }},
    "github-light": {"label": "GitHub Light", "mode": "light", "pair": "github-dark", "vars": {
        "--bg": "#ffffff", "--surface": "#f6f8fa", "--card": "#f6f8fa", "--card-hover": "#eaeef2",
        "--text": "#1f2328", "--text-muted": "#59636e", "--accent": "#0969da", "--accent-dim": "#c2daf6",
        "--acid": "#0969da", "--on-acid": "#ffffff", "--border": "#d0d7de", "--border-strong": "#1f2328",
        "--shadow": "#1f2328", "--grid": "rgba(31,35,40,0.045)", "--pass": "#1a7f37", "--fail": "#d1242f",
        "--running": "#8250df", "--warn": "#986600", "--pass-bg": "rgba(26,127,55,0.12)", "--fail-bg": "rgba(209,36,47,0.1)",
        "--skip": "#59636e", "--skip-bg": "rgba(89,99,110,0.15)", "--on-status": "#ffffff", "--pop": "#0969da",
        "--brand-2": "#d1242f",
    }},
}


def theme_css():
    """One `:root[data-theme=<id>]` block per extra theme (not dark/light,
    which live in SHARED_CSS)."""
    out = []
    for key, theme in THEMES.items():
        if "vars" not in theme:
            continue
        body = "\n".join(f"    {name}: {value};" for name, value in theme["vars"].items())
        # color-scheme themes the native parts (dropdown lists, scrollbars).
        out.append(f'/* {theme["label"]} */\n:root[data-theme="{key}"] {{\n'
                   f'    color-scheme: {theme["mode"]};\n{body}\n}}')
    return "\n".join(out) + "\n"


THEMES_CSS = theme_css()


def saved_theme():
    """The saved theme id, falling back to dark for a missing/unknown value."""
    theme = load_config().get("theme", "dark")
    return theme if theme in THEMES else "dark"


def theme_info(theme):
    """GET/POST /api/theme answer: the theme plus its mode, pair and the list
    the Settings dropdown renders."""
    return {"theme": theme, "mode": THEMES[theme]["mode"], "pair": THEMES[theme]["pair"],
            "themes": [{"id": k, "label": v["label"], "mode": v["mode"]} for k, v in THEMES.items()]}


SHARED_CSS = r"""
/* Palette shared with the MonkeyTester website: ink, bone and orange.
   Dark is the default; light (Settings → Configuration) is the bone-paper version.
   --accent is the text-safe accent; --acid is the fill colour, with --on-acid
   as the text drawn on it. PASS keeps its own green so it never reads as
   "accent". */
:root {
    color-scheme: dark;
    --bg: #060606;
    --surface: #0e0e0e;
    --card: #161616;
    --card-hover: #1f1f1f;
    --accent: #ff6a00;
    --accent-dim: #2a1400;
    --acid: #ff6a00;
    --on-acid: #060606;
    --text: #efece4;
    --text-muted: #a5a298;
    --border: #2e2e2e;
    --border-strong: #efece4;
    --shadow: #efece4;
    --grid: rgba(239,236,228,0.035);
    --pass: #3fb950;
    --pass-bg: rgba(63,185,80,0.15);
    --fail: #ff1f4f;
    --fail-bg: rgba(255,31,79,0.15);
    --skip: #a5a298;
    --skip-bg: rgba(165,162,152,0.15);
    --running: #60a5fa;
    --warn: #ffd400;
    --on-status: #060606;
    --pop: #ff6a00;
    --brand-2: #ff1f4f;
}
/* Light theme (opt-in via Settings → Appearance → Theme) */
:root[data-theme="light"] {
    color-scheme: light;
    --bg: #efece4;
    --surface: #f7f5ef;
    --card: #e4e0d5;
    --card-hover: #d9d4c7;
    --accent: #9a3d00;
    --accent-dim: #ffd9bf;
    --acid: #ff6a00;
    --on-acid: #0b0b0b;
    --text: #0b0b0b;
    --text-muted: #5c5950;
    --border: #c9c4b6;
    --border-strong: #0b0b0b;
    --shadow: #0b0b0b;
    --grid: rgba(11,11,11,0.045);
    --pass: #136c2e;
    --pass-bg: rgba(19,108,46,0.12);
    --fail: #b3083a;
    --fail-bg: rgba(179,8,58,0.1);
    --skip: #5c5950;
    --skip-bg: rgba(92,89,80,0.15);
    --running: #1d5fd6;
    --warn: #7a5e00;
    --on-status: #ffffff;
    --pop: #ff6a00;
    --brand-2: #b3083a;
}
* { margin: 0; padding: 0; box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif; background: var(--bg); color: var(--text); }
.container { max-width: 1600px; margin: 0 auto; padding: 20px 24px; }
.site-header { padding: 16px 0; border-bottom: 1px solid var(--border); margin-bottom: 16px; display: flex; align-items: center; gap: 16px; flex-wrap: wrap; }
h1 { font-size: 1.3rem; font-weight: 600; background: linear-gradient(135deg, var(--accent), var(--brand-2)); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
.site-brand { flex-shrink: 0; }
.site-brand a { color: inherit; text-decoration: none; }
:root { --nav-width: 220px; }
:root[data-nav-collapsed="true"] { --nav-width: 60px; }
body:has(#site-nav) { padding-left: var(--nav-width); }
.site-nav { position: fixed; inset: 0 auto 0 0; z-index: 100; width: var(--nav-width); display: flex; flex-direction: column; gap: 4px; padding: 12px 10px; background: var(--surface); border-right: 1px solid var(--border); }
.site-nav-spacer { flex: 1; }
.site-nav-link { display: flex; align-items: center; gap: 12px; width: 100%; min-height: 40px; padding: 8px 10px; background: none; border: 0; border-radius: 6px; color: var(--text-muted); font: inherit; font-size: 0.85rem; text-align: left; text-decoration: none; white-space: nowrap; cursor: pointer; transition: background 0.15s, color 0.15s; }
.site-nav-link:hover { background: var(--card); color: var(--text); }
.site-nav-link:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; }
.site-nav-link[aria-current="page"], .site-nav-link.has-current { background: var(--card); color: var(--accent); font-weight: 500; }
.site-nav-icon { width: 20px; height: 20px; flex-shrink: 0; fill: none; stroke: currentColor; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round; }
.site-nav-label { overflow: hidden; text-overflow: ellipsis; }
:root[data-nav-collapsed="true"] .site-nav > * > .site-nav-label,
:root[data-nav-collapsed="true"] .site-nav-settings > a > .site-nav-label { display: none; }
.site-nav-settings { position: relative; }
/* Submenu: a flyout to the right of the sidebar on hover or keyboard focus. */
.site-nav-submenu { display: none; flex-direction: column; gap: 2px; position: absolute; left: calc(100% + 10px); bottom: 0; min-width: 190px; padding: 6px; background: var(--surface); border: 1px solid var(--border); border-radius: 8px; box-shadow: 0 6px 20px rgba(0,0,0,0.35); }
.site-nav-settings:hover .site-nav-submenu, .site-nav-settings:focus-within .site-nav-submenu { display: flex; }
/* Touch screens can't hover, so keep it open on its own pages to reach Device Config. */
@media (hover: none) { .site-nav-settings.in-section .site-nav-submenu { display: flex; } }
/* Invisible bridge so the pointer can cross the gap without closing the flyout. */
.site-nav-submenu::before { content: ''; position: absolute; top: 0; bottom: 0; left: -12px; width: 12px; }
/* Selecting an item collapses the flyout (data-submenu-dismissed is set by
   the nav JS on click and persists across pages until the pointer re-enters
   the Settings block or Settings itself is clicked again). */
:root[data-submenu-dismissed="true"] .site-nav-settings .site-nav-submenu { display: none; }
/* In-view back button (MT_NATIVE_BACK pages only): a floating arrow just
   right of the menu column, at the top-left of the page content itself.
   On the home page there is nothing to go back to, so it renders greyed
   out and disabled instead of being hidden. */
.mt-back-btn { position: fixed; top: 12px; left: calc(var(--nav-width) + 14px); z-index: 101; width: 36px; height: 36px; border-radius: 50%; display: flex; align-items: center; justify-content: center; background: var(--surface); border: 1px solid var(--border); box-shadow: 0 4px 12px rgba(0,0,0,0.3); color: var(--text-muted); cursor: pointer; transition: background 0.15s, color 0.15s; }
.mt-back-btn:hover { background: var(--card); color: var(--text); }
.mt-back-btn:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.mt-back-btn svg { width: 20px; height: 20px; fill: none; stroke: currentColor; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round; }
.mt-back-btn[disabled] { opacity: 0.45; cursor: default; box-shadow: none; }
.mt-back-btn[disabled]:hover { background: var(--surface); color: var(--text-muted); }
body:has(#mt-back-btn) .site-brand { margin-left: 50px; }
.header-actions { margin-left: auto; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.page-title { margin-bottom: 16px; font-size: 1.1rem; font-weight: 600; }
.breadcrumb { font-size: 0.85rem; margin: 0 0 16px; }
.breadcrumb span { cursor: pointer; color: var(--accent); }
.breadcrumb span:hover { text-decoration: underline; }
.breadcrumb .sep { color: var(--text-muted); margin: 0 6px; }
@media (max-width: 700px) {
    /* Small screens always get the icon rail, so content keeps its width. */
    :root { --nav-width: 60px; }
    .site-nav > * > .site-nav-label, .site-nav-settings > a > .site-nav-label { display: none; }
    #site-nav-toggle { display: none; }
    .header-actions { margin-left: 0; }
}

/* Run list (index.html) */
.run-list { display: flex; flex-direction: column; gap: 6px; }
.run-item { background: var(--surface); padding: 12px 16px; border-radius: 8px; cursor: pointer; display: flex; justify-content: space-between; align-items: center; border: 1px solid var(--border); transition: border-color 0.15s; }
.run-item:hover { border-color: var(--accent); }
.run-info { display: flex; flex-direction: column; gap: 2px; }
.run-id { font-weight: 600; font-size: 0.95rem; }
.run-date { font-size: 0.75rem; color: var(--text-muted); white-space: nowrap; }
.run-sub { display: flex; align-items: center; gap: 8px; }
.run-branch { font-size: 0.75rem; color: var(--accent); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; white-space: nowrap; }
.run-badge { flex-shrink: 0; }

/* Metadata & stats */
.run-meta-bar { background: var(--surface); padding: 10px 16px; border-radius: 8px; margin-bottom: 12px; display: flex; gap: 20px; flex-wrap: wrap; border: 1px solid var(--border); align-items: center; }
.run-meta-item { font-size: 0.8rem; color: var(--text-muted); }
.run-meta-item b { color: var(--accent); }

/* Shared secondary button (header actions, logs, etc.) */
.btn-secondary { background: var(--surface); border: 1px solid var(--border); color: var(--text); padding: 4px 8px; border-radius: 4px; font-size: 0.8rem; cursor: pointer; }
.btn-secondary:hover { background: var(--card); }

.stats-bar { display: flex; gap: 10px; margin-bottom: 14px; flex-wrap: wrap; }
.stat-item { background: var(--surface); padding: 6px 14px; border-radius: 6px; font-size: 0.85rem; border: 1px solid var(--border); }
.stat-item .count { font-weight: 700; }
.stat-item.pass .count { color: var(--pass); }
.stat-item.fail .count { color: var(--fail); }
.stat-item.total .count { color: var(--accent); }

/* Test panel layout */
.tests-panel { min-width: 0; }
.run-summary { grid-column: 1 / -1; }

/* Logs page */
.logs-full { margin-top: 8px; }
.logs-content {
    background: var(--surface); color: var(--text); font-family: var(--mono);
    font-size: 0.72rem; padding: 12px; border-radius: 8px;
    max-height: 80vh; overflow-y: auto; border: 1px solid var(--border);
    margin-top: 8px; width: 100%; white-space: pre-wrap; word-break: break-all;
}

.tests-main { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; min-height: 60vh; }

/* Video panel (inside tests-main, right column) */
.video-panel { align-self: start; position: sticky; top: 20px; }
.video-section { margin-top: 16px; display: block; }
.video-container { background: #000; border-radius: 10px; overflow: hidden; border: 1px solid var(--border); display: block; width: 100%; }
/* Standard 16:8 video box: every recording renders at one fixed height and
   width = 2 x height; the black background letterboxes sources of any aspect. */
.video-container video { width: 100%; aspect-ratio: 16 / 8; height: auto; display: block; background: #000; }

.test-body-layout { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
.test-content { min-width: 0; }

/* Test cases list */
.tests-list { display: flex; flex-direction: column; gap: 12px; }
.test-case { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; overflow: visible; }
.test-case-header { display: flex; justify-content: space-between; align-items: center; padding: 12px 16px; background: var(--card); border-bottom: 1px solid var(--border); }
.test-case-name { font-weight: 600; font-size: 0.95rem; }
.badge { display: inline-block; padding: 3px 10px; border-radius: 20px; font-size: 0.7rem; font-weight: 700; letter-spacing: 0.5px; }
.badge.pass { background: var(--pass-bg); color: var(--pass); border: 1px solid color-mix(in srgb, var(--pass) 30%, transparent); }
.badge.fail { background: var(--fail-bg); color: var(--fail); border: 1px solid color-mix(in srgb, var(--fail) 30%, transparent); }
.badge.skip { background: var(--skip-bg); color: var(--skip); border: 1px solid color-mix(in srgb, var(--skip) 30%, transparent); }
.badge.running {
    background: color-mix(in srgb, var(--running) 20%, transparent);
    color: var(--running);
    border: 1px solid color-mix(in srgb, var(--running) 50%, transparent);
    animation: pulse-running 1.5s ease-in-out infinite;
}
@keyframes pulse-running {
    0%, 100% { box-shadow: 0 0 0 0 color-mix(in srgb, var(--running) 30%, transparent); }
    50% { box-shadow: 0 0 0 4px color-mix(in srgb, var(--running) 10%, transparent); }
}
.badge.error { background: var(--fail-bg); color: var(--fail); border: 1px solid color-mix(in srgb, var(--fail) 30%, transparent); }
.badge.unknown { background: color-mix(in srgb, var(--skip) 15%, transparent); color: var(--text-muted); border: 1px solid var(--border); }
.badge.cancelled { background: color-mix(in srgb, var(--skip) 15%, transparent); color: var(--text-muted); border: 1px dashed var(--border); }
.badge.unavailable { background: color-mix(in srgb, var(--warn) 15%, transparent); color: var(--warn); border: 1px dashed color-mix(in srgb, var(--warn) 50%, transparent); }
.setup-log-btn { display: inline-block; margin-top: 8px; padding: 4px 10px; border: 1px solid var(--border); border-radius: 6px; color: var(--accent); text-decoration: none; font-size: 0.85em; }
.setup-log-btn:hover { background: color-mix(in srgb, var(--accent) 10%, transparent); }
.badge.recording { background: color-mix(in srgb, var(--warn) 15%, transparent); color: var(--warn); border: 1px solid color-mix(in srgb, var(--warn) 40%, transparent); }
.snapshot-recording { color: var(--warn); font-weight: 600; }
.snapshot-result { margin-top: 6px; padding: 6px 8px; border: 1px solid var(--border); border-radius: 6px; }
.snapshot-result.match { border-color: color-mix(in srgb, var(--pass) 40%, transparent); }
.snapshot-result.mismatch, .snapshot-result.missing, .snapshot-result.error { border-color: color-mix(in srgb, var(--fail) 50%, transparent); }
.snapshot-result.recorded { border-color: color-mix(in srgb, var(--warn) 50%, transparent); }
.snapshot-head { display: flex; gap: 8px; align-items: baseline; font-size: 0.8rem; }
.snapshot-status { font-weight: 600; }
.snapshot-result.match .snapshot-status { color: var(--pass); }
.snapshot-result.mismatch .snapshot-status, .snapshot-result.missing .snapshot-status, .snapshot-result.error .snapshot-status { color: var(--fail); }
.snapshot-result.recorded .snapshot-status { color: var(--warn); }
.snapshot-class { font-family: monospace; color: var(--text-muted); }
.snapshot-message { font-size: 0.75rem; color: var(--text-muted); margin-top: 2px; word-break: break-word; }
.snapshot-panes { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; margin-top: 6px; }
.snapshot-pane { margin: 0; }
.snapshot-pane figcaption { font-size: 0.7rem; color: var(--text-muted); margin-bottom: 2px; }
.snapshot-pane img { width: 100%; border-radius: 4px; border: 1px solid var(--border); }
.snapshot-none { font-size: 0.7rem; color: var(--text-muted); padding: 12px 0; text-align: center; border: 1px dashed var(--border); border-radius: 4px; }
.step-layout { font-size: 0.75rem; margin-top: 2px; font-family: monospace; }
.step-layout.ok { color: var(--pass); }
.step-layout.bad { color: var(--fail); }

.test-case-body { padding: 14px 16px; }

/* Steps */
.steps-section { margin-bottom: 12px; }
.steps-section h3 { font-size: 0.75rem; font-weight: 600; color: var(--text-muted); text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 8px; }
.steps-list { display: flex; flex-direction: column; gap: 2px; }
.step-row { display: flex; align-items: flex-start; gap: 10px; padding: 6px 8px; border-radius: 4px; transition: background 0.1s; }
.step-row:hover { background: var(--card); }
.step-status { width: 8px; height: 8px; border-radius: 50%; margin-top: 5px; flex-shrink: 0; }
.step-status.pass { background: var(--pass); }
.step-status.fail { background: var(--fail); }
.step-status.skipped { background: var(--skip); }
.step-content { flex: 1; min-width: 0; }
.step-command { font-weight: 600; color: var(--accent); font-size: 0.8rem; }
.step-args { color: var(--text); font-size: 0.8rem; margin-top: 1px; }
.step-block { color: var(--text); font-size: 0.75rem; margin: 2px 0 0 0; padding: 4px 8px; background: var(--card); border-left: 2px solid var(--border); white-space: pre-wrap; word-break: break-word; }
.step-description { color: var(--text); font-size: 0.8rem; margin-top: 2px; }
.step-reason { color: var(--fail); font-style: italic; font-size: 0.75rem; margin-top: 2px; }

/* Test file view (Show test file) */
.source-details { margin-top: 12px; }
.source-details summary { cursor: pointer; color: var(--accent); font-size: 0.8rem; font-weight: 500; }
.source-label { margin-top: 8px; color: var(--text-muted); font-size: 0.72rem; font-weight: 600; }
.source-view { background: var(--bg); padding: 12px; border-radius: 6px; font-family: 'SF Mono', 'Fira Code', 'Consolas', monospace; font-size: 0.72rem; max-height: 300px; overflow: auto; margin-top: 4px; color: var(--text); border: 1px solid var(--border); line-height: 1.5; white-space: pre-wrap; }

/* Loading */
.loading { text-align: center; padding: 30px; color: var(--text-muted); font-size: 0.9rem; }

/* DL button */
.dl-btn { background: var(--surface); border: 1px solid var(--border); color: var(--text); padding: 5px 12px; border-radius: 6px; cursor: pointer; font-size: 0.75rem; margin-top: 8px; display: inline-flex; align-items: center; gap: 4px; text-decoration: none; transition: all 0.15s; }
.dl-btn:hover { border-color: var(--accent); color: var(--accent); }

/* Summary (logs.html) */
.summary { background: var(--surface); padding: 16px; border-radius: 8px; margin-bottom: 20px; white-space: pre-wrap; font-family: monospace; font-size: 0.82rem; word-break: break-word; border: 1px solid var(--border); }

/* Scrollbar */
::-webkit-scrollbar { width: 8px; height: 8px; }
::-webkit-scrollbar-track { background: var(--bg); }
::-webkit-scrollbar-thumb { background: var(--border); border-radius: 4px; }
::-webkit-scrollbar-thumb:hover { background: var(--text-muted); }



# ── Live stream page ──
.nav a { color: var(--text-muted); text-decoration: none; padding: 4px 12px; border-radius: 6px; font-size: 0.85rem; transition: all 0.15s; }
.nav a:hover, .nav a.active { color: var(--accent); background: var(--card); }

.stream-layout { display: grid; grid-template-columns: 280px 1fr; gap: 16px; }
.stream-controls { display: flex; flex-direction: column; gap: 12px; }
.stream-controls label { font-size: 0.8rem; font-weight: 600; color: var(--text-muted); text-transform: uppercase; letter-spacing: 0.5px; }
.stream-controls select { background: var(--surface); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 8px 12px; font-size: 0.9rem; width: 100%; cursor: pointer; }
.stream-controls select:focus { outline: none; border-color: var(--accent); }
.device-info { font-size: 0.75rem; color: var(--text-muted); padding: 8px 0; border-top: 1px solid var(--border); }
.stream-status { display: flex; align-items: center; gap: 8px; font-size: 0.85rem; padding: 8px 0; }
.status-dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; background: var(--text-muted); }
.status-dot.connected { background: var(--pass); box-shadow: 0 0 6px color-mix(in srgb, var(--pass) 40%, transparent); }
.status-dot.disconnected { background: var(--fail); }

.stream-viewport { display: flex; flex-direction: column; }
.stream-player { position: relative; background: #000; border-radius: 10px; overflow: hidden; border: 1px solid var(--border); width: 100%; aspect-ratio: 16 / 9; display: flex; align-items: center; justify-content: center; }
.stream-player video { width: 100%; height: auto; display: block; }
.stream-overlay { position: absolute; inset: 0; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 12px; background: rgba(0,0,0,0.7); color: var(--text-muted); font-size: 0.9rem; }
.overlay-spinner { width: 32px; height: 32px; border: 3px solid var(--border); border-top-color: var(--accent); border-radius: 50%; animation: spin 0.8s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
.stream-device-port { display: flex; flex-direction: column; gap: 4px; padding: 8px 0; border-top: 1px solid var(--border); }
.stream-device-port span { font-size: 0.8rem; color: var(--text); font-family: monospace; }
.stream-zoom-controls { margin-top: 10px; align-self: center; display: flex; align-items: center; gap: 8px; background: var(--surface); border: 1px solid var(--border); border-radius: 20px; padding: 4px 10px; }
.stream-zoom-controls button { background: var(--surface); border: 1px solid var(--border); color: var(--text); width: 24px; height: 24px; border-radius: 50%; cursor: pointer; font-size: 0.9rem; line-height: 1; display: flex; align-items: center; justify-content: center; padding: 0; }
.stream-zoom-controls button:hover:not(:disabled) { border-color: var(--accent); color: var(--accent); }
.stream-zoom-controls button:disabled { opacity: 0.4; cursor: default; }
.stream-zoom-controls span { font-size: 0.75rem; color: var(--text-muted); min-width: 36px; text-align: center; }

/* ── Brutalist layer: the MonkeyTester website's look ──
   Fonts are served by the viewer from fonts/ (no external requests).
   Corners are square everywhere; only spinners and the press-overlay
   markers stay round. Raised things get hard offset shadows, never blur:
   --pop is the orange accent in both themes. */
@font-face { font-family: "Anton"; src: url(/fonts/anton.woff2) format("woff2"); font-display: swap; }
@font-face { font-family: "Space Grotesk"; src: url(/fonts/space-grotesk.woff2) format("woff2"); font-weight: 300 700; font-display: swap; }
@font-face { font-family: "JetBrains Mono"; src: url(/fonts/jetbrains-mono.woff2) format("woff2"); font-weight: 100 800; font-display: swap; }
:root {
    --display: "Anton", Impact, "Arial Narrow", sans-serif;
    --sans: "Space Grotesk", system-ui, -apple-system, "Segoe UI", sans-serif;
    --mono: "JetBrains Mono", ui-monospace, Menlo, monospace;
}
body {
    font-family: var(--sans);
    background-image: linear-gradient(var(--grid) 1px, transparent 1px), linear-gradient(90deg, var(--grid) 1px, transparent 1px);
    background-size: 80px 80px;
}
::selection { background: var(--acid); color: var(--on-acid); }
*, *::before, *::after, ::-webkit-scrollbar-thumb { border-radius: 0 !important; }
.overlay-spinner, .live-stream-overlay .spinner, .press-tap, .press-tap::after,
.press-swipe::before, .press-swipe::after { border-radius: 50% !important; }
input, select, textarea, button { font-family: inherit; }
::-webkit-scrollbar-thumb { background: var(--text-muted); }
::-webkit-scrollbar-thumb:hover { background: var(--text); }
code, pre, kbd, samp, .logs-content, .source-view, .summary, .snapshot-class, .step-layout,
.run-branch, .stream-device-port span, .step-block, .step-command { font-family: var(--mono); }

/* Type */
h1.site-brand { display: flex; align-items: center; gap: 10px; font-family: var(--display); font-weight: 400; font-size: 1.55rem; letter-spacing: 0.04em; text-transform: uppercase; background: none; -webkit-text-fill-color: currentColor; color: var(--text); }
h1.site-brand::before { content: ""; width: 14px; height: 14px; flex-shrink: 0; background: var(--acid); box-shadow: 3px 3px 0 var(--shadow); }
.page-title, .settings-section h3 { font-family: var(--display); font-weight: 400; letter-spacing: 0.03em; text-transform: uppercase; }
.page-title { font-size: 1.7rem; }
.settings-section h3 { font-size: 1.25rem; }
.run-id, .test-case-name { font-weight: 700; }
.site-nav-link, .badge, .btn-secondary, .dl-btn, .setup-log-btn, .steps-section h3, .stream-controls label,
.settings-field label, .source-label, .snapshot-pane figcaption, .source-details summary {
    font-family: var(--mono); text-transform: uppercase; letter-spacing: 0.08em;
}
.site-nav-link { font-size: 0.72rem; }
.badge { font-size: 0.64rem; padding: 3px 8px; }
/* Status badges are solid blocks, not tints, so they read at a glance. */
.badge.pass { background: var(--pass); border-color: var(--pass); color: var(--on-status); }
.badge.fail, .badge.error { background: var(--fail); border-color: var(--fail); color: var(--on-status); }
.badge.running { background: var(--running); border-color: var(--running); color: var(--on-status); }
.badge.unavailable, .badge.recording { background: var(--warn); border-color: var(--warn); color: var(--on-status); }
.badge.pending { background: transparent; border: 1px solid var(--warn); color: var(--warn); }
.badge.skip, .badge.unknown, .badge.cancelled { background: transparent; color: var(--text-muted); border: 1px dashed var(--text-muted); }
@keyframes pulse-running { 0%, 100% { box-shadow: 0 0 0 0 var(--running); } 50% { box-shadow: 3px 3px 0 0 var(--running); } }
input[type="checkbox"], input[type="radio"] { accent-color: var(--acid); }
.dashboard-title { font-family: var(--display); font-weight: 400; font-size: 1.7rem; letter-spacing: 0.03em; text-transform: uppercase; }
.chart-card { border-width: 2px; }
.chart-card h3, .legend-item { font-family: var(--mono); text-transform: uppercase; letter-spacing: 0.08em; }

/* Navigation */
.site-header { border-bottom: 2px solid var(--border-strong); }
.site-nav { border-right: 2px solid var(--border-strong); }
.site-nav-link[aria-current="page"], .site-nav-link.has-current { background: var(--acid); color: var(--on-acid); font-weight: 700; }
.site-nav-link:focus-visible { outline-color: var(--acid); }
.site-nav-submenu { border: 2px solid var(--border-strong); box-shadow: 6px 6px 0 var(--pop); }
.mt-back-btn { border: 2px solid var(--border-strong); box-shadow: 3px 3px 0 var(--pop); }
.mt-back-btn[disabled] { box-shadow: none; }

/* Surfaces */
.run-item, .test-case, .run-meta-bar, .stat-item, .summary, .logs-content, .source-view { border-width: 2px; }
.run-item { transition: border-color 0.12s, transform 0.12s, box-shadow 0.12s; }
.run-item:hover { border-color: var(--border-strong); box-shadow: 5px 5px 0 var(--pop); transform: translate(-2px, -2px); }
.test-case { box-shadow: 6px 6px 0 var(--border); }
.test-case-header { border-bottom-width: 2px; }
.video-container, .stream-player { border: 2px solid var(--border-strong); box-shadow: 6px 6px 0 var(--pop); }
.stat-item.total .count { color: var(--text); }
.run-meta-item b { color: var(--accent); }

/* Buttons: secondary = ink outline that inverts; primary = acid fill + hard shadow */
.btn-secondary, .dl-btn, .setup-log-btn { background: transparent; border: 2px solid var(--border-strong); color: var(--text); font-weight: 700; transition: background 0.12s, color 0.12s; }
.btn-secondary:hover, .dl-btn:hover, .setup-log-btn:hover { background: var(--text); border-color: var(--text); color: var(--bg); }
.btn-run, .settings-save-btn, .save-btn, .config-save-all button {
    font-family: var(--mono); font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em;
    box-shadow: 4px 4px 0 var(--shadow); transition: transform 0.12s, box-shadow 0.12s;
}
.btn-run:hover:not(:disabled), .settings-save-btn:hover:not(:disabled), .save-btn:hover:not(:disabled),
.config-save-all button:hover:not(:disabled) { transform: translate(-2px, -2px); box-shadow: 6px 6px 0 var(--shadow); }
.btn-run:disabled, .settings-save-btn:disabled, .save-btn:disabled, .config-save-all button:disabled { box-shadow: none; transform: none; }

/* Inputs */
.settings-field input, .settings-field select, .stream-controls select { border-width: 2px; }
.settings-field input:focus, .settings-field select:focus, .stream-controls select:focus { border-color: var(--acid); box-shadow: 3px 3px 0 var(--pop); }

@media (prefers-reduced-motion: reduce) {
    .run-item, .btn-run, .settings-save-btn, .save-btn, .config-save-all button { transition: none; }
    .run-item:hover, .btn-run:hover:not(:disabled), .settings-save-btn:hover:not(:disabled),
    .save-btn:hover:not(:disabled), .config-save-all button:hover:not(:disabled) { transform: none; }
}
.mt-warning-banner { position: sticky; top: 0; z-index: 200; margin: 0 0 12px; padding: 10px 16px; background: color-mix(in srgb, var(--fail) 15%, var(--surface)); border: 1px solid var(--fail); color: var(--text); font-size: 0.85rem; }
.mt-warning-banner a { color: var(--fail); font-weight: 600; }
"""

# Shared by the settings pages (config, plugins, run-status). Each page adds only its own section's CSS on top.
SETTINGS_CSS = r"""
.settings-section { margin-bottom: 28px; }
.settings-section h3 { font-size: 0.95rem; font-weight: 600; margin-bottom: 12px; }
.settings-field { margin-bottom: 16px; }
.settings-field label { display: block; font-size: 0.8rem; color: var(--text-muted); margin-bottom: 4px; }
.settings-field input, .settings-field select {
    width: 100%;
    max-width: 480px;
    background: var(--card);
    border: 1px solid var(--border);
    color: var(--text);
    padding: 8px 12px;
    border-radius: 6px;
    font-size: 0.9rem;
}
.settings-field input:focus, .settings-field select:focus { outline: none; border-color: var(--accent); }
.settings-field input::placeholder { color: var(--text-muted); opacity: 0.6; }
.settings-field .hint { font-size: 0.75rem; color: var(--text-muted); margin-top: 4px; }
.settings-status { font-size: 0.75rem; min-height: 16px; margin-bottom: 12px; }
.settings-status.saved { color: var(--pass); }
.settings-status.error { color: var(--fail); }
.settings-actions { display: flex; gap: 10px; align-items: center; margin-bottom: 20px; }
.settings-actions button { padding: 8px 16px; }
"""

SHARED_JS = r"""
const currentSort = 'newest';
let videoSize = '100%';
let authConfig = { signed_in: false, username: '', role: '', native_back: false, web_runs_disabled: false };

// ── Who is signed in + viewer flags (from /api/auth/status) ──
function fetchAuthStatus() {
    return fetchJSON('/api/auth/status').then(function(cfg) {
        authConfig = cfg;
        renderDefaultPasswordBanner();
        return cfg;
    }).catch(function() {
        authConfig = {};
        return authConfig;
    });
}

// The session ended (logout elsewhere, password reset, user deleted).
function goToLogin() {
    const here = window.location.pathname + window.location.search;
    window.location.href = '/login' + (here && here !== '/' ? '?next=' + encodeURIComponent(here) : '');
}

function doLogout() {
    fetch('/api/logout', { method: 'POST' }).finally(function() {
        window.location.href = '/login';
    });
}

// Admins only, while the seeded admin/admin password is still in use.
function renderDefaultPasswordBanner() {
    let el = document.getElementById('mt-default-password-banner');
    if (!authConfig.default_password) {
        if (el) el.remove();
        return;
    }
    if (el) return;
    el = document.createElement('div');
    el.id = 'mt-default-password-banner';
    el.className = 'mt-warning-banner';
    el.setAttribute('role', 'alert');
    el.innerHTML = 'This admin account still uses the default password <code>admin</code>. ' +
        'Anyone on the network can sign in with it. <a href="/config#accountSection">Change it now</a>.';
    document.body.insertBefore(el, document.body.firstChild);
}

// ── Theme (dark by default; other themes are picked in Settings) ──
function applyTheme(theme) {
    if (theme && theme !== 'dark') {
        document.documentElement.setAttribute('data-theme', theme);
    } else {
        document.documentElement.removeAttribute('data-theme');
    }
}
// serve_page already stamps the saved theme on <html> before first paint.
// Don't re-apply a per-browser copy here: a browser whose copy is missing or
// stale stripped the light theme until /api/config answered (a dark flash on
// every page switch). The server setting is the only source.
Promise.resolve().then(() => fetchJSON('/api/config')).then(cfg => {
    applyTheme(cfg.theme);
}).catch(() => {});
function setTheme(theme) {
    theme = theme || 'dark';
    applyTheme(theme);
    fetch('/api/config', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({theme: theme})
    }).catch(() => {});
}

// ── Shared navigation (left sidebar) ──
const NAV_ICONS = {
    dashboard: '<rect x="3" y="3" width="7" height="9" rx="1"/><rect x="14" y="3" width="7" height="5" rx="1"/><rect x="14" y="12" width="7" height="9" rx="1"/><rect x="3" y="16" width="7" height="5" rx="1"/>',
    devices: '<rect x="7" y="2" width="10" height="20" rx="2"/><path d="M11 18h2"/>',
    upload: '<path d="M12 16V4"/><path d="m7 9 5-5 5 5"/><path d="M4 20h16"/>',
    settings: '<circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9 7 7M17 17l2.1 2.1M4.9 19.1 7 17M17 7l2.1-2.1"/>',
    configuration: '<path d="M4 6h10M18 6h2M4 12h2M10 12h10M4 18h8M16 18h4"/><circle cx="16" cy="6" r="2"/><circle cx="8" cy="12" r="2"/><circle cx="14" cy="18" r="2"/>',
    collapse: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/>',
    back: '<path d="M19 12H5"/><path d="m12 19-7-7 7-7"/>',
    build: '<path d="M14.7 6.3a4 4 0 0 0-5.4 5.4L3 18l3 3 6.3-6.3a4 4 0 0 0 5.4-5.4l-2.6 2.6-2.4-.6-.6-2.4z"/>',
    plugins: '<rect x="3" y="9" width="8" height="8" rx="1"/><rect x="13" y="5" width="8" height="8" rx="1"/><path d="M11 11h4"/>',
    models: '<path d="M12 2 20 7 20 17 12 22 4 17 4 7Z"/><path d="M4 7 12 12 20 7M12 12v10"/>',
    status: '<path d="M3 12h4l3-6 4 12 3-6h5"/>',
    users: '<circle cx="9" cy="8" r="3"/><path d="M3 20c0-3.3 2.7-6 6-6s6 2.7 6 6"/><circle cx="17" cy="9" r="2.5"/><path d="M16 14.2c2.8.4 5 2.8 5 5.8"/>',
};
const NAV_LINKS = [
    { href: '/dashboard', label: 'Dashboard', icon: 'dashboard', paths: ['/', '/dashboard', '/test', '/test-b', '/logs', '/player'] },
    { href: '/stream', label: 'Devices', icon: 'devices', paths: ['/stream'] },
    { href: '/build', label: 'Build & Test', icon: 'build', paths: ['/build'], startsRun: true },
];
// The Settings sidebar opens its first entry.
const NAV_SETTINGS_LINKS = [
    { href: '/config', label: 'Configuration', icon: 'configuration', paths: ['/config'] },
    { href: '/plugins', label: 'Plugins', icon: 'plugins', paths: ['/plugins'] },
    { href: '/run-status', label: 'Run Status', icon: 'status', paths: ['/run-status'] },
    // Admins only (the server answers 403 to everyone else).
    { href: '/users', label: 'Users', icon: 'users', paths: ['/users'], adminOnly: true },
];

function navIcon(name) {
    return '<svg class="site-nav-icon" viewBox="0 0 24 24" aria-hidden="true">' + NAV_ICONS[name] + '</svg>';
}
function navLabel(label) {
    return '<span class="site-nav-label">' + escapeHtml(label) + '</span>';
}
function navLink(link, path) {
    return '<a class="site-nav-link"' + (link.paths.includes(path) ? ' aria-current="page"' : '') +
        ' href="' + link.href + '" title="' + escapeHtml(link.label) + '" aria-label="' + escapeHtml(link.label) + '">' +
        navIcon(link.icon) + navLabel(link.label) + '</a>';
}

function isNavCollapsed() {
    try { return localStorage.getItem('mt-nav-collapsed') === 'true'; } catch (e) { return false; }
}
function applyNavCollapsed(collapsed) {
    if (collapsed) document.documentElement.setAttribute('data-nav-collapsed', 'true');
    else document.documentElement.removeAttribute('data-nav-collapsed');
}
// Apply as early as possible so the page doesn't shift once the nav renders.
applyNavCollapsed(isNavCollapsed());

// The Settings flyout collapses once one of its items is clicked: the flag
// lives in localStorage so it survives the navigation to the settings page,
// and it is cleared when the pointer re-enters the Settings block (mouseenter),
// when keyboard focus enters it (focusin + :focus-visible), or when the
// Settings entry itself is clicked again.
function isSubmenuDismissed() {
    try { return localStorage.getItem('mt-submenu-dismissed') === 'true'; } catch (e) { return false; }
}
function setSubmenuDismissed(dismissed) {
    try { localStorage.setItem('mt-submenu-dismissed', dismissed ? 'true' : 'false'); } catch (e) {}
    if (dismissed) document.documentElement.setAttribute('data-submenu-dismissed', 'true');
    else document.documentElement.removeAttribute('data-submenu-dismissed');
}
// Apply on load so the flyout is already closed on the page we navigated to.
setSubmenuDismissed(isSubmenuDismissed());

function toggleNavCollapsed() {
    const collapsed = !isNavCollapsed();
    try { localStorage.setItem('mt-nav-collapsed', String(collapsed)); } catch (e) {}
    applyNavCollapsed(collapsed);
    renderNav();
}

// Flyout dismiss listeners are attached to the nav element only once per page
// (renderNav runs twice: the basic pass and the post-auth-status pass).
let navWired = false;

function renderNav() {
    const navEl = document.getElementById('site-nav');
    if (!navEl) return;
    const path = window.location.pathname;
    const collapsed = isNavCollapsed();
    const toggleLabel = collapsed ? 'Show labels' : 'Hide labels';
    const inSettings = NAV_SETTINGS_LINKS.some(l => l.paths.includes(path));
    // No back entry here: native-back pages get the floating in-view back
    // arrow instead (renderBackButton, below).
    navEl.innerHTML =
        NAV_LINKS.filter(l => !(l.startsRun && authConfig.web_runs_disabled))
            .map(l => navLink(l, path)).join('') +
        '<div class="site-nav-spacer"></div>' +
        '<button type="button" class="site-nav-link" id="site-nav-toggle" onclick="toggleNavCollapsed()" title="' + toggleLabel + '" aria-label="' + toggleLabel + '" aria-pressed="' + collapsed + '">' +
            navIcon('collapse') + navLabel(toggleLabel) + '</button>' +
        '<div class="site-nav-settings' + (inSettings ? ' in-section' : '') + '">' +
            '<a class="site-nav-link' + (inSettings ? ' has-current' : '') + '" href="' + NAV_SETTINGS_LINKS[0].href + '" title="Settings" aria-label="Settings">' +
                navIcon('settings') + navLabel('Settings') + '</a>' +
            '<div class="site-nav-submenu">' +
                NAV_SETTINGS_LINKS.filter(l => !l.adminOnly || authConfig.role === 'admin')
                    .map(l => navLink(l, path)).join('') +
            '</div>' +
        '</div>';
    // The click handler lives on the persistent nav element (attached once,
    // renderNav runs twice per page); the mouseenter listener must be re-attached
    // after every render because innerHTML replaces the settings div itself.
    if (!navWired) {
        navWired = true;
        navEl.addEventListener('click', (event) => {
            if (event.target.closest('.site-nav-submenu')) {
                // The user picked an item: collapse the flyout, on this page
                // and across the navigation to the settings page.
                setSubmenuDismissed(true);
            } else if (event.target.closest('.site-nav-settings > a')) {
                // The Settings entry itself was clicked: reopen for the next pick.
                setSubmenuDismissed(false);
            }
        });
    }
    const settingsEl = navEl.querySelector('.site-nav-settings');
    settingsEl.addEventListener('mouseenter', () => setSubmenuDismissed(false));
    // Keyboard: Enter on a link IS a click, so a keyboard pick also dismisses.
    // Tabbing back into the block (keyboard focus = :focus-visible) reopens it,
    // otherwise the override would hide it from keyboard users for good.
    settingsEl.addEventListener('focusin', (event) => {
        if (event.target.matches(':focus-visible')) setSubmenuDismissed(false);
    });
    if (typeof onNavReady === 'function') onNavReady();
}

// ── In-view back button (MT_NATIVE_BACK only) ──
// A floating arrow just right of the menu column, at the top-left of the
// page content itself — NOT inside the nav. The element is persistent
// (created once per page, reused by the second renderNav pass once the
// native_back flag is known). On the home page there is nothing to go
// back to, so the arrow renders greyed out and disabled rather than
// hidden, and its click handler stays inert.
function renderBackButton() {
    const path = window.location.pathname;
    if (!authConfig.native_back) {
        const stale = document.getElementById('mt-back-btn');
        if (stale) stale.remove();
        return;
    }
    const onHome = path === '/' || path === '/dashboard';
    let btn = document.getElementById('mt-back-btn');
    if (!btn) {
        btn = document.createElement('button');
        btn.id = 'mt-back-btn';
        btn.className = 'mt-back-btn';
        btn.type = 'button';
        btn.setAttribute('title', 'Back');
        btn.setAttribute('aria-label', 'Back');
        document.body.appendChild(btn);
    }
    btn.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true">' + NAV_ICONS.back + '</svg>';
    if (onHome) btn.setAttribute('disabled', '');
    else btn.removeAttribute('disabled');
    btn.__vtEnabled = !onHome;
    if (!btn.__vtWired) {
        btn.__vtWired = true;
        btn.addEventListener('click', function() { if (btn.__vtEnabled) history.back(); });
    }
}

// Auto-detect current page and mark the matching nav link as active.
// renderNav() runs immediately for the basic nav; it runs again once
// fetchAuthStatus() resolves so the native_back flag is known (the back
// button needs it too, so renderBackButton() runs in both passes).
document.addEventListener('DOMContentLoaded', () => {
    renderNav();
    renderBackButton();
    fetchAuthStatus().then(() => { renderNav(); renderBackButton(); });
});

// Load saved config. Wrapped in Promise.resolve().then(...) so that even a
// *synchronous* throw from fetchJSON/fetch (not just a rejected request)
// becomes a rejection here instead of an uncaught exception that would abort
// the rest of this script — including each page's own DOMContentLoaded logic.
Promise.resolve().then(() => fetchJSON('/api/config')).then(cfg => {
    if (cfg.video_size) {
        videoSize = cfg.video_size;
        applyVideoSize(videoSize);
    }
}).catch(() => {});

function applyVideoSize(size) {
    videoSize = size;
    document.querySelectorAll('.video-size-btn').forEach(btn => {
        btn.classList.toggle('active', btn.textContent === size);
    });
    const vp = document.querySelector('.video-panel');
    if (!vp) return;
    const vw = size.replace('%', 'vw');
    vp.style.width = vw;
    vp.style.maxWidth = vw;
    vp.querySelectorAll('.video-container').forEach(container => {
        container.style.width = '100%';
        container.style.maxWidth = '100%';
    });
}

function setVideoSize(size) {
    applyVideoSize(size);
    fetch('/api/config', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({video_size: size})
    }).catch(() => {});
}

function fetchJSON(url) {
    return fetch(url).then(r => {
        if (r.status === 401) { goToLogin(); throw new Error('Signed out'); }
        return r.json();
    });
}
// Calls onChange with {devices, error} now and whenever the controller's list changes.
function watchDevices(onChange) {
  const source = new EventSource('/api/devices/events');
  source.addEventListener('devices', e => onChange(JSON.parse(e.data)));
  source.onerror = () => onChange({devices: [], error: 'Lost the connection to the viewer.'});
}
function fetchText(url) { return fetch(url).then(r => r.text()); }
function escapeHtml(s) { const d = document.createElement('div'); d.textContent = s; return d.innerHTML; }
function formatSize(bytes) {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1048576) return (bytes/1024).toFixed(1) + ' KB';
    return (bytes/1048576).toFixed(1) + ' MB';
}
"""


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8089
    print(f"Serving MonkeyTester viewer on http://localhost:{port}")
    print(f"Reading from: {TEST_DIR}")
    # MT_VIEWER_BIND picks the listen address (default every interface).
    # One-time: move an AI MT_PLUGINS entry into config.json.
    import_ai_plugin_address()
    import_device_plugins()
    # One-time: plugin names are uppercase (keys, visual_plugin, tokens).
    migrate_plugin_names()
    import_controller_url()
    # One-time: gitea_config.json / MT_BUILD_PLUGINS -> build_config.json.
    builds.VIEWER_PORT = port
    builds.migrate(log_ignored=True)
    # Accounts: seed admin/admin when there are none, migrate the old
    # single-user file, warn while the default password is in use.
    auth.startup_check()
    # One-time: the old token environment variables -> service_tokens.json,
    # then the environment mirrors Settings (the runner inherits it).
    import_service_tokens()
    auth.apply_to_environ()
    # Devices page uploads left behind (never installed) go after an hour.
    prune_stale_app_uploads()
    # LAN service by design (MT_VIEWER_BIND narrows it); see SECURITY.md.
    bind = os.environ.get("MT_VIEWER_BIND") or "0.0.0.0"  # nosec B104
    server = ThreadingHTTPServer((bind, port), TestViewerHandler)
    server.serve_forever()
