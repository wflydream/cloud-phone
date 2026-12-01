#!/usr/bin/env python3
"""Test app-only restore using one disposable Actions runner."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

from app_profile import adb, capture_data, get_apks, restore_data, shell

CHROME = "com.android.chrome"
TIKTOK = "com.zhiliaoapp.musically"
APPS = (CHROME, TIKTOK)
CHROME_DEPS = ("com.google.android.trichromelibrary", "com.google.android.webview")
ROOT = Path(os.environ["RUNNER_TEMP"]) / "cloud-phone-app-test"
SHOTS = ROOT / "shots"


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


def google_present():
    accounts = shell("dumpsys", "account", check=False)
    return bool(re.search(r"Account \{name=[^}\n]+,\s*type=com\.google\}", accounts))


def chrome_probe(mode):
    # Skip first-run prompts in the disposable instances without signing in to Chrome.
    shell("sh", "-c", "printf '%s' 'chrome --disable-fre --no-default-browser-check' > /data/local/tmp/chrome-command-line")
    shell("monkey", "-p", CHROME, "-c", "android.intent.category.LAUNCHER", "1")
    adb("forward", "tcp:9222", "localabstract:chrome_devtools_remote")
    try:
        probe = Path(__file__).with_name("app_profile_chrome_probe.mjs")
        result = subprocess.run(["node", str(probe), mode], capture_output=True, timeout=60, text=True)
        verdict = result.stdout.strip()
        if result.returncode or verdict not in ("preserved", "missing"):
            first_error = next((line.strip() for line in result.stderr.splitlines() if line.startswith("Error: ")), "")
            print(f"APP_TEST_CHROME_PROBE_FAILED {mode} {first_error}", flush=True)
            return "unverified"
        return verdict
    finally:
        adb("forward", "--remove", "tcp:9222", check=False)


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


def main():
    SHOTS.mkdir(parents=True, exist_ok=True, mode=0o700)
    source = boot("source-emulator.log")
    try:
        google_source = google_present()
        chrome_source = chrome_probe("seed")
        chrome_seeded_at = time.monotonic()
        capture_tiktok_baseline()
        apks = {package: get_apks(package, ROOT, required=package in APPS, skip_system=package in CHROME_DEPS) for package in (*CHROME_DEPS, *APPS)}
        if chrome_source == "preserved":
            time.sleep(max(0, chrome_seeded_at + 40 - time.monotonic()))
        archives = {package: capture_data(package, ROOT) for package in APPS}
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
        chrome_fresh = chrome_probe("verify")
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
    main()
