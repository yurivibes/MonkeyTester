"""Run order of the case folders of a multi-case run (shared by runner and viewer).

Cases whose name starts with a number run first, by that number (``2-b``
before ``10-a``; equal numbers by the rest of the name), then every other
case alphabetically. Letter case is ignored, with the exact name as the
final tie-break so the order is always the same.
"""

import re

_LEADING_NUMBER = re.compile(r"(\d+)(.*)", re.S)


def case_sort_key(name):
    """Sort key: numbered names first by number, then the rest alphabetically."""
    name = str(name)
    m = _LEADING_NUMBER.match(name)
    if m:
        return (0, int(m.group(1)), m.group(2).casefold(), name)
    return (1, 0, name.casefold(), name)


def sort_cases(names):
    """The names in run order (see case_sort_key)."""
    return sorted(names, key=case_sort_key)
