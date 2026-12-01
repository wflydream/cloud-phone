#!/usr/bin/env python3
"""云端安卓机控制面板后端：按钮 -> adb shell input，截图 -> /shots/。"""
import base64
import binascii
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

COOKIE_NAME = "cloud_phone_session"
LOGIN_BODY_LIMIT = 4096
CLIPBOARD_BODY_LIMIT = 16384


def password_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password, salt, 600_000).hex()


def init_auth(path):
    user, password = os.environ["BASIC_USER"], os.environ["BASIC_PASS"]
    if not user or not password:
        raise SystemExit("Set BASIC_USER and BASIC_PASS in Actions secrets")
    salt = secrets.token_bytes(32)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
        json.dump([user, salt.hex(), password_hash(password.encode(), salt)], file)


if __name__ == "__main__" and sys.argv[1:] == ["init-auth"]:
    init_auth(os.environ["PANEL_AUTH_FILE"])
    sys.exit(0)

AUTH_FILE = os.environ.get("PANEL_AUTH_FILE")
AUTH = json.loads(Path(AUTH_FILE).read_text()) if AUTH_FILE else None
SESSION = secrets.token_urlsafe(32)


def valid_credentials(user, password):
    if not AUTH:
        return False
    expected_user, salt, expected_password = AUTH
    return secrets.compare_digest(user, expected_user.encode()) and secrets.compare_digest(
        password_hash(password, bytes.fromhex(salt)), expected_password
    )


SHOTS = os.environ.get("SHOTS_DIR", "/opt/panel/shots")
os.makedirs(SHOTS, exist_ok=True)

ADB = ["adb", "shell"]
PROFILE_DIR = Path(os.environ["PROFILE_CONTROL_DIR"]) if os.environ.get("PROFILE_CONTROL_DIR") else None
RUNNER_SHELL_DISABLED = PROFILE_DIR is not None or any(
    os.environ.get(mode) == "true" for mode in ("APP_PROFILE_TEST", "REGION_TEST")
)
PASTE_LOCK = threading.Lock()
KEY_EVENTS = {
    "back": "KEYCODE_BACK", "home": "KEYCODE_HOME", "recents": "KEYCODE_APP_SWITCH",
    "power": "KEYCODE_POWER", "screenoff": "KEYCODE_POWER",
    "lock": "KEYCODE_SLEEP", "wake": "KEYCODE_WAKEUP",
    "volup": "KEYCODE_VOLUME_UP", "voldown": "KEYCODE_VOLUME_DOWN", "mute": "KEYCODE_VOLUME_MUTE",
}
QUICK_ACTIONS = {
    "notifications": ("cmd", "statusbar", "expand-notifications"),
    "quick-settings": ("cmd", "statusbar", "expand-settings"),
    "settings": ("am", "start", "-a", "android.settings.SETTINGS"),
}


def sh(*args, timeout=15, checked=False):
    try:
        return subprocess.run(ADB + list(args), capture_output=True, timeout=timeout,
                              check=checked).stdout.decode(errors="replace")
    except (OSError, subprocess.SubprocessError) as e:
        if checked:
            raise
        return f"ERR {e}"


def rotate(step):
    cur = sh("settings", "get", "system", "user_rotation", checked=True).strip()
    cur = int(cur) if cur.isdigit() else 0
    sh("settings", "put", "system", "accelerometer_rotation", "0", checked=True)
    sh("settings", "put", "system", "user_rotation", str((cur + step) % 4), checked=True)


def screenshot():
    png = subprocess.run(["adb", "exec-out", "screencap", "-p"], capture_output=True, check=True, timeout=20).stdout
    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Invalid device screenshot")
    with tempfile.NamedTemporaryFile(dir=SHOTS, suffix=".png", delete=False) as file:
        path = Path(file.name)
        try:
            file.write(png)
            file.close()
            path.replace(Path(SHOTS) / "latest.png")
        finally:
            path.unlink(missing_ok=True)


def paste_text(text):
    with PASTE_LOCK:
        subprocess.run(["xclip", "-selection", "clipboard", "-in"], input=text.encode(),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=5)
        subprocess.run(["xdotool", "search", "--onlyvisible", "--limit", "1", "--name", "^phone$",
                        "windowfocus", "--sync", "%1", "key", "--clearmodifiers", "Alt_L+v"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=5)


def cmd(name):
    if name in KEY_EVENTS:
        sh("input", "keyevent", KEY_EVENTS[name], checked=True)
    elif name in QUICK_ACTIONS:
        if name == "settings":
            sh("cmd", "statusbar", "collapse", checked=True)
        sh(*QUICK_ACTIONS[name], checked=True)
    elif name in ("rotl", "rotr"):
        rotate(-1 if name == "rotl" else 1)
    elif name == "shot":
        screenshot()
    else:
        return f"unknown {name}"
    return "ok"


class H(BaseHTTPRequestHandler):
    def has_session(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE_NAME)
        except CookieError:
            return False
        return cookie is not None and secrets.compare_digest(cookie.value.encode(), SESSION.encode())

    def check_panel_auth(self):
        auth = self.headers.get("Authorization", "")
        authorized = False
        if self.headers.get("Sec-Fetch-Site") not in ("cross-site", "same-site"):
            authorized = self.has_session()
            # Allow existing clients to supply Basic credentials without challenging browsers.
            if not authorized and auth.startswith("Basic ") and len(auth) <= LOGIN_BODY_LIMIT:
                try:
                    user, separator, password = base64.b64decode(auth[6:], validate=True).partition(b":")
                    authorized = bool(separator) and valid_credentials(user, password)
                except (ValueError, binascii.Error):
                    pass
        self.send_response(204 if authorized else 401)
        self.end_headers()

    def login(self):
        if self.headers.get("Origin") != "https://" + self.headers.get("Host", ""):
            return self.send_error(403)
        if self.headers.get_content_type() != "application/x-www-form-urlencoded":
            return self.send_error(415)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= LOGIN_BODY_LIMIT:
                return self.send_error(400)
            fields = parse_qs(self.rfile.read(length).decode(), max_num_fields=2)
        except ValueError:
            return self.send_error(400)
        user = fields.get("username", [""])[0]
        password = fields.get("password", [""])[0]
        authorized = valid_credentials(user.encode(), password.encode())
        self.send_response(303)
        self.send_header("Location", "/panel.html" if authorized else "/login.html?invalid=1")
        if authorized:
            self.send_header("Set-Cookie", f"{COOKIE_NAME}={SESSION}; Path=/; HttpOnly; Secure; SameSite=Strict")
        self.end_headers()

    def _send(self, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def paste(self):
        if self.headers.get("X-Cloud-Phone-Action") != "paste-text":
            return self.send_error(403)
        if self.headers.get_content_type() != "application/json":
            return self.send_error(415)
        if PROFILE_DIR and (PROFILE_DIR / "save").exists():
            return self.send_error(409, "Profile shutdown requested")
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= CLIPBOARD_BODY_LIMIT:
                return self.send_error(400)
            data = json.loads(self.rfile.read(length))
            text = data.get("text") if isinstance(data, dict) else None
            if not isinstance(text, str) or not text or "\0" in text:
                return self.send_error(400)
            text.encode()
        except ValueError:
            return self.send_error(400)
        try:
            paste_text(text)
        except (OSError, subprocess.SubprocessError):
            return self.send_error(502, "Device clipboard unavailable")
        self._send('{"r":"ok"}')

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/internal/auth":
            self.check_panel_auth()
        elif u.path == "/api/profile":
            if PROFILE_DIR is None:
                self._send('{"enabled":false,"available":false}')
            elif (PROFILE_DIR / "ready").is_file():
                self._send('{"enabled":true,"available":true}')
            else:
                self._send('{"enabled":true,"available":false}')
        elif PROFILE_DIR and (PROFILE_DIR / "save").exists():
            self.send_error(409, "Profile shutdown requested")
        elif u.path == "/api/cmd":
            c = (parse_qs(u.query).get("c") or [""])[0]
            try:
                self._send(json.dumps({"r": cmd(c)}))
            except (OSError, subprocess.SubprocessError, ValueError):
                self.send_error(502, "Device operation failed")
        elif u.path.startswith("/shots/"):
            f = os.path.join(SHOTS, os.path.basename(u.path))
            if os.path.exists(f):
                self._send(open(f, "rb").read(), "image/png")
            else:
                self.send_error(404)
        elif u.path == "/api/sh":
            c = (parse_qs(u.query).get("cmd") or [""])[0]
            out = subprocess.run(["adb","shell",c], capture_output=True, timeout=30).stdout.decode(errors="replace")
            self._send(out or "(no output)", "text/plain")
        elif u.path == "/api/app":
            pkg = (parse_qs(u.query).get("pkg") or [""])[0]
            try:
                sh("monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1", checked=True)
            except (OSError, subprocess.SubprocessError):
                return self.send_error(502, "App unavailable")
            self._send('{"r":"ok"}')
        elif u.path == "/api/run":
            if RUNNER_SHELL_DISABLED:
                return self.send_error(403, "Runner shell is disabled for this device")
            c = (parse_qs(u.query).get("cmd") or [""])[0]
            r = subprocess.run(c, shell=True, capture_output=True, timeout=280)
            self._send((r.stdout + r.stderr).decode(errors="replace")[-4000:] or "(no output)", "text/plain")
        elif u.path == "/api/open":
            url = (parse_qs(u.query).get("url") or [""])[0]
            try:
                sh("am", "start", "-a", "android.intent.action.VIEW", "-d", url, "-p", "com.android.chrome", checked=True)
            except (OSError, subprocess.SubprocessError):
                return self.send_error(502, "Browser unavailable")
            self._send('{"r":"ok"}')
        elif u.path == "/api/tap":
            q = parse_qs(u.query)
            cx, cy = int(q["x"][0]), int(q["y"][0])
            sh("input", "tap", str(cx), str(cy))
            self._send('{"r":"ok"}')
        elif u.path == "/api/swipe":
            q = parse_qs(u.query)
            a = [int(q[k][0]) for k in ("x1","y1","x2","y2")]
            sh("input", "swipe", *map(str, a), "300")
            self._send('{"r":"ok"}')
        elif u.path == "/api/shot":
            try:
                screenshot()
            except (OSError, subprocess.SubprocessError, ValueError):
                return self.send_error(502, "Screenshot unavailable")
            self._send('{"r":"ok","url":"/shots/latest.png?%d"}' % time.time())
        else:
            self.send_error(404)

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/login":
            return self.login()
        if path == "/api/clipboard":
            return self.paste()
        if path != "/api/profile/save-and-stop":
            return self.send_error(404)
        if self.headers.get("X-Cloud-Phone-Action") != "save-and-stop":
            return self.send_error(403)
        if PROFILE_DIR is None or not (PROFILE_DIR / "ready").is_file():
            return self.send_error(409, "Profile is not ready to save")
        (PROFILE_DIR / "save").touch()
        self._send('{"requested":true}')

    def log_message(self, *a):
        pass


ThreadingHTTPServer(("127.0.0.1", 8090), H).serve_forever()
