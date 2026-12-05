"""DEVICE lines of a case's INSTRUCTION.txt: parsing and device matching.

Shared by the runner (run_on_device.py / test_runner_core.py) and the viewer
(app.py, the Build & Test form). Stdlib only, no side effects at import.

Syntax, one or more lines in the INSTRUCTION.txt header, case-insensitive:

    DEVICE: <ios|android>, <physical|virtual> [= <device>, <device>, ...]

`virtual` is a simulator on iOS and an emulator on Android. Without `=` the
line selects every device of that platform and kind; with `=` only the named
ones. A name matches a device's id (UDID, adb serial, `avd-<name>`), the
controller's `name` (simulator/AVD name; for an `avd-` id also the AVD name),
or the friendly name set in Settings (Conf/device_names.json).

Devices are Mobile Controller /devices entries: {id, platform, kind, model,
name, state}. An entry without `kind` (a controller from before simulators)
counts as physical.
"""
import json
from pathlib import Path

PLATFORMS = ("ios", "android")
KINDS = ("physical", "virtual")
PLATFORM_LABELS = {"ios": "iOS", "android": "Android"}
# The controller's kind for a virtual device of each platform.
VIRTUAL_KINDS = {"ios": "simulator", "android": "emulator"}
SYNTAX = "DEVICE: <ios|android>, <physical|virtual> [= <device>, ...]"
NO_DEVICE_LINE = "no DEVICE line in INSTRUCTION.txt or SETUP.txt"
ON_CONTROLLER = "on the Mobile Controller"
IN_RUN = "among this run's devices"

DEVICE_NAMES_FILE = Path(__file__).resolve().parents[2] / "Conf" / "device_names.json"


def parse_device_line(value):
    """The value after `DEVICE:` -> (requirement, None) or (None, error).

    requirement = {"raw", "platform", "kind", "names"}; names is [] for a line
    without `=`."""
    raw = " ".join(str(value or "").split())
    left, sep, right = raw.partition("=")
    parts = [p.strip().lower() for p in left.split(",")]
    if len(parts) != 2 or not all(parts):
        return None, f"malformed DEVICE line {raw!r}: expected {SYNTAX}"
    platform, kind = parts
    if platform not in PLATFORMS:
        return None, f"malformed DEVICE line {raw!r}: platform must be ios or android, got {platform!r}"
    if kind not in KINDS:
        return None, f"malformed DEVICE line {raw!r}: kind must be physical or virtual, got {kind!r}"
    names = []
    if sep:
        names = [n.strip() for n in right.split(",")]
        if not names or not all(names):
            return None, f"malformed DEVICE line {raw!r}: name a device after '=' (e.g. {SYNTAX})"
    return {"raw": raw, "platform": platform, "kind": kind, "names": names}, None


def parse_device_lines(values):
    """A case's DEVICE values -> (requirements, error). error is the first
    problem that makes the case unrunnable: no line at all, or a malformed
    one (requirements is then [])."""
    values = list(values or [])
    if not values:
        return [], NO_DEVICE_LINE
    reqs = []
    for value in values:
        req, error = parse_device_line(value)
        if error:
            return [], error
        reqs.append(req)
    return reqs, None


def read_device_names(path=None):
    """Friendly names from Settings: {device id: name}. Same file and formats
    as the viewer's load_device_names (an old list of {adb_host, name}, or a
    dict; /dev/* capture-card keys mean nothing here)."""
    try:
        data = json.loads(Path(path or DEVICE_NAMES_FILE).read_text())
    except (OSError, ValueError):
        return {}
    if isinstance(data, list):
        return {e["adb_host"]: e.get("name", "") for e in data
                if isinstance(e, dict) and e.get("adb_host")}
    if isinstance(data, dict):
        return {k: v for k, v in data.items() if isinstance(v, str) and not k.startswith("/dev/")}
    return {}


def device_kind(device):
    """physical or virtual, for a controller device entry."""
    kind = (device.get("kind") or "physical").lower()
    return "virtual" if kind in ("simulator", "emulator", "virtual") else "physical"


def match_names(device, friendly=None):
    """Lowercased names a DEVICE line can use for this device: its id, the
    controller's name (and the AVD name of an avd-<name> id) and its friendly
    name from Settings."""
    dev_id = str(device.get("id") or "")
    names = {dev_id, str(device.get("name") or "")}
    if dev_id.startswith("avd-"):
        names.add(dev_id[4:])
    if friendly:
        names.add(str(friendly.get(dev_id) or ""))
    return sorted({n.strip().lower() for n in names if n and n.strip()})


def kind_matches(req, device):
    return (device.get("platform") == req["platform"]
            and device_kind(device) == req["kind"])


def device_matches(req, device, friendly=None):
    """True when the DEVICE requirement selects this controller device."""
    if not kind_matches(req, device):
        return False
    if not req["names"]:
        return True
    names = set(match_names(device, friendly))
    return any(n.lower() in names for n in req["names"])


def matching_devices(req, devices, friendly=None):
    """Every device of `devices` the requirement selects, in list order."""
    return [d for d in devices if device_matches(req, d, friendly)]


def kind_label(platform, kind):
    """'iOS simulator', 'Android emulator', 'iOS physical device'."""
    noun = VIRTUAL_KINDS[platform] if kind == "virtual" else "physical device"
    return f"{PLATFORM_LABELS[platform]} {noun}"


def unmet(req, devices, friendly=None, where=ON_CONTROLLER):
    """Why `devices` can't satisfy the requirement, or None. A named line
    needs every named device; a line without names needs at least one device
    of its platform and kind."""
    if req["names"]:
        candidates = [d for d in devices if kind_matches(req, d)]
        missing = [n for n in req["names"]
                   if not any(n.lower() in match_names(d, friendly) for d in candidates)]
        if not missing:
            return None
        if len(req["names"]) == 1:
            return f"not found {where}"
        return f"{', '.join(missing)} not found {where}"
    if any(kind_matches(req, d) for d in devices):
        return None
    return f"no {kind_label(req['platform'], req['kind'])} {where}"


def case_problems(values, devices, friendly=None, where=ON_CONTROLLER):
    """Problems of one case against `devices`: a list of {"line", "reason"}
    (line is the raw DEVICE value, or "" for a missing/malformed line).
    Empty when the case can run."""
    reqs, error = parse_device_lines(values)
    if error:
        return [{"line": "", "reason": error}]
    out = []
    for req in reqs:
        reason = unmet(req, devices, friendly, where)
        if reason:
            out.append({"line": req["raw"], "reason": reason})
    return out


def describe(case, problem):
    """`onboarding: ios, virtual = iPhone 99 — not found on the Mobile
    Controller` (or `onboarding: INSTRUCTION.txt has no DEVICE line`)."""
    prefix = f"{case}: " if case else ""
    if problem["line"]:
        return f"{prefix}{problem['line']} — {problem['reason']}"
    return f"{prefix}{problem['reason']}"
