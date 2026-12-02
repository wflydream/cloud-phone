#!/usr/bin/env python3
"""Use an encrypted TikTok app profile and reinstall its exact APK runtime."""
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory

from app_profile import APP_MARKER, adb, capture_data, get_apks, restore_data, sha256, shell
from avd_profile import MAX_UNPACKED, ProfileError, Storage, fingerprint, read_config, restore as restore_legacy

PACKAGE = "com.zhiliaoapp.musically"
PROFILE_KEY = "profiles/tiktok-v1.age"
STATE_REPO = "wflydream/cloud-phone-state"
RUNTIME = "tiktok-runtime.tar"
MANIFEST = "profile.json"
APP_ARCHIVE = "app.tar.zst"
APK_NAME = re.compile(r"[a-zA-Z0-9_.-]+\.apk")
CHECKSUM = re.compile(r"[a-f0-9]{64}")
APP_ROOTS = tuple(f"{root}/{PACKAGE}" for root in ("user/0", "user_de/0", "media/0/Android/data"))


def tag(manifest):
    return "tiktok-runtime-" + manifest["runtime_sha256"]


def git_release(*args, check=True):
    token = os.environ.get("STATE_PAT")
    if not token:
        raise ProfileError("Private runtime repository credentials are missing")
    result = subprocess.run(["gh", *args], env={**os.environ, "GH_TOKEN": token},
                            capture_output=True, text=True, timeout=450)
    if check and result.returncode:
        raise ProfileError(f"Private runtime operation failed ({args[0]} {args[1]})")
    return result


def require_private_repo():
    if git_release("api", f"repos/{STATE_REPO}", "--jq", ".private").stdout.strip() != "true":
        raise ProfileError("TikTok runtime must use the private state repository")


def runtime_release(manifest):
    result = git_release("api", f"repos/{STATE_REPO}/releases/tags/{tag(manifest)}", check=False)
    if result.returncode:
        if "HTTP 404" in result.stderr:
            return None
        raise ProfileError("Could not read the private TikTok runtime release")
    return json.loads(result.stdout)


def ensure_runtime(runtime, manifest):
    require_private_repo()
    release = runtime_release(manifest)
    if release is None:
        git_release("release", "create", tag(manifest), "-R", STATE_REPO, "--title", "TikTok APK runtime",
                    "--notes", "APK files used to reinstall the saved TikTok version. No app data.")
        release = runtime_release(manifest)
    assets = [asset for asset in release["assets"] if asset["name"] == RUNTIME]
    if not assets:
        git_release("release", "upload", tag(manifest), str(runtime), "-R", STATE_REPO)
        assets = [a for a in runtime_release(manifest)["assets"] if a["name"] == RUNTIME]
    expected = "sha256:" + manifest["runtime_sha256"]
    if len(assets) != 1 or assets[0]["state"] != "uploaded" or assets[0]["size"] != runtime.stat().st_size:
        raise ProfileError("Private runtime upload could not be verified")
    digest = assets[0].get("digest")
    if digest and digest != expected:
        raise ProfileError("Private runtime checksum mismatch")


def make_runtime(work):
    files = get_apks(PACKAGE, work)
    if len({p.name for p in files}) != len(files) or not all(APK_NAME.fullmatch(p.name) for p in files):
        raise ProfileError("Unexpected TikTok APK filename")
    runtime = work / RUNTIME
    with tarfile.open(runtime, "w") as archive:
        for file in sorted(files):
            item = archive.gettarinfo(str(file), arcname=file.name)
            item.uid = item.gid = item.mtime = 0
            item.uname = item.gname = ""
            item.mode = 0o600
            with file.open("rb") as data:
                archive.addfile(item, data)
    return runtime


def unpack_runtime(runtime, target):
    target.mkdir()
    with tarfile.open(runtime, "r:") as archive:
        files = archive.getmembers()
        if not files or len(files) > 100 or len({m.name for m in files}) != len(files):
            raise ProfileError("Unexpected APK set in private runtime")
        if any(not m.isfile() or not APK_NAME.fullmatch(m.name) or m.size <= 0 for m in files):
            raise ProfileError("Unrecognized APK entry")
        archive.extractall(target, filter="data")


def in_app(path, roots):
    p = PurePosixPath(path)
    return not p.is_absolute() and ".." not in p.parts and any(
        p == PurePosixPath(root) or PurePosixPath(root) in p.parents for root in roots
    )


def check_app_archive(archive, roots):
    total = 0
    marker = f"{APP_ROOTS[0]}/{APP_MARKER}"
    found = False
    with subprocess.Popen(["zstd", "-q", "-dc", str(archive)], stdout=subprocess.PIPE) as process:
        with tarfile.open(fileobj=process.stdout, mode="r|") as stream:
            for item in stream:
                total += item.size
                if not in_app(item.name, roots) or total > MAX_UNPACKED:
                    raise ProfileError("Entry outside the TikTok profile")
                if item.issym() or item.islnk():
                    destination = item.linkname
                    if item.issym():
                        destination = posixpath.join(posixpath.dirname(item.name), destination)
                    if not in_app(posixpath.normpath(destination), roots):
                        raise ProfileError("TikTok profile contains an external link")
                elif not (item.isfile() or item.isdir()):
                    raise ProfileError("Unexpected file type in TikTok profile")
                if str(PurePosixPath(item.name)) == marker and item.isfile() and item.size == 9:
                    found = stream.extractfile(item).read() == b"verified\n"
        while process.stdout.read(65536):
            pass
        if process.wait(timeout=30):
            raise ProfileError("TikTok profile decompression failed")
    if not found:
        raise ProfileError("TikTok app archive is missing its restore marker")


def read_manifest(work):
    manifest = json.loads((work / MANIFEST).read_text())
    paths = manifest.get("paths")
    if manifest.get("format") != 1 or manifest.get("package") != PACKAGE or not isinstance(paths, list):
        raise ProfileError("Unsupported TikTok profile manifest")
    if not all(isinstance(p, str) and p in APP_ROOTS for p in paths) or APP_ROOTS[0] not in paths or len(set(paths)) != len(paths):
        raise ProfileError("Unexpected TikTok data directories")
    if any(not CHECKSUM.fullmatch(manifest.get(key, "")) for key in ("runtime_sha256", "archive_sha256")):
        raise ProfileError("Missing TikTok profile checksums")
    if sha256(work / APP_ARCHIVE) != manifest["archive_sha256"]:
        raise ProfileError("TikTok app data checksum mismatch")
    return manifest


def unseal(sealed, identity, work):
    seen = set()
    with subprocess.Popen(["age", "-d", "-i", str(identity), str(sealed)],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
            for item in archive:
                if item.name not in (MANIFEST, APP_ARCHIVE) or item.name in seen or not item.isfile():
                    raise ProfileError("Unexpected entry in encrypted TikTok profile")
                if item.name == MANIFEST and item.size > 8192:
                    raise ProfileError("TikTok profile manifest is too large")
                seen.add(item.name)
                archive.extract(item, work, filter="data")
        # Read the end of the stream so age verifies the complete archive.
        while process.stdout.read(65536):
            pass
        if process.wait(timeout=30) or seen != {MANIFEST, APP_ARCHIVE}:
            raise ProfileError("TikTok profile could not be authenticated")


def prepare(work, config, identity, scratch):
    sealed = scratch / "tiktok.age"
    if not Storage(config, PROFILE_KEY).download(sealed):
        avd = Path(os.environ["ANDROID_AVD_HOME"]) / "phone.avd"
        restore_legacy(avd, fingerprint(avd, Path(os.environ["ANDROID_HOME"])),
                       identity, scratch, Storage(config))
        return
    prepared = work / "prepared"
    prepared.mkdir()
    unseal(sealed, identity, prepared)
    manifest = read_manifest(prepared)
    check_app_archive(prepared / APP_ARCHIVE, manifest["paths"])
    comparison_sha = os.environ.get("TIKTOK_RUNTIME_SHA")
    pinned_sha = os.environ.get("TIKTOK_PINNED_RUNTIME_SHA")
    runtime_sha = comparison_sha or pinned_sha or manifest["runtime_sha256"]
    if not CHECKSUM.fullmatch(runtime_sha):
        raise ProfileError("Invalid experimental TikTok runtime checksum")
    runtime = scratch / RUNTIME
    if comparison_sha:
        if not Storage(config, f"runtime-test/{comparison_sha}.tar").download(runtime):
            raise ProfileError("Experimental TikTok runtime not found")
    else:
        require_private_repo()
        selected = {"runtime_sha256": runtime_sha}
        release = runtime_release(selected) if pinned_sha else None
        if pinned_sha and not any(asset["name"] == RUNTIME and asset["state"] == "uploaded"
                                  for asset in (release or {}).get("assets", [])):
            if not Storage(config, f"runtime-test/{pinned_sha}.tar").download(runtime):
                raise ProfileError("Pinned TikTok runtime is missing")
            if sha256(runtime) != pinned_sha:
                raise ProfileError("Staged TikTok runtime checksum mismatch")
            ensure_runtime(runtime, selected)
            print("TIKTOK_PINNED_RUNTIME_PUBLISHED")
        else:
            git_release("release", "download", tag(selected), "-R", STATE_REPO,
                        "--pattern", RUNTIME, "--dir", str(scratch))
    if sha256(runtime) != runtime_sha:
        raise ProfileError("Downloaded TikTok runtime checksum mismatch")
    unpack_runtime(runtime, prepared / "apks")
    if pinned_sha:
        print("TIKTOK_PINNED_RUNTIME_READY")
    print("TIKTOK_PROFILE_READY")


def apply(work):
    prepared = work / "prepared"
    if not prepared.exists():
        return
    manifest = read_manifest(prepared)
    files = sorted((prepared / "apks").glob("*.apk"))
    command = "install-multiple" if len(files) > 1 else "install"
    adb(command, "-r", *(str(p) for p in files), timeout=220)
    if not shell("pm", "path", PACKAGE).startswith("package:"):
        raise ProfileError("TikTok runtime was not installed")
    restore_data(PACKAGE, (prepared / APP_ARCHIVE, manifest["paths"]))
    print("PROFILE_RESTORED TIKTOK_ONLY")


def capture(work):
    captured = work / "captured"
    captured.mkdir()
    runtime = make_runtime(captured)
    data, paths = capture_data(PACKAGE, captured)
    data.rename(captured / APP_ARCHIVE)
    data = captured / APP_ARCHIVE
    manifest = {
        "format": 1, "package": PACKAGE, "paths": paths,
        "runtime_sha256": sha256(runtime), "archive_sha256": sha256(data),
    }
    check_app_archive(data, paths)
    (captured / MANIFEST).write_text(json.dumps(manifest))
    print(f"TIKTOK_PROFILE_CAPTURED {data.stat().st_size} compressed bytes")


def publish(work, config, identity, scratch):
    captured = work / "captured"
    manifest = read_manifest(captured)
    ensure_runtime(captured / RUNTIME, manifest)
    archive = scratch / "profile.tar"
    with tarfile.open(archive, "w") as tar:
        for name in (MANIFEST, APP_ARCHIVE):
            tar.add(captured / name, arcname=name)
    recipient = subprocess.check_output(["age-keygen", "-y", str(identity)], text=True,
                                        stderr=subprocess.DEVNULL).strip()
    sealed = scratch / "tiktok.age"
    subprocess.run(["age", "-r", recipient, "-o", str(sealed), str(archive)], check=True, timeout=180)
    Storage(config, PROFILE_KEY).upload(sealed)


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("prepare", "apply", "capture", "publish"):
        raise ProfileError("Usage: tiktok_profile.py prepare|apply|capture|publish")
    os.umask(0o077)
    mode = sys.argv[1]
    work = Path(os.environ["RUNNER_TEMP"]) / "cloud-phone-tiktok"
    work.mkdir(mode=0o700, exist_ok=True)
    if mode == "apply":
        return apply(work)
    if mode == "capture":
        return capture(work)

    config = read_config()
    if config is None:
        if mode == "publish":
            raise ProfileError("TikTok profile configuration is missing")
        print("PROFILE_DISABLED")
        return
    with TemporaryDirectory(dir=work) as folder:
        scratch = Path(folder)
        identity = scratch / "identity"
        identity.write_text(config[-1] + "\n")
        if mode == "publish":
            publish(work, config, identity, scratch)
        else:
            prepare(work, config, identity, scratch)
            with open(os.environ["GITHUB_OUTPUT"], "a") as output:
                output.write("enabled=true\n")


if __name__ == "__main__":
    try:
        main()
    except (ProfileError, RuntimeError, OSError, ValueError, KeyError, TypeError, tarfile.TarError,
            subprocess.SubprocessError) as error:
        print(f"PROFILE_ERROR: {error}" if isinstance(error, (ProfileError, RuntimeError))
              else f"PROFILE_ERROR: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)
