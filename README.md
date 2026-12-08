# MonkeyTester

AI-driven MonkeyTester testing: a vision model drives a device through a test
suite, with a live viewer that shows what the test is doing — including the
exact screen position where it is pressing.

## Architecture

MonkeyTester is the web view and the orchestration between the vision model and the
device. Devices are owned by a separate service,
MonkeyTester-Plugin-Mobile-Controller,
which runs on a Mac. The two talk only over HTTP.

> **Note:** IP addresses in this document (`192.168.1.10` for the Linux host, `192.168.1.20` for the Mac, `192.168.1.100:5555` for an Android phone) are examples only. Don't use them as-is; replace them with your own machines' addresses.

```
        Linux host (192.168.1.10)                 Mac (192.168.1.20)
┌─────────────────────────────────────────┐   ┌──────────────────────────────────┐
│  viewer (app.py) :8089                  │   │  MonkeyTester-Plugin-Mobile-Controller  │
│   ├── serves the run pages              │   │  :8090                           │
│   ├── /stream/<id>, /api/frame/<id> ────┼──►│   ├── Appium, devicectl          │
│   └── press overlay (tap/swipe markers) │   │   └── adb, ffmpeg                │
│                                         │   └──────────────────────────────────┘
│  test runner (run_on_device.py)         │              ▲            │
│   └── controller_client.py ─────────────┼──────────────┘            ▼
└─────────────────────────────────────────┘                   iPhone, Android phone
```

Coordinate space is **device pixels** everywhere (vision model, input, screenshot
dimensions), so press markers land exactly where the test pressed.

Build & Test adds a third service: a **build plugin** (`build-local`, port 8094) on the host that
builds the app — it fetches the branch from Gitea or GitHub, runs the app repo's build scripts
there and uploads the apps back to the viewer (see [Build & Test](#build--test)). The viewer
never talks to a code host and never holds its token.

## Install

The viewer (`app.py`) and the test runner (`mt-tests/scripts/`) use only the Python
standard library, so there is no `pip install` step. They need:

| Dependency | Why | Required |
|---|---|---|
| Python 3.10 or newer | viewer, runner, tests | yes |
| `ffmpeg` with libvpx (VP9) and libopus | converts recordings to WebM for the run page | for videos |
| `git` | clone the repo | yes |
| Pillow | only `mt-tests/scripts/generate_placeholders.py` | no |

Phones are driven by MonkeyTester-Plugin-Mobile-Controller
on a Mac and the vision model by MonkeyTester-Plugin-AI;
ESP32 boards by MonkeyTester-Plugin-Esp32
and MonkeyTester-Plugin-Server; `DIFF: SNAPSHOT` / `DIFF: ASSERT_LAYOUT` steps by
MonkeyTester-Plugin-Diff.
Build & Test builds your app through a build plugin (see [Build & Test](#build--test)).
Each is a separate repo with its own install steps, and none of them is needed to install
the viewer or run its tests.

Clone this repository from wherever you got it (`git clone <repo-url>`) and
work from the checkout:

```bash
git clone <MonkeyTester repository URL> MonkeyTester
cd MonkeyTester
```

### With Nix (Linux or macOS)

Needs Nix with flakes enabled (`experimental-features = nix-command flakes` in
`~/.config/nix/nix.conf`). Nothing else to install; run these from the repo root,
because the viewer keeps its state (`Run/`, `Conf/`, `build_config.json`) next to `app.py`:

```bash
nix run .#tests            # the CI unit tests
nix run . -- 8089          # the viewer on 0.0.0.0:8089
nix develop                # a shell with python3 + ffmpeg (+ Pillow), for python3 app.py etc.
```

### Without Nix

**Debian / Ubuntu:**

```bash
sudo apt-get update
sudo apt-get install -y python3 ffmpeg git
```

**Fedora:** `sudo dnf install -y python3 ffmpeg git` (ffmpeg comes from RPM Fusion).

**macOS (Homebrew):**

```bash
brew install python ffmpeg git
```

Optional, only for `generate_placeholders.py`: `python3 -m pip install --user pillow`
(or the OS package, e.g. `python3-pil`).

### Verify

```bash
python3 --version          # 3.10 or newer
ffmpeg -hide_banner -encoders | grep -E 'libvpx-vp9|libopus'   # both listed
python3 -m unittest discover -s tests -t .   # or: nix run .#tests
```

`nix run .#tests` and CI (`.github/workflows/test.yml`) run the same command (every `tests/**/test_*.py`); the tests need no
devices, controller or vision model. Then start the viewer (next section) and check
`curl -s localhost:8089/health` answers `{"ok": true, ...}`.

## Running it

Set up the Mobile Controller on the Mac first (see its README), then:

```bash
CONTROLLER_URL=http://192.168.1.20:8090 python3 app.py 8089
# or, with Nix: CONTROLLER_URL=http://192.168.1.20:8090 nix run . -- 8089
# optional, only if the controller is started with CONTROLLER_TOKEN:
# CONTROLLER_TOKEN=<token>
# optional: cap on one /api/run-test or /api/apps upload in MiB (default 600):
# MT_MAX_UPLOAD_MB=600
```

### Signing in

The viewer always requires a login. On the first start (no users in `auth_config.json`) it
creates ONE account, **username `admin`, password `admin`**, and logs a warning. **Sign in and
change that password immediately** (Settings → Configuration → Account): until you do, anyone
on the network can sign in, and a warning banner stays on every page. There is no sign-up:
an admin creates every other account on **Settings → Users** (create, reset password, change
role, delete; you can't delete yourself or the last admin). Admins also manage the CI token
and the service tokens; users can do everything else. Lost the only admin password? Stop the
viewer, delete `auth_config.json` and start it again (admin/admin is seeded again).

Tokens the viewer sends to other services are set in **Settings → Configuration → Service
tokens** (admins): the Mobile-Controller token (`X-Controller-Token`) and each plugin's token
(`X-Plugin-Token`). Each is checked against the service before it is saved, kept in
`service_tokens.json` (mode 0600, plaintext at rest) and never shown again. The old
environment variables `CONTROLLER_TOKEN` / `IOS_CONTROLLER_TOKEN`, `PLUGIN_TOKEN` /
`MT_PLUGIN_TOKEN_<NAME>` and `MT_CI_TOKEN` are imported once on the first start, then ignored.
See `SECURITY.md` for the threat model and what is not covered (no TLS: use a VPN).

**Settings → Configuration → Appearance** has a Theme dropdown: MonkeyTester Dark (default)
and Light, Catppuccin (Latte, Frappé, Macchiato, Mocha), Dracula, Nord, Gruvbox (dark, light),
Solarized (dark, light), Tokyo Night, One Dark and GitHub (dark, light). The choice is saved
in `Run/config.json` and applies to every page.

Request limits and hardening (path checks, 1 MiB JSON cap, upload cap → 413, security headers)
are listed in `SECURITY.md` under "Code hardening".

This needs a Mobile Controller and, if you use it, a MonkeyTester-Plugin-AI on API version 2.
Open `/api/status` to check that the viewer can reach both. The Mobile Controller's address can
also be set (and later changed) on **Settings → Plugins → Controller Plugin**; once saved there,
`CONTROLLER_URL` is ignored. For the vision model, add the MonkeyTester-Plugin-AI service on
**Settings → Plugins**, in the **Test Plugins** section's Add row: its address (e.g.
`http://192.168.1.20:8091`) and pairing token. There is no name field: the plugin names
itself through its `/health`, and the viewer recognises the AI plugin there and checks the
token before it saves anything. The address goes into `Run/config.json` as
`visual_plugin_url` and can be changed later in the row's Address field. A
`monkeytester-ai=…` (or `AI=…`) entry in `MT_PLUGINS` (the old way) is imported into config.json once
when the viewer starts and ignored after that, so remove it from `MT_PLUGINS`; the other
device plugins are added on the same Add row (saved as the `plugins` map in
`Run/config.json`, the variable imported into it once).

**App-managed plugin (legacy):** when both `MT_MANAGED_AI_PLUGIN_URL` (e.g.
`http://127.0.0.1:8091`) and `MT_MANAGED_AI_PLUGIN_TOKEN` (the pairing token) are set, the
viewer and the runner use them for the AI plugin, winning over config.json's
`visual_plugin_url`/`visual_api_key`, and AI is the vision plugin even without
`visual_plugin` in config.json. Neither value is ever written to config.json, and the
`MT_PLUGINS` import is skipped. The plugin's row and its Configure panel show the address
read-only with "Managed by the MonkeyTester app" (no address field, Plugin or Token select);
the Configuration section and Save work as usual, and the API refuses address, token and
removal changes with 409 `{"error": "managed by the MonkeyTester app"}`. With only one of the two
set, the feature is off. The Mac launcher sets both on every launch, because it picks the AI
port and a fresh token each time.

Then click **Configure** on that plugin's row. The viewer always sends
vision calls to the plugin's `/v1/chat/completions` with the pairing token; the plugin
decides who answers. The panel has a provider choice:

- **Local model** — one of the plugin's installed (Ollama) models.
- **Remote server** — an OpenAI-compatible server at an address you enter (e.g. the Linux
  llama-server `http://192.168.1.10:8080`): *Load models* saves the address on the plugin
  (which checks `/v1/models` first) and lists the server's models. *Resize screenshots for
  Qwen2.5-VL* (on by default) keeps the plugin's resize + coordinate hint + rescale; off
  forwards requests unchanged except the model. An optional API key is stored by the
  **plugin** and only ever shown as `configured · …last4`.
- **GitHub Copilot** — *Sign in with GitHub* shows a device code to enter on github.com;
  the panel polls until the plugin reports the sign-in, then lists your plan's vision
  models. The **plugin** stores the GitHub sign-in and forwards screenshots to GitHub's
  Copilot API; the viewer stores no GitHub token. The plugin uses the OAuth client of
  GitHub's editor plugins, which is not an official API.

The panel also holds the pairing token (the service owns and generates it; the viewer keeps
a copy so it can call the service over the LAN and only ever reads it back as
`{configured, last4}`). There is no endpoint or model text field — the endpoint is the
plugin's address from Settings. Old configs that saved `visual_endpoint`/`visual_model` still work
and log a deprecation. A `Run/config.json` from before Copilot moved into the plugin
(`visual_provider: "copilot"`) makes the runner stop at start with a pointer to the panel;
saving there replaces it. An old `copilot_config.json` in the repo root is no longer read —
delete it (it holds a GitHub token).
Without saved settings the runner uses `VISION_MODEL_API_URL` and `VISUAL_MODEL_API_KEY`.

To run the tests, see [Install → Verify](#verify).

- **New test:** start it from Build & Test (`/build`): choose the platforms and cases, and the
  build's runs attach to it (setup: [Build & Test](#build--test)). The viewer lists devices from the controller, which installs the built app.
- **Build & Test devices:** the form lists every controller device in an Android and an iOS
  table (Run, Name, Model, Type, State). The selected cases' `DEVICE` lines preselect the
  ticks, but the ticked devices decide: a case runs on every ticked device. The State column
  colours the controller's check: **Available** (green), **Locked** (yellow), **Error** (red).
  A locked device can still be ticked (the run tries to unlock it).
- **Live view:** Android runs show a live MJPEG stream. iOS has no stream, so the
  run page polls a fresh screenshot.
- **Devices page (`/stream`, "Devices" in the sidebar):** pick a device to watch and
  drive it from the browser. Click or tap = tap, drag = swipe (duration follows the drag,
  100–2000 ms), hold still for 0.5 s = long-press (duration ≈ hold time). Home/Back/Recents/
  Swipe back buttons (the Mobile Controller's actions, as in the `MOBILE:` steps; Back and
  Recents are Android only), a text box that types into the focused field,
  and a Screenshot button that downloads `<device>-<timestamp>.png`. Every input goes through
  `POST /api/device-action/<id>`, which only forwards tap, swipe, long-press, text,
  home, back, recents and swipe-back to the controller. The page shows the controller's MJPEG stream (iOS too,
  once the controller streams it) and falls back to polling screenshots when there is none.
- **Apps (Devices page):** **Upload app** sends an `.apk` (Android) or `.ipa` (iOS) to the
  viewer, which installs it on the selected device through the controller and launches it.
  The page refuses a file whose type doesn't fit the selected device before sending anything.
  The viewer doesn't keep the file: it is deleted once the install call answers (to install
  again, upload again), and an upload never installed is deleted after an hour. A run's own
  `.apk`/`.ipa` can be downloaded from its run page (**Download** menu). Launching needs a
  Mobile Controller that reports the app's ID (`app_id` in its install answer); with an older
  controller the app is installed but not launched, and the status line says so. Routes (any
  signed-in user, same-origin writes):

  | Method | Path | What it does |
  |---|---|---|
  | POST | `/api/apps?filename=<name>` | Raw body (`application/octet-stream`, `Content-Length` required), streamed to disk. `.apk`/`.ipa` only and the body must be a zip, else 400; over `MT_MAX_UPLOAD_MB` 413. → `{"app": meta}` |
  | POST | `/api/apps/<entry_id>/install` | `{"device": "<id>", "launch": true}` → `{ok, installed, app_id, app_name, launched, launch_error}`. 404 unknown entry (or already installed) or device not connected, 400 platform mismatch, controller errors as for `/api/device-action` (400/404/409/413 kept, else 502). A failed launch doesn't fail the install. The upload is deleted either way |

  `meta` is `{id (16 random hex), filename, platform, size, sha256, uploaded_at, uploaded_by}`.
- **Record test (Devices page):** pick an AI plugin, **Start recording**, drive the device
  with the remote control and **Add check** where the test should verify the screen. **Stop**
  turns the actions into test steps in one batch (the AI plugin describes taps, text and
  checks, written as `<AI name>: <command> …` lines with the commands its `/health`
  advertises; swipes become `SWIPE:`, the
  Home/Back/Recents/Swipe back buttons `MOBILE:` steps, and pauses over 2 s
  `SYSTEM: WAIT <s>`). Edit the steps, then **Open PR** adds them as a test file to a Build &
  Test project, through its build plugin (needs a plugin with the `write_tests` capability
  and a forge token that can push and open pull requests).
- **Press overlay:** every tap and swipe is POSTed to `/api/press-event`
  (fire-and-forget: a dead viewer never breaks a run). The run page draws a fading
  marker at the exact device-pixel position.
- **Runner:** `run_on_device.py --device <id> ...`, where `<id>` is an adb serial or
  an iPhone UDID. `--list-devices` shows what the controller serves.

If the controller is unreachable or a device isn't connected, the run fails and says
so. `SCRIPT` test steps run on the Linux host, so a script that calls `adb` fails.

Other hardware (ESP32 boards, …) is driven through **device plugins**, separate HTTP
services that follow [PLUGIN_API.md](PLUGIN_API.md). Add them on **Settings → Plugins**, in
the **Test Plugins** section's Add row: only the address and an optional pairing token (e.g.
`http://127.0.0.1:8091` for MonkeyTester-Plugin-Esp32 and `http://127.0.0.1:8093` for
MonkeyTester-Plugin-Server). Each plugin names itself with the `plugin.name` its `GET /health`
reports (`ESP32-SENSOR`, `ESP32-SERVER`, `DIFF`, …); an address is saved (in the `plugins`
map of `Run/config.json`) only once that `/health` answers with the plugin contract, and a
`MT_PLUGINS=name=url[,name=url]` environment variable is imported into that map once at
viewer start (names uppercased) and ignored after that. Call
them from a test with a step whose command is the plugin's name:
`<PLUGIN-NAME>: <action> [key=value …] [device=<id>] [timeout=<s>]`, e.g.
`ESP32-SERVER: expect`. Plugin names are UPPERCASE (`[A-Z0-9][A-Z0-9_-]{0,63}`; the viewer
refuses a lowercase name with 400 `bad_request`) and may not be a built-in step command
(CLICK, VERIFY, SYSTEM, MOBILE, WAIT, IF, END, …: 400 `reserved_name`). The colon is required. The old
`PLUGIN: <name> <action>` step was removed: it is a parse error naming the replacement.
The vision steps run under the AI plugin's name (default `AI`, renamable):
`AI: VERIFY <text>`, `AI: CLICK <text>`, `AI: INPUT <field> "<text>"` — bare `VERIFY:`,
`CLICK:` and `INPUT:` are parse errors. `AI: CLICK <text> TIMES <n>` finds the element once and
taps it n times (1-10) in one request, for gestures like a triple tap. Any other action after the AI's name (e.g.
`AI: set-model …`) is relayed to the AI plugin. The runner reads the AI's current name from
its `/health` at run start (falling back to `AI`, and saying so in the log).
The Plugins page lists the active plugins in a table (Name, Status, Address, Details,
Actions) with their live state, capabilities and connected devices, and lets you add, edit
the address of, configure or remove them; the `plugins` map decides which device plugins
are enabled (the AI plugin's address is kept separately as `visual_plugin_url`). A
plugin whose `/health` reports `docs` gets a **Documentation** link that opens
`/plugins/docs/<name>`. A renamable plugin (the AI plugin) can be renamed in its
**Configure** panel; steps then use the new name. ESP32-SERVER's Configure panel also
shows each board's running network settings and rebuilds and flashes a board with new
ones (**Build & Flash**).
A plugin step may carry an inline block, indented lines up to a line that is exactly
`END`, which is sent to the action as its `script` param:

```
ESP32: flash firmware_dir=${FIRMWARE_DIR}
ESP32: factory-reset
ESP32: broadcast-ssid seconds=0
ESP32: expect
  GET /temperature.json -> 500
END
AI: VERIFY The temperature card shows an error
ESP32: expect
  GET /temperature.json -> normal
END
AI: VERIFY The temperature card shows a live reading
ESP32: clear
```

Fonts, styles and asset placement are checked with `DIFF: SNAPSHOT` (compare against a baseline
kept in the test case, per screen class) and `DIFF: ASSERT_LAYOUT` (positions of tagged elements in
pt/dp). Both run in the DIFF plugin (MonkeyTester-Plugin-Diff, added on Settings → Plugins);
without it these steps fail with `DIFF plugin is not configured: add MonkeyTester-Plugin-Diff on
Settings → Plugins`. See [SNAPSHOTS.md](SNAPSHOTS.md).

```
DIFF: ASSERT_LAYOUT eula_agree below eula_terms gap>=8
DIFF: SNAPSHOT eula mask=status_bar
```

## Build & Test

Build & Test (`/build`) builds a branch of your app and tests the result on
the devices. The build runs on the **build plugin's** own host — a Mac builds
Android and iOS, a Linux host Android only — never on the viewer. MonkeyTester
never talks to a code host itself: a **build plugin**, a separate service that
implements [BUILD_PLUGIN_API.md](BUILD_PLUGIN_API.md), fetches the branch from
Gitea or GitHub, runs the app repo's build scripts on its own host and uploads
the apps back to the viewer. The plugin holds the code host's address and a
read-only access token; the viewer never sees that token.

| Plugin | Repo | Default port | What it does |
|---|---|---|---|
| `build-local` | MonkeyTester-Plugin-Build-Local | 8094 | Fetches the code from Gitea or GitHub and builds it on its own host: Android and iOS on a Mac, Android only on Linux |

Any other build system can be connected by a plugin that implements the same contract.

Setup:

1. Install and start the plugin where your app gets built (its README; it runs on
   Linux or macOS, with or without Nix). On a Mac it needs Xcode (iOS), the Android
   SDK and a JDK; a Linux host offers Android only (Android SDK + JDK).
2. On **Settings → Plugins**, add it in the **Build Plugin** section's Add row: its address
   (e.g. `http://127.0.0.1:8094`) and, only if the plugin was started with `PLUGIN_TOKEN`,
   that pairing token. The plugin names itself (`build-local`) through its `/health`, and the
   address is saved only when that `/health` answers the build plugin contract. The row then
   shows the plugin's live state, its code host, the user that token belongs to and the
   platforms its host can build — Build & Test greys out a platform the plugin can't build.
3. Click **Configure** on the plugin's row and fill the panel: the **code host** (Gitea or GitHub), its
   **URL**, a **read-only token** and the **viewer URL** (prefilled with the address you are
   using). The plugin checks the token with the code host before it stores it. Read-only is
   enough, since the plugin only reads the repo and fetches it with git:
   - **Gitea:** an access token with `read:repository` (plus `read:user`), code host URL the
     site's own address (e.g. `https://gitea.example.com`).
   - **GitHub:** a fine-grained token with `Contents: read` + `Metadata: read` (or a classic
     token with `repo` scope for private repos), code host URL `https://github.com`
     (`https://<host>` for GitHub Enterprise Server).
4. In **Settings → Configuration → Build & Test**, add your repos under **Projects**: `owner/repo`, the plugin that builds it and the
   project's branch (the default branch unless you pick another). A repo belongs to one
   project, on one build plugin. **Save Projects** asks the plugin whether its token can read
   the repo and whether the branch exists.
5. Commit one build script per platform to the app repo at the paths the plugin names
   (`.monkeytester/build-android.sh`, `.monkeytester/build-ios.sh`). The Status column names
   a missing one and links the plugin's **example script**
   (`/api/config/build/template?plugin=<name>&platform=<platform>`, the plugin's `GET /template`);
   adjust the example for your app. The script runs with
   `MT_PLATFORM`, `MT_OUTPUT` (where it must write the `.apk` or the signed `.ipa`),
   `MT_BRANCH`, `MT_CASES`, `MT_REQUEST_ID`, and exits 0 with a file at `MT_OUTPUT` when the
   build worked. Download the scripts from Settings and commit them to the app repo.
6. Nothing else to set: the plugin uploads the built apps through the viewer's
   `GET /ci/submit.py` with the build's request id, so the run attaches to the build
   (see [Upload](#upload)).

The projects are kept in `build_config.json` next to `app.py` (mode 0600, git-ignored); the
build plugin registrations live in the `plugins` map of `Run/config.json`, next to the
device plugins, and their pairing tokens in `service_tokens.json`. A viewer
upgraded from the built-in Gitea client moves its `gitea_config.json` once: it becomes the
`build-local` plugin at `MT_BUILD_LOCAL_URL` (default `http://127.0.0.1:8094`) plus one project
per saved repo with its branch pick. The first time that plugin answers `/health` with `forge.configured`
false, the viewer POSTs the saved Gitea URL and token to its `/config` once (with `forge_kind:
gitea` and the viewer URL); on success `gitea_config.json` is rewritten without the token and
renamed `gitea_config.json.migrated`, so the viewer no longer holds a code host token. A
`MT_BUILD_PLUGINS=name=url[,name=url]` environment variable is imported the same way, once.

## Upload

Runs start from Build & Test: the viewer accepts an upload when its `build_request` names a
build it started. The one exception is CI holding the viewer's CI token (`MT_CI_TOKEN`): an
app repo's own PR workflow may upload with no `build_request` at all, and that run belongs
to no build. Anything else is refused with "Runs start from Build & Test", and an unknown
`build_request` is refused even with the token. Build & Test asks the plugin to build with three inputs — `platforms`, `cases`
and `request_id` — and the plugin sends the built apps back with `build_request` = `request_id`,
so the run attaches to the build.

The upload is `ci/mt-submit/submit.py`, which uses only the Python standard library. The
viewer serves it at `GET /ci/submit.py`, so a build plugin can fetch it without a checkout of
this repo and run it with `python3` from the checkout's root:

```bash
curl -fsS "$MT_URL/ci/submit.py" -o mt_submit.py &&
  python3 mt_submit.py --url "$MT_URL" \
    --android-app app/build/outputs/apk/debug/app-debug.apk \
    --ios-app build/monkeytester/app.ipa \
    --tests-dir mt-tests --branch "$BRANCH" --repo "$REPO" \
    --cases "$CASES" --build-request "$REQUEST_ID" --no-wait
```

`--no-wait` is what a build plugin uses: the script uploads, prints `--- <run_id> started` and
exits 0 once the viewer accepted the upload (non-zero when it refused it); the viewer works out
the test results itself. Without the flag the script waits for the verdict and exits 0 only if
at least one test ran and every test passed — rejected uploads, install failures, crashes,
timeouts and empty runs all fail. `--repo` defaults to `GITHUB_REPOSITORY` and `--branch` to
`GITHUB_REF_NAME` when a CI sets them; a build plugin passes both explicitly.

### Where the code comes from

The plugin reads and fetches the branch from the code host you configured — Gitea or GitHub —
so the app repo needs no workflow file, no secrets and no CI settings. Nothing in the viewer
or its docs assumes which code host hosts your app repo: the kind, URL and read-only token live
in the plugin's own config. For GitHub Enterprise Server the code host URL is the web address
(the plugin derives the API base and the clone URL from it).

### Runs, cases and build errors

The run is always accepted and queued. Its devices are the ones ticked in the
Build & Test form; an upload without a build from the form (CI) uses every
device a case's `DEVICE` line selects (see [INSTRUCTION.txt keys](#instructiontxt-keys)).
When its turn comes, the run waits up to 5 minutes (`MT_DEVICE_CONNECT_WAIT_SECS`
on the viewer) for a phone it needs that isn't connected yet. It never waits for
a simulator or emulator: the Mobile Controller lists them all, booted or not, and
boots one on first use. Build both apps in one build (on the Mac, which has the
Android SDK and Xcode) and pass both: the whole build is ONE run, with one result
page and a device switcher per test. For a single platform, pass
`--app path/to/app.ipa --platform ios` (or an `.apk` with `--platform android`).

### INSTRUCTION.txt keys

The header of a case's `INSTRUCTION.txt` is the run of `KEY: value` lines at the top
(any order; blank lines and `#` comments allowed), before the first setup step. Keys are
case-insensitive.

| Key | Values | Meaning |
|---|---|---|
| `DEVICE` | `<ios\|android>, <physical\|virtual> [= <device>, ...]` | **Required**, one or more lines. The devices the case runs on. `virtual` is a simulator on iOS and an emulator on Android. Without `=`: every device of that platform and kind. With `=`: only the named devices, by simulator/AVD name, the phone's name from Settings, or the id (UDID, adb serial, `avd-<name>`) |
| `MODE` | `once`, `everytime` (default) | Run the setup steps before the case's first test only, or before every test |
| `CLEAR_DATA` | `first`, `everytime` | Android: clear app data before every test, or only before the case's first test (see Notes) |
| `REINSTALL_APP` | `true`, `false` (default) | In a multi-case run, start this case from a reinstalled app |

```
DEVICE: android, physical
DEVICE: ios, virtual = iPhone 16
MODE: once
```

A case runs only on the run's devices one of its `DEVICE` lines selects; other devices
don't run it. Its tests are **Unavailable** (and the run fails) when the case has no
`DEVICE` line ("INSTRUCTION.txt has no DEVICE line"), a malformed one (the parse error),
or a line the run's devices can't meet: a named device that isn't on the Mobile Controller
or wasn't ticked, or no device at all of that platform and kind. The Build & Test form
shows the same problems under **Missing DEVICE requirements** before the build starts.

Each `mt-tests/<case>/` folder needs an `INSTRUCTION.txt` (with at least one
`DEVICE` line) and at least one test `.txt`. All cases go into the one run:
folders whose name starts with a number first, by that number (`2-setup` before
`10-cleanup`), then the rest alphabetically. There is no `SETUP.txt`; each case keeps its own `INSTRUCTION.txt` (`DEVICE`, `MODE`,
`CLEAR_DATA`) and snapshot baselines. Files a
test references with `@file:<path>` (plugin payloads, see PLUGIN_API.md) are
relative to the case folder, must stay inside it, and are uploaded with the case
automatically. Rows on
the run page read `case / test`. Devices run one after another. When a test
fails on a device, the rest of that device's tests (in every case) are marked
**Cancelled** and not run; the other devices still run everything. Every case
after the first continues with the app the run already installed; add
`REINSTALL_APP: true` to a case's `INSTRUCTION.txt` to start it from a
reinstalled app.

If one platform's app doesn't build (for example an iOS signing error), pass
the error instead of the app (`--ios-build-error <message>` plus
`--ios-build-log <path>`, same for Android). The run still happens on the other
platform. That platform's devices in the run appear in it with every test
**Unavailable**, showing the error and a **View logs** button for the build
log, and the run (and the check) fails. With no device of that platform
in the run, a stand-in entry ("iPhone (none connected)") shows it. A run where
no device is left at all shows one "No matching device" entry with every test
Unavailable and its reason. Other setup
failures (device locked, app install failed) also mark that device's tests
Unavailable, with View logs opening the run's console log.

Setup:

- **Viewer:** nothing to set for build plugins: an upload naming a build the viewer started
  (still waiting for its apps) is accepted once without credentials. Any other CI that
  uploads with `submit.py` needs the CI token: Settings → Configuration → **Generate new CI
  token** (shown once), stored as the CI's `MT_CI_TOKEN` secret; `submit.py` sends it as
  `Authorization: Bearer`. It only starts runs and reads their results.
- **Build plugin:** registered and configured in Settings (see [Build & Test](#build--test)),
  including the viewer URL it uploads to.
- **App repo:** the two build scripts committed at the plugin's recipe paths; no secrets
  and no workflow file.
- **IPA signing:** the app's build script signs the IPA, and MonkeyTester only installs it.
  The profile must include the iPhone's UDID. Simulator builds can't install on an iPhone.
- **Mac:** the signing identity must be usable by the build plugin's agent (keychain
  unlocked) and by the Mobile Controller's LaunchAgent (keychain unlocked). The iPhone stays
  connected, trusted, unlocked and awake.
- **Android:** a device connected to the Mac, over USB or wireless debugging paired
  with the Mac.

## Files

| Path | Role |
|------|------|
| `app.py` | viewer + API (press events, device proxies, run launch) |
| `viewer_auth.py` | accounts (admin/admin seed, scrypt, sessions, Users admin), login throttle, CI token, runner token, service tokens |
| `login.html`, `users.html` | sign-in page; Settings → Users (admins) |
| `SECURITY.md` | threat model, what is protected and how, family-wide overview |
| `builds.py` | Build & Test: build plugin settings, projects, build records and their state |
| `build_plugin_client.py` | HTTP client for build plugins (`BUILD_PLUGIN_API.md`) |
| `BUILD_PLUGIN_API.md` | the build plugin contract |
| `.monkeytester/build-android.sh` + `.monkeytester/build-ios.sh` (in the **app repo**) | the per-platform build scripts the plugin runs |
| `ci/mt-submit/submit.py` | the upload script build plugins run (served at `GET /ci/submit.py`); `--no-wait` exits once the viewer accepted the upload |
| `test.html` | run detail page: live view + press overlay, **Download** menu (snapshot baselines, the run's `.apk`/`.ipa`) |
| `index.html` | dashboard: run list + charts |
| `build.html` | Build & Test page |
| `config.html` | Settings → Configuration (Build & Test projects, Test Variables, Account, CI token, Service tokens, Appearance theme) |
| `plugins.html` | Settings → Plugins (Test Plugins, Build Plugin, Controller Plugin) |
| `recorder.py` | Devices page → Record test: recordings and their conversion to steps |
| `security_utils.py` | shared request-hardening helpers (see `SECURITY.md`) |
| `stream.html` | Devices page: live view + remote control (tap, swipe, long-press, keys, text, screenshot) |
| `mt-tests/scripts/run_on_device.py` | runner CLI |
| `mt-tests/scripts/test_runner_core.py` | runner core |
| `mt-tests/scripts/case_order.py` | case order: folders starting with a number first, by that number, then alphabetically |
| `mt-tests/scripts/device_requirements.py` | `DEVICE` line parser and device matching (runner and viewer) |
| `mt-tests/scripts/controller_client.py` | HTTP client for the Mobile Controller |
| `mt-tests/scripts/vision_analyzer.py` | HTTP client for the vision model |
| `mt-tests/scripts/plugin_client.py` | HTTP client for device plugins (`PLUGIN_API.md`) |
| `PLUGIN_API.md` | the device plugin contract |
| `SNAPSHOTS.md` | `DIFF: SNAPSHOT` / `DIFF: ASSERT_LAYOUT` steps (compare code in MonkeyTester-Plugin-Diff), baselines, record mode |
| `mt-tests/scripts/press_events.py` | fire-and-forget press event emitter |

## Notes

- A locked iPhone black-screens every capture; the runner refuses to start
  and the `unlock` action reports it (passcode/Face ID can't be sent by
  WDA).
- iOS has no `pm clear`: app data survives restarts. Use an UNINSTALL step
  in the test instructions, or the `REINSTALL_APP: true` header of a case
  folder, for a clean state.
- On Android the app's data is cleared before every test. To chain tests in
  one case (test 2 starts where test 1 left the app), add
  `CLEAR_DATA: first` to the case's `INSTRUCTION.txt`: only the first test
  (in file-name order) starts from cleared data, later ones just relaunch.
- In a multi-case run, a case after the first whose `INSTRUCTION.txt` sets
  neither `CLEAR_DATA` nor `REINSTALL_APP: true` keeps the app data the
  previous case left on Android too (no clearing before any of its tests),
  the same as iOS, so e.g. `device-setup` starts on Home after `onboarding`.
  Set `CLEAR_DATA` in that case to clear again.
- A step that only one platform needs (e.g. an iOS-only system prompt)
  takes an `IF IOS:` or `IF ANDROID:` prefix: `IF IOS: AI: CLICK Allow button`. On the
  other platform it shows as skipped and doesn't fail the test. For several
  steps, wrap them in a block: a line `IF IOS:` (or `IF ANDROID:`), the steps,
  then `END IF` (or `END IF IOS`). Blocks don't nest, and a missing or
  mismatched `END IF` fails the test.
- `SYSTEM: WAIT <seconds>` (`SYSTEM: WAIT 2.5`) is the built-in pause. Device
  actions run on the Mobile Controller: `MOBILE: HOME` (leave the app),
  `MOBILE: BACK` (Android back button), `MOBILE: RECENTS` (app switcher) and
  `MOBILE: SWIPE_BACK` (edge swipe from the left, the back gesture on iOS and
  on Android gesture navigation; runs on both platforms). BACK and RECENTS are
  Android only: write them under `IF ANDROID:` (`IF ANDROID: MOBILE: BACK` or
  an `IF ANDROID:` block). In a case whose DEVICE lines are all android the
  `IF` isn't needed. Anywhere else they are a parse error, so the test fails.
  The old `SYSTEM: HOME` / `BACK` / `RECENTS` / `SWIPE_BACK` and bare
  `WAIT: <n>` lines are parse errors naming the replacement.
- Screen recordings are made on the controller and downloaded to the run's
  outputs dir when recording stops.

## License

The MonkeyTester viewer is licensed under the GNU Affero General Public
License v3.0 only (`AGPL-3.0-only`); see [LICENSE](LICENSE).

If you run a modified version of the viewer as a network service, AGPL
section 13 requires you to offer its users the complete corresponding source
of your version.

Releases before this change were published under Apache-2.0 and stay
available under those terms. The plugins (Mobile Controller, AI, Build-*,
ESP32, Diff) are separate repositories and keep their own licenses
(Apache-2.0); they talk to the viewer over HTTP and are not affected by the
viewer's license.
