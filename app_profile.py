"""Archive and restore Android package data on an isolated runner."""
from pathlib import Path
import re
import shlex
import subprocess

APP_MARKER = ".cloud-phone-app-profile"


def adb(*args, timeout=45, check=True):
    result = subprocess.run(["adb", *args], capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"adb {args[0]} failed (exit {result.returncode})")
    return result.stdout



def shell(*args, **kwargs):
    return adb("shell", shlex.join(args), **kwargs).decode(errors="replace").strip()



def get_apks(package, work, *, required=True, skip_system=False):
    paths = [line.removeprefix("package:") for line in shell("pm", "path", package, check=False).splitlines()
             if line.startswith("package:")]
    if not paths:
        if required:
            raise RuntimeError(f"Source package unavailable: {package}")
        return []
    # The same platform image already includes system APKs at their factory versions.
    if skip_system and not paths[0].startswith("/data/app/"):
        return []
    folder = work / package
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



def capture_data(package, work):
    paths = app_paths(package)
    fields = [f"--exclude={path}/{name}" for path in paths for name in ("cache", "code_cache")]
    adb("shell", "am", "force-stop", "--user", "0", package)
    marker = f"/data/user/0/{package}/{APP_MARKER}"
    shell("sh", "-c", f"echo verified > {shlex.quote(marker)}")
    archive = work / f"{package}.tar.zst"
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
        decompression = source.wait(timeout=20)
        if result.returncode or decompression:
            output = (result.stdout + result.stderr).decode(errors="replace").lower()
            reasons = ("no space left", "permission denied", "operation not permitted", "file exists",
                       "no such file", "read-only file system", "bad header", "short read", "empty archive",
                       "unexpected eof", "device offline", "no devices", "input/output error", "not a directory")
            detail = ", ".join(reason for reason in reasons if reason in output) or "no recognized tar error"
            raise RuntimeError(f"Could not restore app data for {package} "
                               f"(adb={result.returncode}, zstd={decompression}: {detail})")
    marker = f"/data/user/0/{package}/{APP_MARKER}"
    if shell("cat", marker) != "verified":
        raise RuntimeError(f"Restored app marker unavailable: {package}")
    shell("rm", "-f", marker)
    for path in paths:
        if not path.startswith("media/"):
            shell("chown", "-hR", owners.get(path, primary), f"/data/{path}")
            shell("restorecon", "-RF", f"/data/{path}")
