# MonkeyTester — Architecture

> **If the architecture changes (new services, new ports, new components, major refactor), update this file and note it in AGENTS.md.**

## System Diagram

> **Note:** IP addresses in this document (`192.168.1.10` for the Linux host, `192.168.1.20` for the Mac, `192.168.1.100:5555` for an Android phone) are examples only. Don't use them as-is; replace them with your own machines' addresses.

```
        Linux host (192.168.1.10)                  Mac (192.168.1.20)
┌──────────────────────────────────────┐   ┌───────────────────────────────────┐
│ MonkeyTester (this repo)             │   │ MonkeyTester-Plugin-Mobile-Controller    │
│                                      │   │ (separate repo)                   │
│  app.py :8089                        │   │                                   │
│   ├─ web UI and run results          │   │  device_controller.py :8090       │
│   ├─ device list / frame / stream ───┼──►│   ├─ Appium, devicectl ─► iPhone  │
│   │  proxies                         │   │   └─ adb, ffmpeg ─► Android       │
│   ├─ launches runs                   │   │                                   │
│   └─ builds.py ─ build_plugin_client ┼─┐ └───────────────────────────────────┘
│  run_on_device.py                    │                    ▲
│   └─ test_runner_core.py             │                    │ HTTP
│       ├─ controller_client.py ───────┼────────────────────┘
│       ├─ vision_analyzer.py ─► vision model API
│       └─ plugin_client.py ───────────┼──┐  HTTP, PLUGIN_API.md (config.json plugins / MT_PLUGINS import)
└──────────────────────────────────────┘  │
                                          ▼
                          ┌───────────────────────────────────┐
                          │ Device plugins (separate repos),  │
                          │ on the Linux host or the Mac      │
                          │  MonkeyTester-Plugin-Esp32 :8091  │
                          │   └─ esptool, serial ─► ESP32     │
                          └───────────────────────────────────┘

 builds.py ── HTTP, BUILD_PLUGIN_API.md (build_config.json) ──►┌────────────────────────────────────┐
                                                              │ Build plugin: build-local :8094    │
                                                              │ (separate repo, on the build host) │
                                                              │   ├─ fetches the branch ◄── Gitea  │
                                                              │   │   or GitHub (read-only token)  │
                                                              │   ├─ runs the app repo's per-platform build scripts
                                                              │   ├─ log / cancel for the build    │
                                                              │   └─ uploads with GET /ci/submit.py ─┼─► POST /api/run-test (build_request) ─► app.py
                                                              └────────────────────────────────────┘
```

MonkeyTester holds the web view and decides what to do next by combining the vision
model's answers with the test steps. It has no adb, Appium, devicectl or capture
code. The Mobile Controller's HTTP API (`API.md` in that repo) is the only coupling,
and it knows nothing about tests or vision models.

Other hardware is reached through **device plugins**: separate services, each owning one
kind of hardware, that implement the contract in `PLUGIN_API.md` (health, devices,
actions with param schemas, and jobs). MonkeyTester-Plugin-Esp32 (port 8091, Linux or Mac) is the
first. Tests call them with steps named after the plugin (`ESP32-SERVER: expect`); the plugins to use come from the `plugins`
map in `Run/config.json` (Settings → Plugins, Test Plugins section; a `MT_PLUGINS` environment variable
is imported into that map once at viewer start and ignored after that).

Builds are reached through **build plugins**: separate services that implement
`BUILD_PLUGIN_API.md` (health, code host config, repo check, branches, cases, start a build,
build state, build log, cancel, example build script). `build-local` (port 8094, the
MonkeyTester-Plugin-Build-Local repo) fetches the branch from **Gitea or GitHub** with a read-only
token, runs the app repo's per-platform build scripts (`recipes` in `/health`, e.g.
`.monkeytester/build-android.sh`) on its own host — a Mac builds Android and iOS, a Linux host
Android only — and uploads the apps with the viewer's `GET /ci/submit.py` and `--no-wait`, so
the run attaches to the build. The plugin also answers `GET /builds/<ref>/log` (which the viewer
proxies so build.html can tail it while the build runs) and `POST /builds/<ref>/cancel`. The
plugin holds the code host's URL and token; the viewer keeps only the plugin address, optional
pairing token and the projects (`build_config.json`), and never sees a code host token. Another
build system needs only a plugin that implements the same contract.

## Component: app.py (port 8089)

**Framework:** Python ThreadingHTTPServer + SimpleHTTPRequestHandler

**Responsibility:** Web UI, test result viewer, API endpoints, device proxies.

`app.py` keeps the routing (`TestViewerHandler`) and the run/plugin/controller helpers that
tests patch at `app.<name>`. Cohesive, self-contained parts live in their own root modules,
and `app.py` re-exports their names:

| Module | Holds |
|--------|-------|
| `auth_routes.py` | `AuthRoutesMixin` (mixed into `TestViewerHandler`): the login gate `_authorize` (session, CSRF, CI/API/runner tokens, build upload), cookie helpers, `PUBLIC_GET`/`PUBLIC_POST`/`API_PREFIXES`, and the login, logout, own-password, users, CI-token and API-token routes |
| `run_upload.py` | `parse_multipart_form` and `plan_test_upload` (+ payload/snapshot checks and the upload limits) for `POST /api/run-test` |
| `device_actions.py` | `validate_device_action`, the remote-control allowlist and bounds, `DEVICE_ID_RE` |
| `ui_assets.py` | `THEMES`, `theme_info`, `SHARED_CSS`, `THEMES_CSS`, `SETTINGS_CSS`, `SHARED_JS` |
| `security_utils.py`, `viewer_auth.py`, `builds.py`, `build_plugin_client.py`, `run_requests.py`, `recorder.py` | as before (hardening helpers, accounts/tokens, Build & Test, integrations, Record test) |

```
TestViewerHandler (HTTP request handler)
  ├─ GET: pages (index/dashboard, test, logs, player, stream, build, config, plugins, plugins/docs/<name>, run-status, users, login;
  │        redirects: device-config, configuration, models, copilot → plugins; appearance, settings → config;
  │        any old /<page>.html → 301 to the extensionless URL)
  ├─ GET: API endpoints (runs, test data, metadata, dashboard)
  ├─ POST: /api/run-test (build plugin upload of app + tests for a known build, launch run_on_device.py)
  ├─ POST: /api/config, /api/config/devices
  ├─ Build & Test: /api/config/build*, /api/builds* incl. /log and /cancel (builds.py → build plugins), GET /ci/submit.py
  ├─ Integrations: POST /api/v1/test-runs, GET /api/v1/test-runs/<id> (API token; run_requests.py checks, then builds.py)
  ├─ Controller proxies: /devices, /api/devices/events, /stream/{id}, /api/frame/{id},
  │                      /api/device-screen/{id}, POST /api/device-action/{id}
  ├─ Upload app: POST /api/apps, POST /api/apps/{entry_id}/install (staged until installed)
  ├─ Record test: /api/record/* (recorder.py; steps from the AI plugin, Open PR via the build plugin)
  ├─ Plugins: /api/plugins, /api/config/plugins*, /api/config/controller, GET /plugins/docs/<name>
  ├─ Health: /health (open), /api/status (each dependency's state)
  └─ Static file serving: /static/<run>/<path>, /convert-video/<run>/<video>
```

### Template System
All HTML pages use `{{CSS}}` and `{{JS}}` placeholders replaced at serve time by `SHARED_CSS` and `SHARED_JS` constants defined in `ui_assets.py` (re-exported by app.py).

### Run Management
- Scans `Run/` for run directories
- Reads `run_metadata.json` for status, pass/fail counts
- Checks `pending_tests.json` for active runs

### Web Video Conversion
- `/convert-video/<run>/<video>` converts saved MP4s to WebM (VP9 + Opus)
- Cache in `Run/.cache/`, keyed by MD5 of video path + mtime + size; ffmpeg writes a temp
  `.part` file that is renamed in only on success, so a failed or timed-out conversion is never served

### Test Launching (/api/run-test)
1. Hand-parse multipart/form-data (stdlib only)
2. Resolve targets: the chosen device ids; for a build plugin upload (platform mode), the devices ticked in the build's Build & Test form (`devices` on the build record, passed as `--device`), else none, and the runner picks them from the cases' `DEVICE` lines
3. Stage files in `Run/.uploads/<upload_id>/`
4. Launch `run_on_device.py` as a detached subprocess
5. Poll `Run/` for the new run directory (up to 15s) and return `run_id`
6. Background thread waits for the subprocess and cleans up staging

CI uploads through the same route (see `ci/mt-submit/` and "API — CI" in `AGENTS.md`). Runs submitted to the viewer execute one after another in submission order, Android and iOS alike (they share the one ESP32 board): each runner is started with the previous run's process id (`--after-pid`) and waits, in phase `queued`, until that run has finished. Runs also queue per device with a `flock` under `Run/.locks/`.

## Component: Runner

`run_on_device.py` resolves the test files first, then picks the run's devices: the `--device` ids, or every controller device a case's `DEVICE` line selects (only the platforms with an app or a build error in platform mode). It waits up to `MT_DEVICE_CONNECT_WAIT_SECS` for a phone it needs, never for a simulator or emulator (the controller lists them all and boots one on first use). `test_runner_core.plan_device_tests` then decides per device which tests it runs (the cases one of whose lines selects it) and which tests are UNAVAILABLE for every device (no or a malformed `DEVICE` line, or a line the run's devices can't meet). The parser and matcher live in `device_requirements.py`, shared with the viewer's Build & Test form. Each device runs its tests through `test_runner_core.py`; a failure cancels that device's remaining tests, UNAVAILABLE ones stay UNAVAILABLE. The root `run_metadata.json` lists each device's `tests`, so the run page shows a device only under its own tests. An unreachable controller or a controller on another API version fails the run with that reason.

Every device operation is an HTTP call in `controller_client.py`. Coordinates are device pixels everywhere, and the press overlay gets each tap and swipe from `press_events.py`.

`SCRIPT` and `DIAGNOSE` steps run on this host, not on the Mac.

Plugin steps (`<NAME>: <action> …`; the name is uppercase and not one of
`plugin_client.RESERVED_STEP_NAMES`, the built-in commands) go through `plugin_client.py`.
`parse_steps` keeps `command` = `plugin` = the name; at run time `execute_step` runs
`<AI name>: VERIFY|CLICK|INPUT <text>` through the vision code paths (the AI's current name
comes from its `/health` at run start, `resolve_ai_plugin_name`, fallback `AI`) and relays
every other plugin step — including other AI actions — as a job. The retired `PLUGIN:` step
and bare `VERIFY:`/`CLICK:`/`INPUT:` lines are parse errors naming the replacement.
On the first use of a plugin in a run it
checks `GET /health` (contract `monkeytester-plugin`, version 1) and caches
`GET /actions`, whose param schemas turn `key=value` strings into int, float, bool or
JSON. The step posts a job, loops on `GET /jobs/<id>?wait=30` until the job is terminal,
prints the job's log into the console log, and passes only on `passed`. If the job isn't
done 15 seconds after its timeout, the runner cancels it and fails the step.
A plugin step may carry an inline block (indented lines up to `END`). The parser
(`parse_steps` in `step_parser.py`, re-exported by `test_runner_core.py`; used for test files
and `INSTRUCTION.txt`, whose header `parse_instruction_options` reads too) keeps
the block on the step as `block`, so its lines are never parsed as steps; at run time the
lines get `${VAR}` substitution and are sent joined with `\n` as the `script` param, and
only to an action whose schema has `script`. A block without `END` or a stray `END` gives
a step with an `error` that fails when it runs.

`DIFF: SNAPSHOT` and `DIFF: ASSERT_LAYOUT` steps (see `SNAPSHOTS.md`) are plugin steps on the
DIFF plugin (MonkeyTester-Plugin-Diff, a separate repo, default `127.0.0.1:8095`), which compares
and keeps no state. The runner captures: the actions' params marked with a `source`
(PLUGIN_API.md, "Runner-supplied params") are filled from the controller (`/frame` uploaded
as a PNG through the plugin's `POST /uploads`, `/screen` with `scale`, `/elements`), the
platform, record mode, the step's raw arguments and a zip of the baselines in
`<test dir>/snapshots/` (they arrive with the upload). The plugin picks the
`<platform>/<W>x<H>@<scale>x/<name>.png` baseline itself. From a SNAPSHOT-shaped result the
runner writes `<name>.actual.png` / `.diff.png` / `.baseline.png` into the test's outputs and
the same `step.snapshot` detail as before, so the viewer is unchanged. A missing baseline fails
like a mismatch. `--record-snapshots` saves candidates without
comparing and marks the run `record_snapshots` in its metadata, so `/api/runs/<run>/result`
reports `recording`, never `passed`. `--case` stores the case name, which
`/api/runs/<run>/snapshots.zip` uses to lay out new baselines.

## Live View

- **Android:** the page shows `/stream/{id}`, MJPEG proxied from the controller.
- **iOS:** the run page polls `/api/frame/{id}`. The Devices page (`stream.html`) tries
  `/stream/{id}` first (controllers that stream iOS) and polls `/api/frame/{id}` when the stream
  fails (older controllers answer 404 `stream_unsupported`, which the proxy turns into a 502).

### Remote control (Devices page)

`stream.html` maps a pointer on the picture to device pixels: the picture's box inside the
`<img>` (object-fit letterboxing) gives a 0–1 fraction, scaled by the controller's
`GET /devices/{id}/screen` size (`/api/device-screen/{id}`) when its aspect ratio matches the
picture, else by `naturalWidth`/`naturalHeight`. Pointer events: < 10 CSS px of travel and
< 500 ms is a tap, < 10 px held ≥ 500 ms is a long-press (`duration_ms` = hold, 500–5000),
anything else a swipe (`duration_ms` = drag time, 100–2000). Inputs POST to
`/api/device-action/{id}`; `app.validate_device_action` allowlists tap, swipe, long-press, text
(≤ 500 chars) and the Mobile Controller's home, back, recents and swipe-back
actions (relayed as-is), bounds every int, drops unknown keys, and
`post_device_action` relays to the controller's `POST /devices/{id}/actions` with the controller
token. Controller errors come back as `{error, code, controller_status}` (400/404/409 kept,
everything else 502). The route sits behind the same session + same-origin (CSRF) gate as every
other POST. In polling mode the page fetches a new frame right after each action.

### Upload app (Devices page → Apps)

There is no app library and no list of recent uploads (user decision, PR #31). An upload is
staged in `Run/apps/<entry_id>/` only until it is installed: `app.apk` or `app.ipa` (a fixed
name; the user's filename is display-only, sanitized into `meta.json`) plus `meta.json` `{id,
filename, platform, size, sha256, uploaded_at, uploaded_by}`. `entry_id` is 16 random hex
chars (one entry per upload); `platform` comes from the extension (`.apk` android, `.ipa` ios)
and the body must start with the zip magic.

- `POST /api/apps?filename=` streams the raw body in 1 MiB chunks into a `.staging-<uuid>/`
  dir inside `Run/apps/` (hashing as it goes), then renames it to `<entry_id>/`, so a partial
  upload never shows up. `do_POST` gives this route the `MT_MAX_UPLOAD_MB` cap instead of the
  1 MiB JSON cap.
- `POST /api/apps/{entry_id}/install {device, launch=true}` checks the device in
  `get_controller_devices()` (404 not connected, 400 platform mismatch), streams the file to the
  controller's `POST /devices/{id}/apps` (900 s timeout; errors mapped like
  `post_device_action`, plus 413 kept), then launches with the controller action
  `{"action": "launch", "bundle_id": app_id}` through `post_device_action`. No `app_id`
  reported → not launched, with a `launch_error` asking to update the controller. A launch
  failure never turns the install into an error. **The entry is deleted when this call answers,
  whatever the outcome**; to retry, the page uploads again (a second install of the id → 404).
- Uploads never installed (page closed mid-way) and staging leftovers are deleted after
  `APP_STAGE_MAX_SECS` (1 h, by mtime): on every upload and at viewer startup
  (`prune_stale_app_uploads`).
- `apps` is not a `run_N` name: run routes and `delete_runs` refuse it and `get_runs` skips it.
- A run's own apps are a different thing: kept in `Run/run_N/apps/` and offered by test.html's
  Download menu (`/api/runs/<run>/downloads`, `/api/runs/<run>/apps/<platform>`).

Recordings are made on the controller and downloaded to the run's `outputs/` when they stop.

## Configuration Files

| File | Purpose |
|------|---------|
| `Conf/device_names.json` | Device id → friendly name |
| `Run/config.json` | Viewer config: video size, theme, Test Variables, the `plugins` map (device and build plugin registrations), the AI plugin address (`visual_plugin_url`) and pairing token, the Mobile Controller address (`controller_url`) |
| `build_config.json` | Build & Test projects `[{repo, plugin, branch}]` (0600, git-ignored) |
| `auth_config.json` | Accounts and sessions (0600, git-ignored) |
| `service_tokens.json` | CI token, API token and the tokens the viewer sends to the Mobile Controller and plugins (0600, git-ignored) |
| `Run/.builds/` | Build records, one `build_<12 hex>.json` per Build & Test build |
| `Run/.uploads/` | Transient staging for web-uploaded apps and tests |
| `Run/apps/` | Devices page uploads staged until installed (deleted by the install call, or after 1 h), one `<entry_id>/` dir each (`app.apk`/`app.ipa` + `meta.json`) |
| `Run/run_N/apps/` | The `.apk` / `.ipa` (or iOS `.zip`) the run was started with + `meta.json` (uploaded names); deleted with the run |
| `Run/.cache/` | WebM conversion cache |

## Talking to other components

All three services fail the same way, `{"error": {"code", "message"}}` with a meaningful
status, and all report `{ok, service, api_version}` from an open `GET /health`.

| Client | Talks to | Version check |
|--------|----------|---------------|
| `controller_client.py`, `app.py` | Mobile Controller API version 2 | At the start of each run, and in `/api/status` |
| `vision_analyzer.py`, `screenshot_diff.py` | Any OpenAI-style chat completions endpoint, normally MonkeyTester-Plugin-AI | In `/api/status`, for MonkeyTester-Plugin-AI |
| `plugin_client.py`, `app.py` | Device plugins, `PLUGIN_API.md` contract_version 1 | On a run's first step for each plugin, and in `/api/status` |
| `build_plugin_client.py`, `builds.py` | Build plugins, `BUILD_PLUGIN_API.md` contract_version 1 | When a plugin is registered (stored only if `/health` matches), and on every Settings load |

Device plugins report errors as `{"error": "<message>", "code": "<code>"}` (their own
contract); `plugin_client.py` also accepts the `{"error": {"code", "message"}}` shape.

**Vision calls** all go through `vision_analyzer.chat()`, so timeouts, auth and retries match.
It retries a refused connection or a 502, 503 or 504 twice, because a model that's restarting
recovers by itself. It doesn't retry other errors or a timeout, and it raises `VisionError` with
the reason. The 310 second timeout is longer than MonkeyTester-Plugin-AI's own limit of 300, so its
answer arrives first.

**Vision provider** is the MonkeyTester-Plugin-AI plugin's choice, not the viewer's: the runner always
posts to the plugin's `/v1/chat/completions` with the pairing token, and the plugin answers with
its local model, forwards to a remote OpenAI-compatible server (Remote server: address, model,
resize switch and optional API key, all stored by the plugin), or forwards to GitHub Copilot
(Settings → Plugins → AI → Configure). The plugin's own address is added on
the same page (Test Plugins Add row) and stored in `Run/config.json` as `visual_plugin_url` — the one source for the
viewer and the runner — except in managed mode, where a launcher app passes
`MT_MANAGED_AI_PLUGIN_URL` + `MT_MANAGED_AI_PLUGIN_TOKEN` (both required) and those win in the
viewer and the runner (inherited env) without being written to config.json; the panel then shows
the address read-only and the API refuses address/token edits with 409. An `AI` (or legacy `monkeytester-ai`) entry in
`MT_PLUGINS` is imported once at viewer start (logged, skipped in managed mode) and then ignored; the other device plugins are added on the same **Test Plugins**
Add row (the `plugins` map in `Run/config.json`; a
`MT_PLUGINS` environment variable is imported into that map once at viewer start and
ignored after that). The plugin keeps the GitHub sign-in; the viewer stores no GitHub token and has no
Copilot code. A config.json still saying `visual_provider: "copilot"` stops the runner at start.

**Vision settings** come from the environment unless an endpoint is saved in Settings, which wins.
(Legacy: an old launcher app used this and the managed mode above; both stay
harmless when the variables are unset.)

**Device lists** can be partial. If one platform fails, the other's devices stay usable and the
reason appears as the error next to them.

## Security

- Every GET and POST path is checked by `has_path_traversal` before routing, because run names
  and file paths from URLs are joined onto `Run/`. Behind that, `security_utils.py` holds the
  shared checks: run routes accept only `run_N` names, and every route that maps a URL or upload
  name to a file (`/static/`, `/convert-video/`, `/fonts/`, staged uploads) goes through
  `safe_join(root, *parts)` (realpath + commonpath, so symlinks out of the root 404 too).
- Request limits: POST bodies need a `Content-Length` (chunked → 411); JSON bodies are capped at
  1 MiB, `/api/run-test` uploads (read into memory) and `/api/apps` uploads (streamed to disk) at
  `MT_MAX_UPLOAD_MB` (default 600 MiB) — 413 when over; malformed or non-object JSON is 400. The handler has a 60 s socket timeout
  (per socket operation, so the SSE streams keep working).
- Every response carries `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` and
  `Referrer-Policy: same-origin`; an exception in a route is logged server-side and answered with
  500 `{"error": "internal server error"}`, never a traceback; an unknown GET is 404.
- Request values that reach the runner's argv (device ids, branch, iOS bundle id, case) are
  allowlisted; subprocesses use argv lists, no shell — except the `SCRIPT`/`DIAGNOSE` test steps,
  which run the test author's shell command by design. `Run/config.json` is written 0600.
  `GET /api/config` leaves its tokens out, and `POST /api/config` refuses the keys a dedicated,
  validating route owns (`visual_api_key`, `visual_plugin_url`, `visual_plugin`, `plugins`,
  `controller_url`).
  See `SECURITY.md` ("Code hardening").
- **Login is always required** (`viewer_auth.py`). Every page and API needs a session except
  `/login`, its fonts, `/health`, `/api/auth/status`, `POST /api/login`, `/api/logout`,
  `/api/theme` and `GET /ci/submit.py`. Pages without a session 302 to `/login?next=…`, APIs
  401. There is no sign-up: with no users, `admin`/`admin` is seeded (startup warning, banner
  for the admin until changed); admins create the other accounts on Settings → Users.
- Accounts: `auth_config.json` (0600) — `users {name: {password_hash, role, created_at}}`
  (scrypt, per-user salt; an old bare SHA-256 hash is accepted once and rehashed; plaintext is
  never accepted) and `sessions {sha256(token): {user, created}}`. Cookie `mt_auth_<port>`
  (old shared `mt_auth` still read),
  `HttpOnly; SameSite=Strict` (no `Secure`: the viewer serves plain HTTP). Per-IP login
  throttle: after 5 failures each further failure doubles the wait (429 + `Retry-After`).
- CSRF: a cookie-authenticated POST must carry an `Origin` (else `Referer`) whose host equals
  `Host`, else 403.
- CI token (`Authorization: Bearer`, `hmac.compare_digest`) opens only `POST /api/run-test` and
  `GET /api/runs/<run>/result`. Without it, `/api/run-test` takes an upload only for a viewer
  build that is still waiting for its upload (no run attached yet) — how build-local uploads.
- API token (`Authorization: Bearer`, `hmac.compare_digest`, Settings → Configuration → API token)
  opens only `POST /api/v1/test-runs` and `GET /api/v1/test-runs/<id>`: integrations (n8n) start
  a Build & Test build by project + branch, with no files. `run_requests.py` checks the project,
  branch, cases, build scripts and runnable controller devices before anything is recorded, and
  answers every failure as an error (409 `devices_unavailable` lists the runnable devices).
- The runner proves itself on `POST /api/press-event` with `MT_RUNNER_TOKEN`, a secret made at
  each viewer start and passed in the runner's environment.
- Service tokens (Mobile-Controller, every plugin) live in `service_tokens.json` (0600,
  plaintext at rest); the viewer's environment mirrors that file (old token env vars dropped),
  so the runner inherits exactly the Settings values. See `SECURITY.md`.

## Testing

```bash
python3 -m unittest discover -s tests -t .
```

These use stubs for the controller, the vision model and a build plugin (`tests/fake_build_plugin.py`), and run the real `app.py` server. The
same command is in `flake.nix` (`nix run .#tests`) and `.github/workflows/test.yml`.

## External Dependencies
- MonkeyTester-Plugin-Mobile-Controller, on the Mac, for all device access
- `ffmpeg`, for WebM conversion of saved videos
- Vision model API (Qwen2.5-VL or similar), called by `vision_analyzer.py`
- Device plugins such as MonkeyTester-Plugin-Esp32, optional, only for tests with plugin steps
- MonkeyTester-Plugin-Diff (`DIFF`, port 8095 on `127.0.0.1`), only for tests with `DIFF: SNAPSHOT` / `DIFF: ASSERT_LAYOUT` steps: compares what the runner captured, keeps no state
- A build plugin (MonkeyTester-Plugin-Build-Local, `build-local`, port 8094), for Build & Test: it fetches the code from Gitea or GitHub and builds it on its own host

## Nix Flake
`flake.nix` provides a dev shell with Python 3 and ffmpeg. The viewer and runner need only the standard library. Use `nix develop -c ...` on a fresh machine.
