#!/usr/bin/env python3
"""Test app-only restore using one disposable Actions runner."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.request

CHROME = "com.android.chrome"
TIKTOK = "com.zhiliaoapp.musically"
APPS = (CHROME, TIKTOK)
CHROME_DEPS = ("com.google.android.trichromelibrary", "com.google.android.webview")
FIXTURE_PORT = 18080
FIXTURE_URL = f"http://127.0.0.1:{FIXTURE_PORT}"
TEST_MARKER = "cloud_phone_app_profile"
APP_MARKER = ".cloud-phone-app-profile-test"
ROOT = Path(os.environ["RUNNER_TEMP"]) / "cloud-phone-app-test"
SHOTS = ROOT / "shots"


class Fixture(BaseHTTPRequestHandler):
    def do_GET(self):
        route = self.path.partition("?")[0]
        if route == "/health":
            self.send_response(204)
            self.end_headers()
            return
        if route not in ("/seed", "/before", "/after"):
            return self.send_error(404)
        has_cookie = f"{TEST_MARKER}=fixture" in self.headers.get("Cookie", "").split("; ")
        if route == "/seed":
            (ROOT / "seed").touch()
        else:
            result = ROOT / route[1:]
            pending = result.with_suffix(".tmp")
            pending.write_text("yes" if has_cookie else "no")
            pending.replace(result)
        self.send_response(200)
        if route == "/seed":
            self.send_header("Set-Cookie", f"{TEST_MARKER}=fixture; Path=/; HttpOnly; Max-Age=86400; SameSite=Lax")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Chrome test: signed in" if has_cookie or route == "/seed" else b"Chrome test: signed out")

    def log_message(self, *args):
        pass


def adb(*args, timeout=45, check=True):
    result = subprocess.run(["adb", *args], capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"adb {args[0]} failed (exit {result.returncode})")
    return result.stdout


def shell(*args, **kwargs):
    return adb("shell", shlex.join(args), **kwargs).decode(errors="replace").strip()


def wait_for(check, seconds, label):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(2)
    raise RuntimeError(label)


def boot(log_name, *, wipe=False):
    cmd = ["emulator", "-avd", "phone", "-no-window", "-no-audio", "-no-boot-anim", "-no-snapshot",
           "-memory", "8192", "-cores", "4", "-gpu", "swiftshader_indirect", "-netdelay", "none", "-netspeed", "full"]
    if wipe:
        cmd.append("-wipe-data")
    with (ROOT / log_name).open("wb") as out:
        emulator = subprocess.Popen(cmd, stdout=out, stderr=out)
    try:
        def ready():
            if emulator.poll() is not None:
                raise RuntimeError(f"Emulator exited during {log_name}")
            return shell("getprop", "sys.boot_completed", check=False) == "1"

        wait_for(ready, 360, f"Android did not boot: {log_name}")
        adb("root")
        adb("wait-for-device", timeout=60)
        wait_for(lambda: shell("id", "-u", check=False) == "0", 30, "ADB root unavailable")
        shell("wm", "size", "540x960")
        shell("wm", "density", "240")
        shell("settings", "put", "system", "system_locales", "zh-CN")
        shell("input", "keyevent", "KEYCODE_WAKEUP")
        shell("wm", "dismiss-keyguard", check=False)
        adb("reverse", f"tcp:{FIXTURE_PORT}", f"tcp:{FIXTURE_PORT}")
        return emulator
    except BaseException:
        stop(emulator)
        raise


def stop(emulator):
    if emulator.poll() is None:
        adb("emu", "kill", check=False)
        try:
            emulator.wait(timeout=45)
        except subprocess.TimeoutExpired:
            emulator.kill()
            emulator.wait()


def get_apks(package, required=True):
    paths = [line.removeprefix("package:") for line in shell("pm", "path", package, check=False).splitlines()
             if line.startswith("package:")]
    if not paths:
        if required:
            raise RuntimeError(f"Source package unavailable: {package}")
        return []
    # The same platform image already includes system APKs at their factory versions.
    if package in CHROME_DEPS and not paths[0].startswith("/data/app/"):
        return []
    folder = ROOT / package
    folder.mkdir()
    files = []
    for path in paths:
        target = folder / Path(path).name
        adb("pull", path, str(target), timeout=150)
        files.append(target)
    return files


def app_paths(package):
    roots = ("user/0", "user_de/0", "media/0/Android/data")
    paths = []
    for root in roots:
        path = f"{root}/{package}"
        if shell("sh", "-c", f"test -d {shlex.quote('/data/' + path)} && echo present", check=False) == "present":
            paths.append(path)
    if f"user/0/{package}" not in paths:
        raise RuntimeError(f"App data unavailable: {package}")
    return paths


def capture_data(package):
    paths = app_paths(package)
    fields = [f"--exclude={path}/{name}" for path in paths for name in ("cache", "code_cache")]
    adb("shell", "am", "force-stop", "--user", "0", package)
    marker = f"/data/user/0/{package}/{APP_MARKER}"
    shell("sh", "-c", f"echo verified > {shlex.quote(marker)}")
    archive = ROOT / f"{package}.tar.zst"
    tar = shlex.join(["tar", "-C", "/data", *fields, "-cf", "-", *paths])
    with subprocess.Popen(["adb", "exec-out", tar], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as source:
        subprocess.run(["zstd", "-q", "-T2", "-3", "-o", str(archive)], stdin=source.stdout, check=True, timeout=180)
        source.stdout.close()
        if source.wait(timeout=20):
            raise RuntimeError(f"Could not export app data for {package}")
    return archive, paths


def restore_data(package, item):
    archive, paths = item
    shell("am", "force-stop", "--user", "0", package)
    owners = {}
    for path in paths:
        if path.startswith("media/"):
            continue
        owner = shell("stat", "-c", "%u:%g", f"/data/{path}", check=False)
        if re.fullmatch(r"\d+:\d+", owner):
            owners[path] = owner
    primary = owners.get(f"user/0/{package}")
    if primary is None:
        raise RuntimeError(f"Fresh package data directory unavailable: {package}")
    with subprocess.Popen(["zstd", "-q", "-dc", str(archive)], stdout=subprocess.PIPE) as source:
        result = subprocess.run(["adb", "shell", "-T", "tar -xpf - -C /data"], stdin=source.stdout,
                                capture_output=True, timeout=150)
        source.stdout.close()
        if result.returncode or source.wait(timeout=20):
            raise RuntimeError(f"Could not restore app data for {package}")
    marker = f"/data/user/0/{package}/{APP_MARKER}"
    if shell("cat", marker) != "verified":
        raise RuntimeError(f"Restored app marker unavailable: {package}")
    shell("rm", "-f", marker)
    for path in paths:
        if not path.startswith("media/"):
            shell("chown", "-hR", owners.get(path, primary), f"/data/{path}")
            shell("restorecon", "-RF", f"/data/{path}")


def google_present():
    accounts = shell("dumpsys", "account", check=False)
    return bool(re.search(r"Account \{name=[^}\n]+,\s*type=com\.google\}", accounts))


def open_chrome(path):
    shell("am", "start", "-a", "android.intent.action.VIEW", "-d", FIXTURE_URL + path, "-p", CHROME)


def allow_chrome_fixture():
    # Skip first-run prompts in the disposable instances without signing in to Chrome.
    shell("sh", "-c", "printf '%s' 'chrome --disable-fre --no-default-browser-check' > /data/local/tmp/chrome-command-line")


def check_cookie(stage):
    probe = ROOT / stage
    try:
        wait_for(probe.is_file, 45, "Chrome did not open the test page")
    except RuntimeError:
        return "unverified"
    return "preserved" if probe.read_text() == "yes" else "missing"


def capture_tiktok_baseline():
    shell("monkey", "-p", TIKTOK, "-c", "android.intent.category.LAUNCHER", "1")
    wait_for(lambda: TIKTOK in shell("dumpsys", "activity", "activities", check=False), 20, "TikTok did not launch")
    time.sleep(14)
    shell("input", "tap", "486", "890")
    time.sleep(3)
    png = adb("exec-out", "screencap", "-p")
    if png.startswith(b"\x89PNG\r\n\x1a\n"):
        (SHOTS / "source-tiktok.png").write_bytes(png)


def fresh_data_directory():
    # Copy only the AVD configuration, so even images untouched by -wipe-data are replaced.
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("The temporary AVD test is only supported on Actions")
    avd = Path(os.environ["ANDROID_AVD_HOME"]) / "phone.avd"
    original = avd.with_name("phone.app-test-source.avd")
    avd.rename(original)
    avd.mkdir(mode=0o700)
    shutil.copyfile(original / "config.ini", avd / "config.ini")
    shutil.rmtree(original)


def fixture_ready():
    try:
        with urllib.request.urlopen(FIXTURE_URL + "/health", timeout=2) as response:
            return response.status == 204
    except OSError:
        return False


def main():
    SHOTS.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (ROOT / "fixture.log").open("wb") as out:
        subprocess.Popen([sys.executable, __file__, "fixture"], stdout=out, stderr=out)
    wait_for(fixture_ready, 12, "Chrome fixture server not running")
    source = boot("source-emulator.log")
    try:
        google_source = google_present()
        capture_tiktok_baseline()
        allow_chrome_fixture()
        open_chrome("/seed")
        try:
            wait_for((ROOT / "seed").is_file, 40, "Chrome did not reach the seed page")
            open_chrome("/before")
            chrome_source = check_cookie("before")
        except RuntimeError:
            chrome_source = "unverified"
        apks = {package: get_apks(package, required=package in APPS) for package in (*CHROME_DEPS, *APPS)}
        archives = {package: capture_data(package) for package in APPS}
        print("APP_TEST_CAPTURED", flush=True)
        shell("sync")
    finally:
        stop(source)

    fresh_data_directory()
    fresh = boot("fresh-emulator.log", wipe=True)
    try:
        google_fresh = google_present()
        for package, files in apks.items():
            if not files:
                continue
            method = "install-multiple" if len(files) > 1 else "install"
            print(f"APP_TEST_INSTALL {package}", flush=True)
            adb(method, "-r", *(str(file) for file in files), timeout=220)
        for package, item in archives.items():
            restore_data(package, item)
        allow_chrome_fixture()
        open_chrome("/after")
        chrome_fresh = check_cookie("after")
        report = {
            "chrome_before": chrome_source,
            "chrome_restored": chrome_fresh if chrome_source == "preserved" else "unverified",
            "android_google_source": google_source,
            "android_google_fresh": google_fresh,
            "packages": {package: item[0].stat().st_size for package, item in archives.items()},
        }
        (SHOTS / "app-test-report.json").write_text(json.dumps(report))
        print("APP_TEST_REPORT " + json.dumps(report), flush=True)
        shell("am", "force-stop", "--user", "0", CHROME)
        shell("sync")
    finally:
        stop(fresh)


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["fixture"]:
        ThreadingHTTPServer(("127.0.0.1", FIXTURE_PORT), Fixture).serve_forever()
    else:
        main()
