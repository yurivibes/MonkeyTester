"""Test-file parsing for the runner: INSTRUCTION.txt headers and test steps.

parse_instruction_options reads an INSTRUCTION.txt header (MODE, CLEAR_DATA,
REINSTALL_APP, DEVICE lines); parse_steps turns test-file lines into steps
(plugin steps and their inline END blocks, IF IOS:/IF ANDROID: prefixes and
blocks, SYSTEM: WAIT, MOBILE: actions, `@file:` refs anchored to the test's
directory, and the parse errors of retired step forms). Nothing here runs a
step: test_runner_core.execute_step does. test_runner_core re-exports every
name, so `core.parse_steps` etc. keep working. Stdlib only.
"""
import math
import os
import re
import shlex
import sys
from pathlib import Path

# Shared with the viewer and the rest of the runner (same directory).
sys.path.insert(0, str(Path(__file__).resolve().parent))
import device_requirements  # noqa: E402
import plugin_client  # noqa: E402

# Who names the AI plugin in the parse error of a retired bare VERIFY:/CLICK:/
# INPUT: line. test_runner_core points it at its ai_plugin_name(), the name
# resolved from the AI's /health at run start.
AI_NAME_LOOKUP = None


def _current_ai_name():
    return AI_NAME_LOOKUP() if AI_NAME_LOOKUP else plugin_client.AI_PLUGIN_NAME


INSTRUCTION_HEADER_KEYS = ('mode', 'clear_data', 'reinstall_app', 'device')


def parse_instruction_options(content):
    """Parse the header of an INSTRUCTION.txt.

    The header is the run of ``KEY: value`` lines at the top of the file (any
    order, comments and blank lines allowed) before the first setup step:

    - ``MODE: once | everytime`` (default ``everytime``): run the setup steps
      only for the first test of the folder, or before every test.
    - ``CLEAR_DATA: first | everytime``: before each test the runner
      restarts the app; ``everytime`` clears app data before every test of
      the folder, ``first`` only before its first test (later tests just
      relaunch the app so what an earlier test did, e.g. accepting the EULA,
      carries over). Without the key: ``everytime`` for a single-case run and
      the first case of a multi-case run; a later case keeps the app data the
      previous case left (like iOS), unless it sets REINSTALL_APP: true. iOS
      can't clear app data, so this changes nothing there.
    - ``REINSTALL_APP: true | false`` (default ``false``): in a multi-case run
      each case after the first continues with the app the run already
      installed. ``true`` starts that case from a reinstalled app (uninstall +
      install the run's bundle), the way to get a clean state (accepted EULA,
      fresh onboarding) on iOS; works on Android too.
    - ``DEVICE: <ios|android>, <physical|virtual> [= <device>, ...]``
      (required, one or more lines): the devices the case runs on. Kept
      raw, in file order; device_requirements parses and matches them
      (see case_device_plan).

    Returns ``({'mode': ..., 'clear_data': ..., 'reinstall_app': ...,
    'device': [raw values]}, steps_content)``.
    """
    options, body, _ = _parse_instruction_header_keys(content)
    return options, body


def _parse_instruction_header_keys(content):
    """parse_instruction_options plus the set of header keys the file sets."""
    options = {'mode': 'everytime', 'clear_data': 'everytime',
               'reinstall_app': False, 'device': []}
    keys = set()
    body = []
    in_header = True
    for line in content.strip().split('\n'):
        stripped = line.strip()
        if in_header:
            if not stripped or stripped.startswith('#'):
                body.append(line)
                continue
            key, sep, value = stripped.partition(':')
            key = key.strip().lower()
            if sep and key in INSTRUCTION_HEADER_KEYS:
                keys.add(key)
                if key == 'device':
                    options['device'].append(value.strip())
                    continue
                value = value.strip().lower()
                if key == 'mode':
                    options['mode'] = 'once' if 'once' in value else 'everytime'
                elif key == 'clear_data':
                    options['clear_data'] = 'first' if value == 'first' else 'everytime'
                else:
                    options['reinstall_app'] = value in ('true', 'yes')
                continue
            in_header = False
        body.append(line)
    return options, '\n'.join(body), keys


def instruction_device_lines(test_dir):
    """Raw DEVICE values of a test folder's INSTRUCTION.txt, in file order
    ([] when the file or the line is missing)."""
    try:
        with open(os.path.join(str(test_dir), "INSTRUCTION.txt")) as f:
            return parse_instruction_options(f.read())[0]['device']
    except OSError:
        return []


BLOCK_END = "END"
IF_BLOCK_OPEN = re.compile(r'IF\s+(IOS|ANDROID):$', re.IGNORECASE)
IF_BLOCK_CLOSE = re.compile(r'END\s+IF(?:\s+(IOS|ANDROID))?:?$', re.IGNORECASE)


def _indent(line):
    return len(line) - len(line.lstrip())


FILE_REF_RE = re.compile(r'@file:(\S*)')


def _resolve_line_file_refs(line, test_dir, line_num):
    """Anchor `@file:<path>` refs in one text line to `test_dir` (absolute).

    A test may only use files inside its own directory: `<path>` must be
    relative to the test file's directory and becomes the absolute normpath of
    test_dir + path. An absolute path, a ref with no path, or one that resolves
    outside test_dir (lexically, or through a symlink once the file exists)
    gives an error message naming line_num. Returns (new_line, error or None);
    the line is returned unchanged when any ref is malformed."""
    if "@file:" not in line:
        return line, None
    error = None
    real_dir = os.path.realpath(test_dir)

    def repl(match):
        nonlocal error
        path = match.group(1)
        if not path:
            if error is None:
                error = f"@file: at line {line_num} has no path after it"
            return match.group(0)
        if os.path.isabs(path):
            if error is None:
                error = (f"@file:{path} at line {line_num} is an absolute path; @file: paths "
                         f"must be relative to the test file's directory ({test_dir})")
            return match.group(0)
        resolved = os.path.normpath(os.path.join(test_dir, path))
        real = os.path.realpath(resolved)
        if (os.path.commonpath([resolved, test_dir]) != test_dir
                or os.path.commonpath([real, real_dir]) != real_dir):
            if error is None:
                error = (f"@file:{path} at line {line_num} resolves outside the test "
                         f"file's directory ({test_dir})")
            return match.group(0)
        return "@file:" + resolved

    new_line = FILE_REF_RE.sub(repl, line)
    return (line, error) if error else (new_line, None)


def _resolve_script_file_refs(args, test_dir, line_num):
    """Rewrite `@file:` refs inside a PLUGIN step's `script=` param value.

    Only the script= value is rewritten — the plugin expands refs there —
    refs in other params pass through for the plugin to see as-is. Returns
    (args, error or None); args is only rebuilt (via shlex) when a ref
    actually changed."""
    try:
        tokens = shlex.split(args)
    except ValueError:
        return args, None  # parse_plugin_args reports the quoting at run time
    changed = False
    for idx, token in enumerate(tokens):
        key, sep, value = token.partition("=")
        if not sep or key != "script":
            continue
        value, error = _resolve_line_file_refs(value, test_dir, line_num)
        if error:
            return args, error
        tokens[idx] = "script=" + value
        changed = True
    return (shlex.join(tokens), None) if changed else (args, None)


def _plugin_step_name(token):
    """The plugin a step calls, when its first token makes it a plugin step,
    else None. A plugin step is `<NAME>: <action> ...`: the token must end
    in ':' (so `KEY=VALUE` variable lines and unknown commands stay distinct),
    and the name, uppercased like built-in commands, must match
    plugin_client.PLUGIN_NAME_RE and not be a built-in step command
    (plugin_client.RESERVED_STEP_NAMES)."""
    if not token.endswith(':'):
        return None
    name = token[:-1].upper()
    if not plugin_client.PLUGIN_NAME_RE.fullmatch(name) or name in plugin_client.RESERVED_STEP_NAMES:
        return None
    return name


def _removed_vision_step_error(verb, args, line_num):
    """The parse error for a retired bare `VERIFY:` / `CLICK:` / `INPUT:`
    line: the vision verbs run under the AI plugin's name now, so it names
    the line and the replacement (the AI's current name when the run has
    resolved it, else AI)."""
    text = args.strip() or "<text>"
    return (f'{verb}: steps were removed; write "{_current_ai_name()}: {verb} {text}" '
            f'(line {line_num})')


def _removed_plugin_step_error(args, line_num):
    """The parse error for a retired `PLUGIN: <name> <action> ...` line,
    naming the line and the form that replaces it."""
    parts = args.split(None, 1)
    if parts:
        rest = f" {parts[1]}" if len(parts) > 1 else " <action>"
        example = f"{parts[0].upper()}:{rest}"
    else:
        example = "<PLUGIN-NAME>: <action>"
    return f'PLUGIN: steps were removed; write "{example}" (line {line_num})'


def _removed_diff_step_error(step, args, line_num):
    """The parse error for a bare `SNAPSHOT:` / `ASSERT_LAYOUT:` line: those
    steps run in the DIFF plugin now (`DIFF: SNAPSHOT eula mask=status_bar`),
    so it names the line and the replacement with the same arguments."""
    rest = f" {args.strip()}" if args.strip() else " <args>"
    return (f'{step}: steps were removed; write '
            f'"{plugin_client.DIFF_PLUGIN_NAME}: {step}{rest}" (line {line_num})')


def _removed_wait_step_error(args, line_num):
    """The parse error for a retired bare `WAIT: <n>` line: pauses are
    `SYSTEM: WAIT <seconds>` now."""
    n = args.strip() or "<n>"
    return f"WAIT: at line {line_num} moved to SYSTEM: WAIT <seconds> (write SYSTEM: WAIT {n})"


# `MOBILE: <action>` steps run on the Mobile Controller (its home / back /
# recents / swipe-back actions); `SYSTEM:` keeps only WAIT.
MOBILE_ACTIONS = ("HOME", "BACK", "RECENTS", "SWIPE_BACK")
# Android-only MOBILE actions. The iPhone has no back button, and WDA cannot
# double-press Home fast enough to open the App Switcher (the controller
# refuses both on iOS). A test must say so: the step goes under `IF ANDROID:`
# (prefix or block) unless every DEVICE line of the case is android;
# otherwise it is a parse error (see _android_only_mobile_error).
MOBILE_ANDROID_ONLY = ("BACK", "RECENTS")


def mobile_controller_action(action):
    """The Mobile Controller action name of a MOBILE: action (SWIPE_BACK -> swipe-back)."""
    return action.lower().replace("_", "-")


def case_is_android_only(device_values):
    """True when a case's DEVICE values parse and every one is android."""
    reqs, error = device_requirements.parse_device_lines(device_values)
    return bool(reqs) and not error and all(r["platform"] == "android" for r in reqs)


def _android_only_mobile_error(step, android_only):
    """The parse error for a `MOBILE: BACK|RECENTS` step that could run on iOS,
    else None. Under `IF ANDROID:` it is fine; in a case whose DEVICE lines are
    all android it needs no IF; under `IF IOS:` or unguarded it is an error."""
    action = step.get('mobile')
    if step.get('command') != "MOBILE" or action not in MOBILE_ANDROID_ONLY:
        return None
    platform = step.get('platform')
    if platform == "android" or (platform is None and android_only):
        return None
    where = "it can't run under IF IOS:" if platform == "ios" else (
        "put it under IF ANDROID: (or make every DEVICE line in INSTRUCTION.txt android)")
    return f"MOBILE: {action} at line {step['line']} is Android only; {where}"


def _parse_mobile_step(step, args, line_num):
    """Fill in a `MOBILE: <action>` step: HOME, BACK, RECENTS or SWIPE_BACK, no
    arguments. The action is matched case-insensitively and stored upper-case
    in step['mobile'] and step['args']. A bad line gets step['error'] instead
    (it fails when executed)."""
    parts = args.split()
    if not parts:
        step['error'] = (f"MOBILE: at line {line_num} needs an action: HOME, BACK, "
                         f"RECENTS or SWIPE_BACK")
        return
    action, rest = parts[0].upper(), parts[1:]
    if action not in MOBILE_ACTIONS:
        step['error'] = (f"MOBILE: {parts[0]} at line {line_num} is not a mobile action; "
                         f"use HOME, BACK, RECENTS or SWIPE_BACK")
        return
    if rest:
        step['error'] = f"MOBILE: {action} at line {line_num} takes no arguments"
        return
    step['args'] = step['mobile'] = action


def _parse_system_step(step, args, line_num):
    """Fill in a `SYSTEM: WAIT <seconds>` step (a finite number >= 0, float
    allowed; WAIT is matched case-insensitively): step['system'] = "WAIT",
    step['seconds'] and the normalised step['args']. HOME/BACK/RECENTS/
    SWIPE_BACK moved to `MOBILE:` and are a parse error naming the
    replacement; any other bad line gets step['error'] too (it fails when
    executed)."""
    parts = args.split()
    if not parts:
        step['error'] = f"SYSTEM: at line {line_num} needs an action: WAIT <seconds>"
        return
    action, rest = parts[0].upper(), parts[1:]
    if action in MOBILE_ACTIONS:
        step['error'] = (f"SYSTEM: {action} at line {line_num} moved to MOBILE: {action} "
                         f"(write MOBILE: {action})")
        return
    if action != "WAIT":
        step['error'] = (f"SYSTEM: {parts[0]} at line {line_num} is not a system action; "
                         f"use WAIT <seconds>")
        return
    seconds = None
    if len(rest) == 1:
        try:
            seconds = float(rest[0])
        except ValueError:
            seconds = None
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        step['error'] = (f"SYSTEM: WAIT at line {line_num} needs a number of seconds "
                         f"(e.g. SYSTEM: WAIT 2)")
        return
    step['seconds'] = seconds
    step['args'] = f"WAIT {rest[0]}"
    step['system'] = action


def parse_steps(lines, test_dir=None, android_only=None):
    """Turn test-file lines into steps: {line, command, args, raw}.

    A step whose command is not a built-in but `<NAME>:` (uppercase plugin
    name, see _plugin_step_name; written in any case and uppercased like
    built-ins) is a plugin step: `ESP32-SERVER: expect`. It gets
    step['plugin'] = the name and args = `<action> [key=value ...]`.
    The step keeps command = the plugin's name (so step lists and results
    show `ESP32-SERVER` / `AI`, not a generic word). Whether it is the AI's
    vision verb (`AI: CLICK Login`) or a relayed plugin action is decided at
    run time (execute_step), against the AI's name resolved at run start.
    The retired `PLUGIN: <name> <action>` form is a parse error naming the
    line and the replacement (its inline block is still consumed, so the
    block lines don't turn into steps); so are bare `VERIFY:` / `CLICK:` /
    `INPUT:` lines (replacement `AI: CLICK <text>`) and bare `SNAPSHOT:` /
    `ASSERT_LAYOUT:` lines (replacement `DIFF: SNAPSHOT <args>`) and bare
    `WAIT: <n>` lines (replacement `SYSTEM: WAIT <n>`).

    `SYSTEM: WAIT <seconds>` is the built-in pause (_parse_system_step) and
    `MOBILE: HOME|BACK|RECENTS|SWIPE_BACK` runs the Mobile Controller's
    action (_parse_mobile_step / _run_mobile_step); a bad action or argument
    is a parse error, and so is `SYSTEM: HOME` etc. (moved to MOBILE:). BACK
    and RECENTS are Android only: they must sit under `IF ANDROID:` unless
    `android_only` (every DEVICE line of the case is android; when None it is
    read from test_dir's INSTRUCTION.txt), else they are a parse error
    (_android_only_mobile_error).

    Blank and `#` lines are skipped. A plugin step whose next non-blank line is
    indented deeper than the step carries an inline block: the lines up to a
    line that is exactly END. Block lines are stripped, blank ones dropped, and
    `#` lines kept; they are stored in step['block'] and never parsed as steps.
    A block without END, or an END outside a block, gives a step with an
    'error' key, which fails when it is executed (see execute_step).

    A step may start with `IF IOS:` or `IF ANDROID:` (e.g. `IF IOS: AI: CLICK Allow`):
    it runs only on that platform and is skipped on the other one; the
    platform is stored in step['platform'] (see step_skipped_on_platform).

    Several steps can share one condition: a line that is exactly `IF IOS:` or
    `IF ANDROID:` opens a block and `END IF` (optionally `END IF <platform>` /
    `END IF ANDROID`, which must match) closes it; every step in between gets
    that platform. Blocks don't nest. An unclosed block, a stray `END IF`, a
    mismatched `END IF <platform>` or a step inside the block prefixed for the
    other platform gives a step with an 'error' key (no platform, so it fails
    on every device).

    When `test_dir` (an absolute directory — the test file's directory, see
    parse_test_file) is given, `@file:<path>` refs inside a PLUGIN step's block
    lines and `script=` param are anchored to it at parse time: a relative path
    must be relative and is rewritten to an absolute one inside `test_dir`; an
    absolute path, a ref with no path, or one that resolves outside `test_dir`
    (also through a symlink) gives a step with an 'error' key naming the
    offending line. Without `test_dir`, `@file:`
    text is left verbatim. Nothing else about block lines is interpreted —
    the plugin expands `@file:`; the firmware never sees it."""
    lines = [line.rstrip('\r\n') for line in lines]
    if android_only is None:
        android_only = bool(test_dir) and case_is_android_only(instruction_device_lines(test_dir))
    steps = []
    block_platform = None  # platform of the open IF block, if any
    block_line = None
    i = 0
    while i < len(lines):
        line_num, original = i + 1, lines[i]
        line = original.strip()
        i += 1
        if not line or line.startswith('#'):
            continue
        opener = IF_BLOCK_OPEN.match(line)
        if opener:
            if block_platform:
                steps.append({'line': line_num, 'command': 'IF', 'args': '', 'raw': line,
                              'error': (f"{line} at line {line_num} is inside the IF block opened "
                                        f"at line {block_line}; IF blocks don't nest")})
            else:
                block_platform, block_line = opener.group(1).lower(), line_num
            continue
        closer = IF_BLOCK_CLOSE.match(line)
        if closer:
            named = (closer.group(1) or '').lower()
            if not block_platform:
                error = f"{line} at line {line_num} does not close an IF block"
            elif named and named != block_platform:
                error = (f"{line} at line {line_num} does not match the IF "
                         f"{block_platform.upper()}: block opened at line {block_line}")
                block_platform = block_line = None  # closed anyway: report one error
            else:
                block_platform = block_line = None
                continue
            steps.append({'line': line_num, 'command': 'END', 'args': 'IF', 'raw': line,
                          'error': error})
            continue
        if line == BLOCK_END:
            steps.append({'line': line_num, 'command': BLOCK_END, 'args': '', 'raw': line,
                          'error': f"END at line {line_num} does not close a plugin step's block"})
            continue
        platform = None
        prefix = re.match(r'IF\s+(IOS|ANDROID):\s*(\S.*)$', line, re.IGNORECASE)
        if prefix:
            platform, body = prefix.group(1).lower(), prefix.group(2)
        else:
            body = line
        parts = body.split(None, 1)
        cmd = parts[0].rstrip(':').upper()
        args = parts[1] if len(parts) > 1 else ""
        step = {'line': line_num, 'command': cmd, 'args': args, 'raw': line}
        plugin = _plugin_step_name(parts[0])
        if plugin:
            cmd = step['command'] = plugin
            step['plugin'] = plugin
        elif cmd == "PLUGIN":
            step['error'] = _removed_plugin_step_error(args, line_num)
        elif cmd in plugin_client.AI_VISION_VERBS:
            step['error'] = _removed_vision_step_error(cmd, args, line_num)
        elif cmd in plugin_client.DIFF_PLUGIN_STEPS:
            step['error'] = _removed_diff_step_error(cmd, args, line_num)
        elif cmd == "WAIT":
            step['error'] = _removed_wait_step_error(args, line_num)
        elif cmd == "SYSTEM":
            _parse_system_step(step, args, line_num)
        elif cmd == "MOBILE":
            _parse_mobile_step(step, args, line_num)
        if block_platform and platform and platform != block_platform:
            step['error'] = (f"Line {line_num} is for {platform.upper()} but sits inside the "
                             f"IF {block_platform.upper()}: block opened at line {block_line}")
        elif platform or block_platform:
            step['platform'] = platform or block_platform
        if not step.get('error'):
            mobile_error = _android_only_mobile_error(step, android_only)
            if mobile_error:
                step['error'] = mobile_error
                step.pop('platform', None)  # fails on every device, like other parse errors
        if plugin and test_dir and "@file:" in args:
            resolved_args, file_ref_error = _resolve_script_file_refs(args, test_dir, line_num)
            if file_ref_error:
                step.setdefault('error', file_ref_error)
            else:
                step['args'] = resolved_args
        steps.append(step)
        if not plugin and cmd != "PLUGIN":
            continue
        nxt = i
        while nxt < len(lines) and not lines[nxt].strip():
            nxt += 1
        if nxt >= len(lines):
            continue
        if lines[nxt].strip() != BLOCK_END and _indent(lines[nxt]) <= _indent(original):
            continue  # no block: the next line is a step at the same level
        block = []
        while i < len(lines) and lines[i].strip() != BLOCK_END:
            if lines[i].strip():
                text = lines[i].strip()  # not block_line: that is the IF block's
                if test_dir:
                    text, file_ref_error = _resolve_line_file_refs(text, test_dir, i + 1)
                    if file_ref_error:
                        step.setdefault('error', file_ref_error)
                block.append(text)
            i += 1
        step['block'] = block
        if i >= len(lines):
            step.setdefault('error', f"{step.get('plugin', 'PLUGIN')}: block starting at line "
                                     f"{line_num} has no END line (a line that is exactly END)")
        else:
            i += 1  # the END line
    if block_platform:
        steps.append({'line': block_line, 'command': 'IF', 'args': '',
                      'raw': f"IF {block_platform.upper()}:",
                      'error': (f"IF {block_platform.upper()}: block starting at line {block_line} "
                                f"has no END IF line")})
    return steps
