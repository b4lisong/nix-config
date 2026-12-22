"""Run: python3 -B -m unittest discover -s tests/release"""

import contextlib
import copy
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/release"))
import inventory

NIXOS, DARWIN = "nixosConfigurations", "darwinConfigurations"


def store(char, suffix=""):
    return f"/nix/store/{char * 32}-system{suffix}"


def host(name, platform="x86_64-linux", family=NIXOS, char="a"):
    tail = "config.system.build.toplevel" if family == NIXOS else "system"
    return {
        "family": family,
        "name": name,
        "platform": platform,
        "selector": f"{family}.{name}.{tail}",
        "drvPath": store(char, ".drv"),
        "outPath": store(char),
    }


def evidence(*hosts):
    names = {
        family: sorted(h["name"] for h in hosts if h["family"] == family)
        for family in (NIXOS, DARWIN)
    }
    return {"schema": 1, "enumerated": names, "hosts": list(hosts)}


def triple(item):
    return {key: item[key] for key in ("family", "name", "platform")}


def meta(platform, char="a"):
    return {"platform": platform, "drv": store(char, ".drv"), "out": store(char)}


class CliCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = inventory.main([str(arg) for arg in args])
        return code, out.getvalue(), err.getvalue()

    def assert_blocked(self, result, message):
        code, out, err = result
        self.assertEqual((code, out), (1, ""))
        self.assertIn(message, err)


class EmitTests(CliCase):
    def setUp(self):
        super().setUp()
        (self.dir / "flake.nix").touch()
        self.names = {NIXOS: ["beta", "alpha"], DARWIN: ["mac"]}
        self.metadata = {
            NIXOS: {"beta": meta("aarch64-linux", "b"), "alpha": meta("x86_64-linux")},
            DARWIN: {"mac": meta("aarch64-darwin", "c")},
        }
        self.calls = []

    def emit(self, fail_at=None, raw=None):
        def run(command, **kwargs):
            self.calls.append((command, kwargs))
            index = len(self.calls) - 1
            family = command[-3].removeprefix(".#")
            source = self.names if command[-1] == "builtins.attrNames" else self.metadata
            stdout = json.dumps(source[family]) if raw is None else raw
            return subprocess.CompletedProcess(command, int(index == fail_at), stdout)

        with mock.patch.object(inventory.subprocess, "run", side_effect=run):
            return self.cli("emit", self.dir)

    def test_sorted_evidence(self):
        code, out, err = self.emit()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(
            json.loads(out),
            evidence(
                host("mac", "aarch64-darwin", DARWIN, "c"),
                host("alpha"),
                host("beta", "aarch64-linux", char="b"),
            ),
        )

    def test_enumerates_both_families_before_metadata(self):
        self.emit()
        self.assertEqual(len(self.calls), 4)
        for command, kwargs in self.calls:
            self.assertEqual(
                command[:-3],
                ["nix", "eval", "--no-write-lock-file", "--no-update-lock-file", "--json"],
            )
            self.assertEqual(Path(kwargs["cwd"]), self.dir.resolve())
        self.assertEqual({c[-3] for c, _ in self.calls[:2]}, {f".#{NIXOS}", f".#{DARWIN}"})
        self.assertTrue(all(c[-1] == "builtins.attrNames" for c, _ in self.calls[:2]))
        for command, _ in self.calls[2:]:
            self.assertIn("mapAttrs", command[-1])
            self.assertIn("pkgs.stdenv.hostPlatform.system", command[-1])
            # Nix serialises any attrset containing outPath as a bare string.
            self.assertNotIn("outPath =", command[-1])
            linux = command[-3] == f".#{NIXOS}"
            self.assertEqual("config.system.build.toplevel" in command[-1], linux)

    def test_one_empty_family_ok(self):
        self.names[DARWIN], self.metadata[DARWIN] = [], {}
        code, out, _ = self.emit()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["enumerated"][DARWIN], [])

    def test_empty_total_blocks(self):
        self.names = {NIXOS: [], DARWIN: []}
        self.metadata = {NIXOS: {}, DARWIN: {}}
        self.assert_blocked(self.emit(), "no hosts")

    def test_each_failed_eval_blocks(self):
        for index in range(4):
            with self.subTest(index=index):
                self.calls = []
                self.assert_blocked(self.emit(fail_at=index), "nix eval failed")

    def test_nix_unavailable_or_bad_json_blocks(self):
        with mock.patch.object(inventory.subprocess, "run", side_effect=FileNotFoundError):
            self.assert_blocked(self.cli("emit", self.dir), "cannot run nix")
        self.assert_blocked(self.emit(raw=""), "invalid JSON")

    def test_dropped_or_extra_metadata_blocks(self):
        dropped = self.metadata[NIXOS].pop("beta")
        self.assert_blocked(self.emit(), "does not match enumerated")
        self.calls = []
        self.metadata[NIXOS].update(beta=dropped, extra=dropped)
        self.assert_blocked(self.emit(), "does not match enumerated")

    def test_bad_names_block_before_metadata(self):
        for names, message in (
            (["a.b"], "invalid name"),
            (["alpha", "alpha"], "duplicate"),
            ({}, "list"),
        ):
            with self.subTest(names=names):
                self.calls, self.names[NIXOS] = [], names
                self.assert_blocked(self.emit(), message)
                self.assertLessEqual(len(self.calls), 2)

    def test_bad_metadata_blocks(self):
        good = meta("x86_64-linux")
        for bad, message in (
            (store("a"), "metadata"),
            ({**good, "platform": "aarch64-darwin"}, "platform"),
            ({**good, "platform": "riscv64-linux"}, "platform"),
            ({**good, "drv": None}, "drvPath"),
            ({**good, "out": store("a", ".drv")}, "outPath"),
        ):
            with self.subTest(bad=bad):
                self.calls, self.metadata[NIXOS]["alpha"] = [], bad
                self.assert_blocked(self.emit(), message)

    def test_requires_local_flake_directory(self):
        (self.dir / "flake.nix").unlink()
        self.assert_blocked(self.emit(), "flake.nix")
        self.assert_blocked(self.cli("emit", "github:example/repo"), "flake.nix")
        self.assertEqual(self.calls, [])


class CompareTests(CliCase):
    def setUp(self):
        super().setUp()
        self.base = evidence(host("alpha"), host("beta", "aarch64-linux"))

    def compare(self, base, candidate):
        paths = []
        for label, value in (("base", base), ("candidate", candidate)):
            path = self.dir / f"{label}.json"
            path.write_text(value if isinstance(value, str) else json.dumps(value))
            paths.append(path)
        return self.cli("compare", *paths)

    def assert_delta(self, candidate, added=(), retired=()):
        code, out, err = self.compare(self.base, candidate)
        self.assertEqual((code, err), (3 if added or retired else 0, ""))
        self.assertEqual(
            json.loads(out),
            {
                "equal": not (added or retired),
                "added": [triple(h) for h in added],
                "retired": [triple(h) for h in retired],
            },
        )

    def test_equal_ignores_paths_and_order(self):
        self.assert_delta(
            evidence(host("beta", "aarch64-linux", char="b"), host("alpha", char="c"))
        )

    def test_additions(self):
        mac = host("mac", "aarch64-darwin", DARWIN)
        self.assert_delta(evidence(*self.base["hosts"], mac), added=[mac])

    def test_retirements(self):
        self.assert_delta(evidence(host("alpha")), retired=[self.base["hosts"][1]])

    def test_platform_change_is_retirement_and_addition(self):
        moved = host("alpha", "aarch64-linux")
        self.assert_delta(
            evidence(moved, self.base["hosts"][1]),
            added=[moved],
            retired=[self.base["hosts"][0]],
        )

    def test_same_name_in_both_families_is_distinct(self):
        mac = host("alpha", "aarch64-darwin", DARWIN)
        self.assert_delta(evidence(*self.base["hosts"], mac), added=[mac])

    def test_candidate_drop_without_retirement_blocks(self):
        candidate = copy.deepcopy(self.base)
        candidate["hosts"].pop()
        self.assert_blocked(self.compare(self.base, candidate), "does not match enumerated")

    def test_empty_total_blocks_on_either_side(self):
        self.assert_blocked(self.compare(self.base, evidence()), "no hosts")
        self.assert_blocked(self.compare(evidence(), self.base), "no hosts")

    def test_duplicates_block(self):
        candidate = copy.deepcopy(self.base)
        candidate["hosts"].append(host("alpha", "aarch64-linux"))
        self.assert_blocked(self.compare(self.base, candidate), "duplicate")
        self.assert_blocked(self.compare(self.base, '{"schema":1,"schema":1}'), "duplicate")

    def test_missing_evidence_blocks(self):
        for key in self.base:
            with self.subTest(key=key):
                broken = {k: v for k, v in self.base.items() if k != key}
                self.assert_blocked(self.compare(self.base, broken), "fields")
        for family in (NIXOS, DARWIN):
            broken = copy.deepcopy(self.base)
            del broken["enumerated"][family]
            self.assert_blocked(self.compare(self.base, broken), "fields")
        for key in self.base["hosts"][0]:
            with self.subTest(host_key=key):
                broken = copy.deepcopy(self.base)
                del broken["hosts"][0][key]
                self.assert_blocked(self.compare(self.base, broken), "fields")
        self.assert_blocked(self.cli("compare", self.dir / "no", self.dir / "no"), "cannot read")

    def test_malformed_documents_block(self):
        for value in ("", "[]", "null", "{", '{"schema": NaN}'):
            with self.subTest(value=value):
                self.assert_blocked(self.compare(self.base, value), "error:")
        for key, value in (("schema", 2), ("schema", True), ("hosts", {}), ("enumerated", [])):
            with self.subTest(key=key, value=value):
                broken = {**self.base, key: value}
                self.assert_blocked(self.compare(self.base, broken), "error:")

    def test_invalid_host_fields_block(self):
        for field, values in {
            "family": ["packages", None, []],
            "name": ["", "a.b", "-a", "a b", "a\n", "a;id", '"a"', None, []],
            "platform": ["x86_64-darwin", "riscv64-linux", "aarch64-darwin", None, []],
            "selector": [f"{NIXOS}.beta.config.system.build.toplevel", "", None],
            "drvPath": [store("a"), "/tmp/x.drv", store("a", ".drv\n"), None],
            "outPath": [store("a", ".drv"), "/tmp/x", None],
        }.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    broken = copy.deepcopy(self.base)
                    broken["hosts"][0][field] = value
                    self.assert_blocked(self.compare(self.base, broken), field)
                    self.assert_blocked(self.compare(broken, self.base), field)

    def test_linux_platform_on_darwin_blocks(self):
        broken = evidence(host("mac", "aarch64-linux", DARWIN))
        self.assert_blocked(self.compare(self.base, broken), "platform")


if __name__ == "__main__":
    unittest.main()
