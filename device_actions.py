"""Devices page remote control: which inputs the viewer relays to the Mobile Controller.

validate_device_action turns a POST /api/device-action/<id> body into the
controller's POST /devices/<id>/actions payload: only allowlisted actions and
their known keys pass, ints are bounded and text is capped. DEVICE_ID_RE is
the device id shape every controller proxy route accepts. Pure, stdlib only.
"""
import re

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
