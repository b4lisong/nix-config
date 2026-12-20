"""Offline tests for scripts/update-agy.py.

Run with: python3 -I hosts/linux-oci-nixos/tests/test_update_agy.py

Every network read is replaced by an in-memory fixture fetcher.
"""

import base64
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "update-agy.py"
PIN = ROOT / "hosts" / "linux-oci-nixos" / "agy.json"

BASE = "https://storage.googleapis.com/antigravity-public/antigravity-cli"
OLD_HEX = "11" * 64
NEW_HEX = "ab" * 64


def url(version, build="6330288968695808", platform="linux-arm", name="cli_linux_arm64.tar.gz"):
    return f"{BASE}/{version}-{build}/{platform}/{name}"


def sri(hex_digest):
    return "sha512-" + base64.b64encode(bytes.fromhex(hex_digest)).decode()


def pin(version="1.6.2", hex_digest=OLD_HEX):
    return {
        "platforms": {"aarch64-linux": {"glibc": {"hash": sri(hex_digest), "url": url(version)}}},
        "version": version,
    }


def manifest(version="1.7.0", entry=None, **overrides):
    arm = {"url": url(version), "sha512": NEW_HEX}
    arm.update(entry or {})
    body = {
        "version": version,
        "platforms": {
            "linux-x64": {"url": url(version, platform="linux-x64", name="cli_linux_x64.tar.gz"), "sha512": "cd" * 64},
            "linux-arm": arm,
        },
    }
    body.update(overrides)
    return json.dumps(body).encode()


def load():
    sys.dont_write_bytecode = True  # keep the checkout clean for the workflow guards
    spec = importlib.util.spec_from_file_location("update_agy", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class UpdateAgyTest(unittest.TestCase):
    def setUp(self):
        self.agy = load()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.pin = Path(self.dir.name) / "agy.json"
        self.write(pin())
        self.requests = []

    def write(self, value):
        self.pin.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")

    def run_update(self, latest=b"1.7.0", body=None):
        responses = {f"{BASE}/latest": latest}
        if body is not None:
            responses[f"{BASE}/{latest.decode().strip()}/manifest.json"] = body

        def fetch(address, limit):
            self.requests.append(address)
            if address not in responses:
                raise AssertionError(f"unexpected request {address}")
            return responses[address]

        return self.agy.update(self.pin, fetch)

    def assert_rejected(self, pattern, **kwargs):
        before = self.pin.read_bytes()
        with self.assertRaisesRegex(self.agy.UpdateError, pattern):
            self.run_update(**kwargs)
        self.assertEqual(self.pin.read_bytes(), before, "a rejected update must leave the pin untouched")
        self.assertEqual(os.listdir(self.dir.name), ["agy.json"], "no temporary files may remain")

    def test_repository_pin_is_valid_and_arm_glibc_only(self):
        value = json.loads(PIN.read_text())
        self.assertEqual(self.agy.validate_pin(value), self.agy.parse_version(value["version"]))
        self.assertEqual(list(value["platforms"]), ["aarch64-linux"])
        self.assertEqual(list(value["platforms"]["aarch64-linux"]), ["glibc"])

    def test_updates_only_arm_glibc_with_sri_hash(self):
        self.assertTrue(self.run_update(latest=b"1.7.0\n", body=manifest()))
        self.assertEqual(json.loads(self.pin.read_text()), pin("1.7.0", NEW_HEX))
        self.assertEqual(self.pin.read_text(), json.dumps(pin("1.7.0", NEW_HEX), indent=2, sort_keys=True) + "\n")
        self.assertEqual(self.requests, [f"{BASE}/latest", f"{BASE}/1.7.0/manifest.json"])

    def test_same_version_is_a_noop_without_fetching_the_manifest(self):
        before = self.pin.read_bytes()
        self.assertFalse(self.run_update(latest=b"1.6.2"))
        self.assertEqual(self.pin.read_bytes(), before)
        self.assertEqual(self.requests, [f"{BASE}/latest"])

    def test_rejects_downgrade(self):
        self.assert_rejected("downgrade", latest=b"1.6.1")
        self.assert_rejected("downgrade", latest=b"0.99.99")

    def test_rejects_non_stable_latest(self):
        for latest in [b"1.7.0-beta.1", b"1.7", b"v1.7.0", b"01.7.0", b"1.7.0+1", b"1.7.0 ", b"1.7.0\n\n", b""]:
            with self.subTest(latest=latest):
                self.assert_rejected("version", latest=latest)

    def test_rejects_manifest_version_mismatch(self):
        self.assert_rejected("version", body=manifest(version="1.7.1"))

    def test_rejects_untrusted_or_mismatched_urls(self):
        bad = [
            url("1.7.0").replace("https://", "http://"),
            url("1.7.0").replace("storage.googleapis.com", "storage.googleapis.com.evil.test"),
            url("1.7.0").replace("storage.googleapis.com", "evil.test/storage.googleapis.com"),
            url("1.7.0").replace("https://", "https://user@"),
            url("1.7.0").replace(".com/", ".com:443/"),
            url("1.6.9"),
            url("1.7.0", build="abc"),
            url("1.7.0", build=""),
            url("1.7.0", platform="linux-arm-musl"),
            url("1.7.0", platform="linux-x64"),
            url("1.7.0", name="cli_linux_arm64_musl.tar.gz"),
            url("1.7.0", name="install.sh"),
            url("1.7.0") + "?x=1",
            url("1.7.0") + "#x",
            url("1.7.0").replace("/linux-arm/", "/linux-arm/../linux-arm/"),
        ]
        for value in bad:
            with self.subTest(url=value):
                self.assert_rejected("url", body=manifest(entry={"url": value}))

    def test_rejects_bad_digests(self):
        for value in ["AB" * 64, "ab" * 63, "ab" * 65, "zz" * 64, sri(NEW_HEX), 7]:
            with self.subTest(sha512=value):
                self.assert_rejected("sha512", body=manifest(entry={"sha512": value}))

    def test_rejects_missing_platform_and_malformed_json(self):
        self.assert_rejected("linux-arm", body=manifest(platforms={"linux-x64": {"url": url("1.7.0"), "sha512": NEW_HEX}}))
        self.assert_rejected("manifest", body=b"{not json")
        self.assert_rejected("manifest", body=b"[]")

    def test_rejects_invalid_current_pin(self):
        broken = pin()
        broken["platforms"]["x86_64-linux"] = broken["platforms"]["aarch64-linux"]
        self.write(broken)
        self.assert_rejected("pin", body=manifest())

    def test_fetcher_only_allows_the_official_endpoints(self):
        with self.assertRaisesRegex(self.agy.UpdateError, "endpoint"):
            self.agy.fetch("https://example.com/latest", 64)


if __name__ == "__main__":
    unittest.main()
