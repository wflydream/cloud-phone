"""Archive and restore Android package data on an isolated runner."""
import hashlib
from pathlib import Path
import re
import shlex
import subprocess
import tarfile
from tempfile import TemporaryDirectory

APP_MARKER = ".cloud-phone-app-profile"


def adb(*args, timeout=45, check=True):
    result = subprocess.run(["adb", *args], capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"adb {args[0]} failed (exit {result.returncode})")
    return result.stdout



def shell(*args, **kwargs):
    return adb("shell", shlex.join(args), **kwargs).decode(errors="replace").strip()


def sha256(path):
    with path.open("rb") as data:
        return hashlib.file_digest(data, "sha256").hexdigest()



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
    if shell("cat", marker) != "verified":
        raise RuntimeError(f"Could not write the app capture marker for {package}")
    archive = work / f"{package}.tar.zst"
    remote = f"/data/local/tmp/cloud-phone-capture-{package}.tar"
    tar = shlex.join(["tar", "-C", "/data", *fields, "-cf", remote, *paths])
    try:
        result = subprocess.run(["adb", "shell", "-T", "umask 077; " + tar],
                                capture_output=True, timeout=180)
        if result.returncode:
            raise RuntimeError(f"Android tar could not finish exporting {package} (exit {result.returncode})")
        expected = shell("sha256sum", remote).partition(" ")[0]
        with TemporaryDirectory(dir=work) as directory:
            raw = Path(directory) / "app.tar"
            adb("pull", remote, str(raw), timeout=240)
            if sha256(raw) != expected:
                raise RuntimeError(f"Exported archive checksum mismatch for {package}")
            subprocess.run(["zstd", "-q", "-T2", "-3", "-o", str(archive), str(raw)], check=True, timeout=180)
    finally:
        shell("rm", "-f", remote, marker, check=False)
    return archive, paths



def portable_tar(archive, destination):
    # Older Android tar readers reject some extended numeric/PAX headers.
    with subprocess.Popen(["zstd", "-q", "-dc", str(archive)], stdout=subprocess.PIPE) as source:
        with (
            tarfile.open(fileobj=source.stdout, mode="r|") as original,
            tarfile.open(destination, "w", format=tarfile.GNU_FORMAT) as normalized,
        ):
            for entry in original:
                item = tarfile.TarInfo(entry.name)
                item.type = tarfile.REGTYPE if entry.isfile() else entry.type
                item.linkname = entry.linkname
                item.mode = entry.mode & 0o777
                item.mtime = max(0, min(int(entry.mtime), 0o77777777777))
                item.size = entry.size if entry.isfile() else 0
                if entry.isfile():
                    with original.extractfile(entry) as data:
                        normalized.addfile(item, data)
                else:
                    normalized.addfile(item)
        while source.stdout.read(65536):
            pass
        if source.wait(timeout=30):
            raise RuntimeError("App archive decompression failed")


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
    remote = f"/data/local/tmp/cloud-phone-{package}.tar"
    marker = f"/data/user/0/{package}/{APP_MARKER}"
    try:
        with TemporaryDirectory(dir=archive.parent) as directory:
            raw = Path(directory) / "app.tar"
            portable_tar(archive, raw)
            expected = sha256(raw)
            # The ADB file-transfer protocol preserves the binary tar across versions of adbd.
            adb("push", str(raw), remote, timeout=240)
        if shell("sha256sum", remote, check=False).partition(" ")[0] != expected:
            raise RuntimeError(f"Transferred archive checksum mismatch for {package}")
        print("APP_PROFILE_TRANSFER_VERIFIED", flush=True)
        result = subprocess.run(["adb", "shell", "-T", shlex.join(["tar", "-xpf", remote, "-C", "/data"])],
                                capture_output=True, timeout=180)
        if result.returncode:
            output = (result.stdout + result.stderr).decode(errors="replace").lower()
            reasons = ("no space left", "permission denied", "operation not permitted", "file exists",
                       "no such file", "read-only file system", "bad header", "short read", "empty archive",
                       "unexpected eof", "device offline", "no devices", "input/output error", "not a directory")
            detail = ", ".join(reason for reason in reasons if reason in output) or "no recognized tar error"
            raise RuntimeError(f"Could not extract the verified app archive for {package}: {detail}")
        print("APP_PROFILE_EXTRACTED", flush=True)
    finally:
        shell("rm", "-f", remote, check=False)
    for path in paths:
        if not path.startswith("media/"):
            try:
                shell("chown", "-hR", owners.get(path, primary), f"/data/{path}")
            except RuntimeError as error:
                raise RuntimeError(f"Could not assign Android ownership for {path}") from error
            try:
                shell("restorecon", "-RF", f"/data/{path}")
            except RuntimeError as error:
                raise RuntimeError(f"Could not restore SELinux labels for {path}") from error
    if shell("cat", marker, check=False) != "verified":
        raise RuntimeError(f"Restored app marker unavailable: {package}")
    shell("rm", "-f", marker, check=False)
