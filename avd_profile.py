#!/usr/bin/env python3
"""Restore and save an encrypted profile on a trusted Actions runner."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory


CONFIG_ENV = "CLOUD_PHONE_PROFILE_CONFIG"
OBJECT = "profiles/phone-v1.tar.zst.age"
MANIFEST = "profile.json"
INTERNAL_DATA_FILES = (
    "userdata-qemu.img", "userdata-qemu.img.qcow2",
    "encryptionkey.img", "encryptionkey.img.qcow2",
)
# The restore allowlist still accepts older profiles that included an SD disk.
DATA_FILES = (*INTERNAL_DATA_FILES, "sdcard.img", "sdcard.img.qcow2")
MAX_ENCRYPTED = 5 * 1024 ** 3
MAX_UNPACKED = 16 * 1024 ** 3
AVD_FIELDS = ("AvdId", "abi.type", "image.sysdir.1", "hw.device.name", "disk.dataPartition.size")


class ProfileError(Exception):
    pass


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fingerprint(avd, sdk):
    config = dict(line.split("=", 1) for line in (avd / "config.ini").read_text().splitlines() if "=" in line)
    return {
        "format": 1,
        "avd": {key: config.get(key) for key in AVD_FIELDS},
        "image": sha256(sdk / "system-images/android-34/google_apis/x86_64/source.properties"),
        "emulator": sha256(sdk / "emulator/source.properties"),
    }


def read_config():
    raw = os.environ.pop(CONFIG_ENV, "")
    if not raw:
        return None
    try:
        data = json.loads(raw)
        endpoint, bucket, access, secret, identity = (
            data[key].strip() for key in ("endpoint", "bucket", "access_key", "secret_key", "age_identity")
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ProfileError("Invalid R2 profile configuration") from None
    if not re.fullmatch(r"https://[0-9a-f]{32}\.(?:(?:eu|us|fedramp)\.)?r2\.cloudflarestorage\.com", endpoint):
        raise ProfileError("The profile endpoint must be an R2 HTTPS origin")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket):
        raise ProfileError("Invalid R2 bucket name")
    if not access or not secret or not re.fullmatch(r"AGE-SECRET-KEY-1[A-Z0-9]+", identity):
        raise ProfileError("Missing scoped R2 credentials or age identity")
    return endpoint, bucket, access, secret, identity


class Storage:
    def __init__(self, config, key=OBJECT):
        self.endpoint, self.bucket, access, secret, _ = config
        self.env = dict(os.environ, AWS_ACCESS_KEY_ID=access, AWS_SECRET_ACCESS_KEY=secret,
                        AWS_PAGER="", AWS_EC2_METADATA_DISABLED="true",
                        AWS_REQUEST_CHECKSUM_CALCULATION="when_required",
                        AWS_RESPONSE_CHECKSUM_VALIDATION="when_required")
        for name in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
            self.env.pop(name, None)
        self.key = key
        self.uri = f"s3://{self.bucket}/{key}"

    def aws(self, *args):
        result = subprocess.run(
            ["aws", "--region", "auto", "--endpoint-url", self.endpoint, "--cli-connect-timeout", "15",
             "--cli-read-timeout", "60", *args],
            env=self.env, capture_output=True, text=True, timeout=600,
        )
        if result.returncode:
            raise ProfileError(f"R2 operation failed ({args[0]} {args[1]})")
        return result.stdout

    def download(self, destination):
        value = json.loads(self.aws("s3api", "list-objects-v2", "--bucket", self.bucket,
                                   "--prefix", self.key, "--max-keys", "1", "--output", "json"))
        item = next((item for item in value.get("Contents", []) if item["Key"] == self.key), None)
        if item is None:
            return False
        if not 0 < item["Size"] <= MAX_ENCRYPTED:
            raise ProfileError(f"Stored profile size {item['Size']} bytes is outside the allowed range (max {MAX_ENCRYPTED})")
        self.aws("s3", "cp", self.uri, str(destination), "--only-show-errors")
        if destination.stat().st_size != item["Size"]:
            raise ProfileError("Downloaded profile size does not match R2")
        return True

    def upload(self, source):
        size = source.stat().st_size
        if not 0 < size <= MAX_ENCRYPTED:
            raise ProfileError(f"Encrypted profile size {size} bytes is outside the allowed range (max {MAX_ENCRYPTED})")
        self.aws("s3", "cp", str(source), self.uri, "--only-show-errors")
        result = json.loads(self.aws("s3api", "head-object", "--bucket", self.bucket, "--key",
                                    self.key, "--query", "ContentLength", "--output", "json"))
        if result != size:
            raise ProfileError("Uploaded profile size does not match R2")
        print(f"PROFILE_SAVED {size} encrypted bytes")


def save(avd, metadata, identity, work, storage):
    files = [name for name in INTERNAL_DATA_FILES if (avd / name).is_file() and not (avd / name).is_symlink()]
    if not set(files).intersection(DATA_FILES[:2]):
        raise ProfileError("No Android user data disk exists to save")
    disk_stats = [(avd / name).stat() for name in files]
    if sum(item.st_size for item in disk_stats) > MAX_UNPACKED:
        raise ProfileError("AVD data disks exceed the restore size limit")
    print(f"PROFILE_INTERNAL_ALLOCATED {sum(item.st_blocks for item in disk_stats) * 512} bytes")
    (work / MANIFEST).write_text(json.dumps(metadata))
    recipient = subprocess.check_output(["age-keygen", "-y", str(identity)], text=True, stderr=subprocess.DEVNULL).strip()
    sealed = work / "profile.tar.zst.age"
    subprocess.run(
        ["bash", "-o", "pipefail", "-c",
         'out="$1"; recipient="$2"; shift 2; tar --sparse -cf - "$@" | zstd -q -T2 -3 | age -r "$recipient" -o "$out"',
         "save-profile", str(sealed), recipient, "-C", str(avd), *files, "-C", str(work), MANIFEST],
        check=True, timeout=600,
    )
    storage.upload(sealed)


def unpack(sealed, identity, stage):
    processes = []
    try:
        decrypt = subprocess.Popen(["age", "-d", "-i", str(identity), str(sealed)],
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        processes.append(decrypt)
        decompress = subprocess.Popen(["zstd", "-q", "-d", "-c"], stdin=decrypt.stdout, stdout=subprocess.PIPE)
        processes.append(decompress)
        decrypt.stdout.close()
        names = set()
        size = 0
        with decompress.stdout, tarfile.open(fileobj=decompress.stdout, mode="r|") as archive:
            for entry in archive:
                size += entry.size
                if (not entry.isfile() or entry.name not in (*DATA_FILES, MANIFEST) or entry.name in names
                        or size > MAX_UNPACKED or (entry.name == MANIFEST and entry.size > 8192)):
                    raise ProfileError("Unexpected entry in encrypted AVD archive")
                names.add(entry.name)
                archive.extract(entry, path=stage, filter="data")
            # Read to EOF so age verifies authentication for the entire archive.
            while decompress.stdout.read(65536):
                pass
        if any(process.wait(timeout=30) for process in reversed(processes)):
            raise ProfileError("Profile decryption or decompression failed")
        if MANIFEST not in names or not names.intersection(DATA_FILES[:2]):
            raise ProfileError("Incomplete AVD profile archive")
        return names
    finally:
        for process in reversed(processes):
            if process.poll() is None:
                process.kill()
            process.wait()


def restore(avd, metadata, identity, work, storage):
    sealed = work / "profile.tar.zst.age"
    if not storage.download(sealed):
        print("PROFILE_EMPTY")
        return
    stage = work / "restored"
    names = unpack(sealed, identity, stage)
    if json.loads((stage / MANIFEST).read_text()) != metadata:
        raise ProfileError("The stored profile needs the same Android image, Emulator and AVD configuration")
    for name in names.intersection(DATA_FILES):
        shutil.move(stage / name, avd / name)
    print("PROFILE_RESTORED")


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("restore", "save"):
        raise ProfileError("Usage: avd_profile.py restore|save")
    config = read_config()
    if config is None:
        print("PROFILE_DISABLED")
        return
    avd = Path(os.environ["ANDROID_AVD_HOME"]) / "phone.avd"
    metadata = fingerprint(avd, Path(os.environ["ANDROID_HOME"]))
    storage = Storage(config)
    with TemporaryDirectory(prefix="cloud-phone-profile-", dir=os.environ.get("RUNNER_TEMP")) as folder:
        work = Path(folder)
        identity = work / "identity"
        with os.fdopen(os.open(identity, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as credential:
            credential.write(config[-1] + "\n")
        if sys.argv[1] == "restore":
            restore(avd, metadata, identity, work, storage)
            with open(os.environ["GITHUB_OUTPUT"], "a") as output:
                output.write("enabled=true\n")
        else:
            save(avd, metadata, identity, work, storage)


if __name__ == "__main__":
    try:
        main()
    except (ProfileError, KeyError, OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as error:
        print(f"PROFILE_ERROR: {error}" if isinstance(error, ProfileError)
              else f"PROFILE_ERROR: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)
