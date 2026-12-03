#!/usr/bin/env python3
"""
Devices page → Record test: the server-side recorder and the batch
conversion of a recording into test steps.

A recording belongs to one signed-in user and one device. While it is
active, every remote-control action that user sends to that device through
POST /api/device-action/<id> is also logged here (with a frame grabbed
just before it was relayed), and "Add check" logs a `check`. Stop turns the
log into step lines in ONE batch:

    tap        -> <PREFIX>: <cmd for tap> <element description>      (one AI call)
    text       -> <PREFIX>: <cmd for text> <field description> "<text>" (one AI call)
    check      -> <PREFIX>: <cmd for check> <one sentence>            (one AI call)
    long-press -> <PREFIX>: <cmd for long_press> <description> when the AI
                  plugin advertises one, else a `#` comment
    swipe      -> SWIPE: up|down|left|right (built in, no AI)
    swipe-back -> SYSTEM: SWIPE_BACK (the Swipe back button, built in, no AI)
    keyevent   -> SYSTEM: HOME for key 3, IF ANDROID: SYSTEM: BACK|RECENTS for
                  key 4/187 (built in, no AI; BACK/RECENTS are Android only);
                  any other key code -> `# key N (no step for this yet)` comment

PREFIX is the AI plugin's /health plugin.name and the command names come from
its /health `commands` list ({name, usage, action}); the viewer never invents
a command: an action kind the plugin has no command for becomes a comment
line plus a warning. A pause longer than WAIT_THRESHOLD_SECS between two
actions becomes `SYSTEM: WAIT <gap rounded to 0.5 s, capped at WAIT_CAP_SECS>`.

Standard library only; the AI call is injected (`describe`) so the
conversion is testable without a model.
"""
import math
import re
import struct
import threading
import time
import uuid

MAX_ACTIONS = 200
IDLE_SECS = 30 * 60
WAIT_THRESHOLD_SECS = 2.0
WAIT_CAP_SECS = 10
MAX_DESCRIPTION = 200

# Action kinds of an AI plugin's /health `commands` entries.
COMMAND_ACTIONS = ("tap", "text", "check", "long_press")
COMMAND_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,31}$")
PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
RECORDING_ID_RE = re.compile(r"^[0-9a-f]{32}$")
# Remote-control key codes that become `SYSTEM: <action>` steps.
KEY_NAMES = {3: "home", 4: "back", 187: "recents"}
ANDROID_ONLY_KEYS = ("BACK", "RECENTS")


class RecorderError(Exception):
    def __init__(self, status, message, code=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code

    def body(self):
        out = {"error": self.message}
        if self.code:
            out["code"] = self.code
        return out


def parse_commands(health):
    """The usable entries of an AI plugin's /health `commands`:
    [{name, usage, action}], malformed entries dropped. [] when the plugin
    advertises none (an older plugin)."""
    raw = health.get("commands") if isinstance(health, dict) else None
    out = []
    for c in raw if isinstance(raw, list) else []:
        if not isinstance(c, dict):
            continue
        name, action = c.get("name"), c.get("action")
        if isinstance(name, str) and COMMAND_NAME_RE.fullmatch(name) and isinstance(action, str) and action:
            out.append({"name": name, "usage": str(c.get("usage") or ""), "action": action})
    return out


def command_for(commands, kind):
    """The command name the plugin advertises for an action kind (first
    match wins), or None."""
    for c in commands:
        if c["action"] == kind:
            return c["name"]
    return None


def png_size(data):
    """(width, height) from a PNG's IHDR, or None."""
    if not data or len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", data[16:24])


# ─── Recordings (in memory) ───

class Recording:
    def __init__(self, user, device, device_name, plugin, prefix, commands):
        self.id = uuid.uuid4().hex
        self.user = user
        self.device = device
        self.device_name = device_name or device
        self.plugin = plugin          # the request's plugin id
        self.prefix = prefix          # /health plugin.name: the step prefix
        self.commands = commands      # parsed /health commands, read at start
        self.actions = []             # {kind, t_start, t_end, payload, frame}
        self.touched = time.monotonic()


_LOCK = threading.Lock()
_RECORDINGS = {}  # id -> Recording
# user -> {device_name, plugin} of the user's last stopped recording, for the PR body.
_LAST = {}


def _prune_locked(now=None):
    now = time.monotonic() if now is None else now
    for rid in [rid for rid, r in _RECORDINGS.items() if now - r.touched > IDLE_SECS]:
        del _RECORDINGS[rid]


def reset():
    """Forget every recording (tests)."""
    with _LOCK:
        _RECORDINGS.clear()
        _LAST.clear()


def start(user, device, device_name, plugin, prefix, commands):
    """A new recording for (user, device). One active per device: another
    user's active recording on it → 409; the same user's earlier one (a
    reloaded page) is discarded and replaced."""
    with _LOCK:
        _prune_locked()
        for rid, r in list(_RECORDINGS.items()):
            if r.device != device:
                continue
            if r.user != user:
                raise RecorderError(409, f"{r.user} is already recording on this device",
                                    "recording_active")
            del _RECORDINGS[rid]
        rec = Recording(user, device, device_name, plugin, prefix, commands)
        _RECORDINGS[rec.id] = rec
        return rec


def active(user, device):
    """The user's active recording on device, or None."""
    with _LOCK:
        _prune_locked()
        for r in _RECORDINGS.values():
            if r.user == user and r.device == device:
                return r
    return None


def get(user, rid):
    """The user's recording `rid`; 404 for an unknown, expired or other
    user's id."""
    with _LOCK:
        _prune_locked()
        rec = _RECORDINGS.get(rid) if isinstance(rid, str) and RECORDING_ID_RE.fullmatch(rid) else None
        if rec is None or rec.user != user:
            raise RecorderError(404, "no such recording (stopped, or idle for 30 minutes)",
                                "unknown_recording")
        return rec


def ensure_room(rec):
    if len(rec.actions) >= MAX_ACTIONS:
        raise RecorderError(409, f"the recording is full ({MAX_ACTIONS} actions); stop it first",
                            "recording_full")


def append(rec, kind, payload, t_start, t_end, frame=None):
    """Log one action; returns the new count. 409 past MAX_ACTIONS. An
    action landing on a recording stopped meanwhile is lost with it."""
    with _LOCK:
        ensure_room(rec)
        rec.actions.append({"kind": kind, "t_start": t_start, "t_end": t_end,
                            "payload": dict(payload), "frame": frame})
        rec.touched = time.monotonic()
        return len(rec.actions)


def stop(user, rid):
    """Remove and return the user's recording (it is discarded after stop)."""
    rec = get(user, rid)
    with _LOCK:
        _RECORDINGS.pop(rec.id, None)
        _LAST[user] = {"device_name": rec.device_name, "plugin": rec.prefix}
    return rec


def last_info(user):
    with _LOCK:
        return dict(_LAST.get(user) or {})


# ─── Conversion ───

def wait_seconds(gap):
    """The WAIT for a pause of `gap` seconds, or None: only gaps over
    WAIT_THRESHOLD_SECS count; rounded to the nearest 0.5 s (halves up),
    capped at WAIT_CAP_SECS."""
    if gap is None or gap <= WAIT_THRESHOLD_SECS:
        return None
    return min(WAIT_CAP_SECS, math.floor(gap * 2 + 0.5) / 2)


def wait_line(seconds):
    """`SYSTEM: WAIT 2.5`, whole numbers as `SYSTEM: WAIT 3`."""
    if float(seconds).is_integer():
        return f"SYSTEM: WAIT {int(seconds)}"
    return f"SYSTEM: WAIT {seconds:g}"


def swipe_direction(payload):
    """up|down|left|right: the direction the finger moved along the dominant
    axis (SWIPE: up moves the finger up, like controller_client.swipe_up)."""
    dx = payload["x2"] - payload["x1"]
    dy = payload["y2"] - payload["y1"]
    if abs(dx) > abs(dy):
        return "right" if dx > 0 else "left"
    return "down" if dy > 0 else "up"


_QUOTES = "\"'`\u201c\u201d\u2018\u2019\u00ab\u00bb"


def clean_description(text, prefix="", commands=()):
    """One line of argument text from an AI answer: newlines and quotes
    removed, whitespace collapsed, an echoed step prefix (`<PREFIX>:` or any
    UPPERCASE `NAME:`) and an echoed command word (any of `commands`) and a
    trailing period dropped, capped at MAX_DESCRIPTION characters."""
    if isinstance(commands, str):
        commands = (commands,)
    names = {c.upper() for c in commands if c}
    text = str(text or "")
    for q in _QUOTES:
        text = text.replace(q, "")
    text = " ".join(text.split())
    for _ in range(2):
        head, sep, rest = text.partition(" ")
        if head.endswith(":") and len(head) > 1 and (
                head[:-1].lower() == (prefix or "").lower() or head[:-1].isupper()
                or head[:-1].upper() in names):
            text = rest.strip()
            continue
        if head in names and sep:  # an echoed verb, as written (UPPERCASE)
            text = rest.strip()
            continue
        break
    text = text.strip(" -*:").rstrip(".").strip()
    return text[:MAX_DESCRIPTION].strip()


def _no_step(label, warnings, why="no step for this yet"):
    warnings.append(f"{label}: {why}")
    return f"# {label} ({why})"


def build_steps(actions, prefix, commands, describe):
    """(steps text, warnings) for a recording's actions.

    describe(kind, frame, payload) -> the AI's argument text for one action
    (kind tap|text|check|long_press; for text, payload carries the field's
    point as x/y when a tap preceded it). It may raise; the action then
    becomes a comment line plus a warning."""
    lines, warnings = [], []
    last_tap = None
    prev = None
    for n, a in enumerate(actions, 1):
        if prev is not None:
            seconds = wait_seconds(a["t_start"] - prev["t_end"])
            if seconds is not None:
                lines.append(wait_line(seconds))
        prev = a
        kind, p = a["kind"], a["payload"]
        if kind == "swipe":
            lines.append(f"SWIPE: {swipe_direction(p)}")
        elif kind == "swipe-back":
            lines.append("SYSTEM: SWIPE_BACK")
        elif kind == "keyevent" and p.get("code") in KEY_NAMES:
            action = KEY_NAMES[p["code"]].upper()
            # BACK/RECENTS are Android only: the runner refuses them outside IF ANDROID:
            # (unless every DEVICE line is android), so guard them here.
            lines.append(f"IF ANDROID: SYSTEM: {action}" if action in ANDROID_ONLY_KEYS
                         else f"SYSTEM: {action}")
        elif kind == "keyevent":
            lines.append(_no_step(f"key {p.get('code')}", warnings))
        elif kind in ("tap", "long-press", "check", "text"):
            lines.append(_ai_line(n, a, last_tap, prefix, commands, describe, warnings))
        else:
            lines.append(_no_step(kind, warnings))
        if kind == "tap":
            last_tap = a
    if not actions:
        warnings.append("nothing was recorded")
    return ("\n".join(lines) + "\n") if lines else "", warnings


def _ai_line(n, a, last_tap, prefix, commands, describe, warnings):
    kind, p = a["kind"], a["payload"]
    ai_kind = "long_press" if kind == "long-press" else kind
    if kind in ("tap", "long-press"):
        label = f"{kind} at {p['x']},{p['y']}"
    elif kind == "text":
        label = "text"
    else:
        label = "check"
    command = command_for(commands, ai_kind)
    if not command:
        if kind == "long-press":
            return _no_step(label, warnings)
        return _no_step(label, warnings, f"the AI plugin {prefix} has no command for {ai_kind}")
    if kind == "text" and ('"' in p["text"] or "\n" in p["text"] or "\r" in p["text"]):
        return _no_step(label, warnings,
                        "the text contains a double quote or a line break, which a step cannot hold")
    frame, ask = a.get("frame"), dict(p)
    if kind == "text" and last_tap is not None:
        frame = last_tap.get("frame") or frame
        ask["x"], ask["y"] = last_tap["payload"]["x"], last_tap["payload"]["y"]
    if not frame:
        return _no_step(label, warnings, "no screenshot was captured for it")
    try:
        answer = describe(ai_kind, frame, ask)
    except Exception as e:  # the AI plugin's own message, never fatal for the batch
        return _no_step(label, warnings, f"the AI could not describe it: {getattr(e, 'message', e)}")
    desc = clean_description(answer, prefix, [c["name"] for c in commands])
    if not desc:
        return _no_step(label, warnings, "the AI gave no description")
    if kind == "text":
        return f'{prefix}: {command} {desc} "{p["text"]}"'
    return f"{prefix}: {command} {desc}"


def prompt_for(kind, frame, payload):
    """The user prompt for one AI call (the frame is sent with it)."""
    size = png_size(frame)
    where = ""
    if kind in ("tap", "long_press", "text") and "x" in payload:
        x, y = payload["x"], payload["y"]
        where = f"The user touched the point x={x}, y={y} (device pixels"
        if size:
            w, h = size
            where += (f" of this {w}x{h} screenshot; {round(100 * x / w)}% from the left, "
                      f"{round(100 * y / h)}% from the top")
        where += "). "
    tail = (" Answer with ONLY that text: no quotes, no command words, no explanation, "
            "no trailing period.")
    if kind == "check":
        return ("This is a phone screenshot. In one short sentence, say what is on the screen "
                "that a test should verify (for example: Login screen with Email and Password "
                "fields)." + tail)
    if kind == "text":
        if where:
            return ("This is a phone screenshot. " + where + "That is the text field the user "
                    "typed into. Name the field the way a tester would, using its visible label "
                    "or placeholder (for example: Email field)." + tail)
        return ("This is a phone screenshot. Name the focused text field the way a tester would, "
                "using its visible label or placeholder (for example: Email field)." + tail)
    return ("This is a phone screenshot. " + where + "Name the UI element at that point the way a "
            "tester would, in a few words using its visible label text when it has one (for "
            "example: Login button, Settings icon, Email field)." + tail)
