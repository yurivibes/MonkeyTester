"""Test runs started by an integration (n8n, scripts): project + branch in,
a Build & Test build out. No files are uploaded.

POST /api/v1/test-runs names a Build & Test project (`repo`) and a branch,
optionally the platforms, cases and device ids. Everything is checked BEFORE
anything is recorded or built, and every problem is an error answer:

    400 bad_request            body not valid
    404 unknown_project        repo isn't a Build & Test project
    404 unknown_branch         the branch doesn't exist on the code host
    404 unknown_case           a requested case isn't in mt-tests/ on the branch
    422 no_cases               the branch has no test case
    422 invalid_device_line    a case's INSTRUCTION.txt has no or a malformed DEVICE line
    422 platform_unsupported   the build plugin's host can't build that platform
    422 no_build_script        the branch lacks that platform's build script
    409 devices_unavailable    a named device doesn't exist or can't run, or no
                               runnable device meets a case's DEVICE line;
                               the answer lists `problems` and `available_devices`
    502 plugin_unavailable     the build plugin can't be reached
    503 controller_unavailable the Mobile Controller can't be reached

Defaults are "everything on the branch": every case in mt-tests/, and the
platforms those cases' DEVICE lines need (or every platform the branch has a
build script for, when the plugin doesn't report DEVICE lines).

A device is runnable when the Mobile Controller lists it and its state check
isn't an error; a physical device must also be `available` (connected). A
locked phone counts (the run tries to unlock it; a warning says so). A
simulator or emulator may be shut down: the controller boots it on first use.

Stdlib only. app.py passes the controller's device list in, so this module
has no HTTP of its own beyond what builds.py does.
"""
import sys
from pathlib import Path

import builds

_SCRIPTS = str(Path(__file__).resolve().parent / "mt-tests" / "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
import device_requirements as dr  # noqa: E402 (the runner's DEVICE line parser, shared)

ROUTE = "/api/v1/test-runs"
KEYS = {"repo", "branch", "platforms", "cases", "devices"}
PLATFORM_LABELS = dr.PLATFORM_LABELS


def _error(message, status, code, **extra):
    return builds.BuildError(message, status, code, extra)


# ─── Request body ───

def parse_request(data):
    """The POST body -> {repo, branch, platforms|None, cases|None, devices|None}.
    Raises BuildError 400 bad_request."""
    if not isinstance(data, dict):
        raise _error("body must be a JSON object", 400, "bad_request")
    unknown = sorted(set(data) - KEYS)
    if unknown:
        raise _error(f"unknown field(s): {', '.join(unknown)} (allowed: {', '.join(sorted(KEYS))})",
                     400, "bad_request")
    repo = data.get("repo")
    if not isinstance(repo, str) or not builds.REPO_RE.match(repo.strip()):
        raise _error("repo must be the project's owner/repo", 400, "bad_request")
    branch = data.get("branch")
    if not isinstance(branch, str) or not builds.BRANCH_RE.match(branch.strip()):
        raise _error("branch must be a branch name", 400, "bad_request")
    out = {"repo": repo.strip(), "branch": branch.strip(), "platforms": None, "cases": None, "devices": None}

    platforms = data.get("platforms")
    if platforms is not None:
        if not isinstance(platforms, list) or not platforms \
                or any(p not in builds.PLATFORMS for p in platforms):
            raise _error(f"platforms must be a non-empty list of {', '.join(builds.PLATFORMS)}",
                         400, "bad_request")
        out["platforms"] = [p for p in builds.PLATFORMS if p in platforms]

    cases = data.get("cases")
    if cases is not None:
        if not isinstance(cases, list) or not cases \
                or any(not isinstance(c, str) or not builds.CASE_RE.match(c) for c in cases):
            raise _error("cases must be a non-empty list of case names", 400, "bad_request")
        out["cases"] = sorted(set(cases))

    devices = data.get("devices")
    if devices is not None:
        if not isinstance(devices, list) or not devices:
            raise _error("devices must be a non-empty list of device ids", 400, "bad_request")
        out["devices"] = builds.normalize_devices(devices)
    return out


# ─── Devices ───

def device_summary(device, friendly):
    """What an answer shows of a controller device."""
    dev_id = device.get("id") or ""
    return {"id": dev_id,
            "name": friendly.get(dev_id) or device.get("name") or device.get("model") or dev_id,
            "platform": device.get("platform") or "",
            "kind": dr.device_kind(device),
            "model": device.get("model") or "",
            "state": device.get("state") or "",
            "check": device.get("check")}


def not_runnable(device):
    """Why a listed device can't run a test now, or None when it can."""
    check = device.get("check") or {}
    if check.get("status") == "error":
        return "its state check failed" + (f": {check['reason']}" if check.get("reason") else "")
    state = device.get("state")
    if dr.device_kind(device) == "physical" and state and state != "available":
        return f"it is {state}, not available"
    return None


def _locked(device):
    return (device.get("check") or {}).get("status") == "locked"


def _label(device, friendly):
    name = device_summary(device, friendly)["name"]
    return name if name == device.get("id") else f"{name} ({device.get('id')})"


# ─── Pre-flight ───

def _cases_on_branch(repo, branch):
    """builds.list_cases with the error codes this API answers."""
    try:
        return builds.list_cases(repo, branch)
    except builds.BuildError as e:
        if e.status == 404:
            raise _error(f"branch {branch} not found in {repo}", 404, "unknown_branch",
                         repo=repo, branch=branch) from None
        if (e.status or 502) >= 500:
            raise _error(str(e), 502, "plugin_unavailable", **e.extra) from None
        raise


def _check_platform(platform, info, branch):
    host = info.get("platforms") or []
    if host and platform not in host:
        raise _error(f"build plugin {info.get('plugin')} can't build {platform} on its host "
                     f"(it builds {', '.join(host)})", 422, "platform_unsupported",
                     platform=platform, buildable=list(host))
    if (info.get("recipes") or {}).get(platform) is False:
        path = (info.get("recipe_paths") or {}).get(platform) or f".monkeytester/build-{platform}.sh"
        raise _error(f"{branch} has no {PLATFORM_LABELS[platform]} build script ({path})", 422,
                     "no_build_script", platform=platform, path=path)


def _buildable(info):
    host = info.get("platforms") or []
    recipes = info.get("recipes") or {}
    return [p for p in builds.PLATFORMS if (not host or p in host) and recipes.get(p) is not False]


def _case_requirements(info, cases):
    """{case: [requirement]} from the plugin's DEVICE lines, or None when the
    plugin doesn't report them. Raises 422 invalid_device_line."""
    devices = info.get("devices")
    if not isinstance(devices, dict):
        return None
    out, bad = {}, []
    for case in cases:
        reqs, error = dr.parse_device_lines(devices.get(case) or [])
        if error:
            bad.append({"case": case, "reason": error})
        out[case] = reqs
    if bad:
        raise _error("; ".join(f"{b['case']}: {b['reason']}" for b in bad), 422,
                     "invalid_device_line", problems=bad)
    return out


def prepare(data, list_devices, friendly=None):
    """Check a POST /api/v1/test-runs body against the project, the branch,
    the build plugin and the Mobile Controller. Returns the build to start:
    {repo, branch, platforms, cases, devices, warnings}. Raises BuildError
    with the status/code above.

    list_devices() -> (controller devices, error), app.get_controller_devices.
    friendly = {device id: Settings name}."""
    req = parse_request(data)
    repo, branch = req["repo"], req["branch"]
    friendly = friendly or {}

    cfg = builds.load_config()
    if not any(p["repo"] == repo for p in cfg["projects"]):
        raise _error(f"{repo} is not a Build & Test project (Settings → Configuration → Build & Test)",
                     404, "unknown_project", projects=[p["repo"] for p in cfg["projects"]])

    info = _cases_on_branch(repo, branch)
    on_branch = list(info.get("cases") or [])
    if req["cases"] is None:
        if not on_branch:
            raise _error(f"{branch} has no test case (mt-tests/<case>/INSTRUCTION.txt)", 422, "no_cases")
        cases = sorted(on_branch)
    else:
        missing = [c for c in req["cases"] if c not in on_branch]
        if missing:
            raise _error(f"case(s) not on {branch}: {', '.join(missing)}", 404, "unknown_case",
                         cases=missing, available_cases=sorted(on_branch))
        cases = req["cases"]
    requirements = _case_requirements(info, cases)

    devices, error = list_devices()
    if error:
        raise _error(error, 503, "controller_unavailable")
    devices = devices or []
    by_id = {d.get("id"): d for d in devices}
    runnable = [d for d in devices if not not_runnable(d)]
    available = [device_summary(d, friendly) for d in runnable]

    # Platforms: asked for, else what the named devices or the cases need,
    # else everything the branch can build.
    if req["platforms"] is not None:
        platforms = req["platforms"]
    elif req["devices"]:
        platforms = [p for p in builds.PLATFORMS
                     if any((by_id.get(i) or {}).get("platform") == p for i in req["devices"])]
    elif requirements is not None:
        platforms = [p for p in builds.PLATFORMS
                     if any(r["platform"] == p for reqs in requirements.values() for r in reqs)]
    else:
        platforms = _buildable(info)
    for platform in platforms:
        _check_platform(platform, info, branch)

    problems, warnings = [], []
    if req["devices"]:
        for dev_id in req["devices"]:
            device = by_id.get(dev_id)
            if device is None:
                problems.append({"device": dev_id, "reason": "not found on the Mobile Controller"})
                continue
            why = not_runnable(device)
            if why:
                problems.append({"device": dev_id, "reason": why})
            elif platforms and device.get("platform") not in platforms:
                problems.append({"device": dev_id,
                                 "reason": f"a {PLATFORM_LABELS.get(device.get('platform'), '?')} device, "
                                           f"but this run builds only {', '.join(platforms)}"})
            elif _locked(device):
                warnings.append(f"{_label(device, friendly)} is locked; the run tries to unlock it")
    elif requirements is not None:
        pool = [d for d in runnable if d.get("platform") in platforms]
        for case in cases:
            for r in requirements[case]:
                if r["platform"] not in platforms:
                    reason = f"needs {PLATFORM_LABELS[r['platform']]}, which this run doesn't build"
                else:
                    reason = dr.unmet(r, pool, friendly)
                    if reason and not dr.unmet(r, devices, friendly):
                        listed = [d for d in dr.matching_devices(r, devices, friendly) if d not in pool]
                        reason = "; ".join(f"{_label(d, friendly)} can't run: {not_runnable(d)}"
                                           for d in listed) or reason
                if reason:
                    problems.append({"case": case, "line": r["raw"], "reason": reason})
                else:
                    warnings.extend(f"{_label(d, friendly)} is locked; the run tries to unlock it"
                                    for d in dr.matching_devices(r, pool, friendly) if _locked(d))
    else:
        for platform in platforms:
            if not any(d.get("platform") == platform for d in runnable):
                problems.append({"platform": platform,
                                 "reason": f"no runnable {PLATFORM_LABELS[platform]} device "
                                           "on the Mobile Controller"})
    if problems:
        raise _error("devices not available: " + "; ".join(_describe(p) for p in problems), 409,
                     "devices_unavailable", problems=problems, available_devices=available,
                     platforms=platforms)
    if not platforms:
        raise _error(f"nothing to build: {branch} has no build script this build plugin can run", 422,
                     "no_build_script")
    return {"repo": repo, "branch": branch, "platforms": platforms, "cases": cases,
            "devices": req["devices"] or [], "warnings": sorted(set(warnings))}


def _describe(problem):
    where = problem.get("device") or problem.get("case") or problem.get("platform") or ""
    line = f" ({problem['line']})" if problem.get("line") else ""
    return f"{where}{line}: {problem['reason']}"


# ─── State ───

def view(build, run_result, host=""):
    """A build record as GET /api/v1/test-runs/<id> answers it.
    run_result(run_id) -> app.get_run_result's dict."""
    state = build.get("state") or ""
    runs = []
    for run in build.get("runs") or []:
        run_id = run.get("run_id") or ""
        result = run_result(run_id) if run_id else {}
        runs.append({"run_id": run_id, "case": run.get("case") or "",
                     "platforms": list(run.get("platforms") or []),
                     "status": result.get("status") or run.get("status") or "",
                     "reason": result.get("reason"),
                     **{k: result.get(k, 0) for k in ("passed", "failed", "total")},
                     "url": f"http://{host}/test?run={run_id[len('run_'):]}" if host and run_id else ""})
    return {"id": build.get("id"), "state": state, "done": state in builds.TERMINAL_STATES,
            "passed": state == "passed", "error": build.get("error") or "",
            "repo": build.get("repo") or "", "branch": build.get("branch") or "",
            "platforms": list(build.get("platforms") or []), "cases": list(build.get("cases") or []),
            "devices": list(build.get("devices") or []), "ci_url": build.get("ci_url") or "",
            "created": build.get("created"), "runs": runs,
            "status_url": f"{ROUTE}/{build.get('id')}"}
