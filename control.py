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
import time
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

COOKIE_NAME = "cloud_phone_session"
LOGIN_BODY_LIMIT = 4096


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


def sh(*args, timeout=15):
    try:
        return subprocess.run(ADB + list(args), capture_output=True, timeout=timeout).stdout.decode(errors="replace")
    except Exception as e:  # adb 短暂不可用不应让面板崩溃
        return f"ERR {e}"


def rotate(step):
    cur = sh("settings", "get", "system", "user_rotation").strip()
    cur = int(cur) if cur.isdigit() else 0
    sh("settings", "put", "system", "accelerometer_rotation", "0")
    sh("settings", "put", "system", "user_rotation", str((cur + step) % 4))


def cmd(name):
    if name in ("back", "home", "recents", "power", "wake", "volup", "voldown"):
        key = {"back": 4, "home": 3, "recents": 187, "power": 26, "wake": 224, "volup": 24, "voldown": 25}[name]
        sh("input", "keyevent", str(key))
    elif name in ("rotl", "rotr"):
        rotate(-1 if name == "rotl" else 1)
    elif name == "shot":
        png = subprocess.run(["adb", "exec-out", "screencap", "-p"], capture_output=True, timeout=20).stdout
        open(os.path.join(SHOTS, "latest.png"), "wb").write(png)
    elif name == "screenoff":
        sh("input", "keyevent", "26")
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
            self._send('{"r":"%s"}' % cmd(c))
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
            sh("monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1")
            self._send('{"r":"ok"}')
        elif u.path == "/api/run":
            if PROFILE_DIR is not None:
                return self.send_error(403, "Runner shell is disabled for persisted devices")
            c = (parse_qs(u.query).get("cmd") or [""])[0]
            r = subprocess.run(c, shell=True, capture_output=True, timeout=280)
            self._send((r.stdout + r.stderr).decode(errors="replace")[-4000:] or "(no output)", "text/plain")
        elif u.path == "/api/open":
            url = (parse_qs(u.query).get("url") or [""])[0]
            sh("am", "start", "-a", "android.intent.action.VIEW", "-d", url, "-p", "com.android.chrome")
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
            cmd("shot")
            self._send('{"r":"ok","url":"/shots/latest.png?%d"}' % time.time())
        else:
            self.send_error(404)

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/login":
            return self.login()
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
