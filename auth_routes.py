"""The viewer's login gate and account routes, as a mixin for app.TestViewerHandler.

AuthRoutesMixin._authorize decides, before any route runs, whether a request
may go on (session cookie, CSRF Origin/Referer check, CI token, API token,
runner token, a build's own upload) and answers it otherwise (302 to /login
for pages, 401 for APIs, 403 cross-site). The mixin also holds the account
and credential routes that need nothing but viewer_auth: POST /api/login,
/api/logout, /api/account/password, /api/users, /api/config/ci-token and
/api/config/api-token. The stores themselves live in viewer_auth.py; the
service-token routes stay in app.py (they probe the controller and plugins).

The handler supplies send_json, send_json_status and _read_json_body.
Stdlib only.
"""
import json
import sys
from pathlib import Path
from urllib.parse import quote, urlparse

import viewer_auth as auth

# run_requests needs the runner's shared helpers (device_requirements).
sys.path.insert(0, str(Path(__file__).resolve().parent / "mt-tests" / "scripts"))
import run_requests  # noqa: E402


# ─── Login, sessions and tokens (viewer_auth.py holds the stores) ───
# Login is always required. Open without a session: the login page and the
# fonts it uses, /health, /api/auth/status, POST /api/login, /api/logout,
# /api/theme, and GET /ci/submit.py (the upload script build plugins fetch;
# it is this repo's own source). The CI endpoints also take the CI token, and
# the runner posts press events with its own per-start token.
PUBLIC_GET = {"/health", "/login", "/api/auth/status", "/api/theme", "/ci/submit.py"}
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


class AuthRoutesMixin:
    """Auth gate + account routes; mixed into app.TestViewerHandler."""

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
