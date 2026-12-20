#!/usr/bin/env python3
"""Update the oci-nixos Antigravity CLI (agy) source pin.

Usage: python3 -I scripts/update-agy.py hosts/linux-oci-nixos/agy.json

Reads only Google's official `latest` and `<version>/manifest.json`, then
rewrites the pin atomically with the aarch64-linux glibc ("linux-arm") source.
Exits 0 whether or not the pin changed; any validation failure exits non-zero
and leaves the pin untouched.
"""

import base64
import binascii
import json
import os
import re
import sys
import tempfile
import urllib.request
from pathlib import Path

BASE = "https://storage.googleapis.com/antigravity-public/antigravity-cli"
VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
ENDPOINT = re.compile(re.escape(BASE) + r"/(?:latest|" + VERSION + r"/manifest\.json)")
SHA512 = re.compile(r"[0-9a-f]{128}")


class UpdateError(Exception):
    pass


def parse_version(value):
    if not isinstance(value, str) or not re.fullmatch(VERSION, value):
        raise UpdateError(f"not a stable version: {value!r}")
    return tuple(map(int, value.split(".")))


def check_url(value, version):
    pattern = re.escape(f"{BASE}/{version}-") + r"[0-9]+/linux-arm/cli_linux_arm64\.tar\.gz"
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise UpdateError(f"unexpected linux-arm url: {value!r}")
    return value


def validate_pin(value):
    try:
        if set(value) != {"platforms", "version"} or set(value["platforms"]) != {"aarch64-linux"}:
            raise KeyError
        arm = value["platforms"]["aarch64-linux"]
        if set(arm) != {"glibc"} or set(arm["glibc"]) != {"hash", "url"}:
            raise KeyError
        version = parse_version(value["version"])
        check_url(arm["glibc"]["url"], value["version"])
        digest = arm["glibc"]["hash"]
        if not (digest.startswith("sha512-") and len(base64.b64decode(digest[7:], validate=True)) == 64):
            raise KeyError
    except (KeyError, TypeError, AttributeError, binascii.Error, UpdateError) as error:
        raise UpdateError(f"invalid current pin: {error}") from None
    return version


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise UpdateError("refusing redirect from official endpoint")


def fetch(address, limit):
    if not ENDPOINT.fullmatch(address):
        raise UpdateError(f"not an official endpoint: {address}")
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(address, timeout=30) as response:
        body = response.read(limit + 1)
    if len(body) > limit:
        raise UpdateError(f"response too large: {address}")
    return body


def update(pin_path, fetcher=fetch):
    pin_path = Path(pin_path)
    current_text = pin_path.read_text()
    try:
        current = validate_pin(json.loads(current_text))
    except json.JSONDecodeError as error:
        raise UpdateError(f"invalid current pin: {error}") from None

    raw = fetcher(f"{BASE}/latest", 64)
    try:
        latest = raw.decode("ascii")
    except UnicodeDecodeError:
        raise UpdateError("latest version is not ASCII") from None
    latest = latest[:-1] if latest.endswith("\n") else latest
    wanted = parse_version(latest)
    if wanted < current:
        raise UpdateError(f"refusing downgrade from {json.loads(current_text)['version']} to {latest}")
    if wanted == current:
        print(f"agy is up to date: {latest}")
        return False

    try:
        manifest = json.loads(fetcher(f"{BASE}/{latest}/manifest.json", 1 << 20))
        if not isinstance(manifest, dict):
            raise ValueError("not an object")
    except ValueError as error:
        raise UpdateError(f"invalid manifest: {error}") from None
    if manifest.get("version") != latest:
        raise UpdateError(f"manifest version {manifest.get('version')!r} does not match {latest}")
    entry = manifest.get("platforms", {}).get("linux-arm") if isinstance(manifest.get("platforms"), dict) else None
    if not isinstance(entry, dict):
        raise UpdateError("manifest has no linux-arm platform")
    url = check_url(entry.get("url"), latest)
    digest = entry.get("sha512")
    if not isinstance(digest, str) or not SHA512.fullmatch(digest):
        raise UpdateError(f"unexpected linux-arm sha512: {digest!r}")

    pin = {
        "platforms": {
            "aarch64-linux": {
                "glibc": {"hash": "sha512-" + base64.b64encode(bytes.fromhex(digest)).decode(), "url": url}
            }
        },
        "version": latest,
    }
    validate_pin(pin)
    fd, temp = tempfile.mkstemp(dir=pin_path.parent, prefix=f".{pin_path.name}.")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(json.dumps(pin, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o644)
        os.replace(temp, pin_path)
    except BaseException:
        os.unlink(temp)
        raise
    print(f"agy updated: {json.loads(current_text)['version']} -> {latest}")
    return True


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    try:
        update(sys.argv[1])
    except UpdateError as error:
        sys.exit(f"agy update rejected: {error}")
