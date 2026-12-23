"""Run: python3 -B -m unittest discover -s tests/release

Every test is offline. Git runs for real, but only in temporary repositories whose origin is
a local bare repository. The GitHub API, Nix and the evidence verifier are replaced.
"""

import contextlib
import copy
import datetime
import io
import json
import os
import re
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/release"))
import deployment
import promote
import validate
from inventory import InventoryError
from test_prepare import FLAKE, NEW_REFS, NEW_REVS, OLD_REFS, OLD_REVS, make_lock
from test_validate import TempCase, upgrade

DIGEST = "d" * 64
ACKS = "alpha=held+drained beta=held+drained"
NIXOS, DARWIN = "nixosConfigurations", "darwinConfigurations"
WORKFLOWS = ROOT / ".github/workflows"


def new_flake(text=FLAKE):
    for alias, ref in OLD_REFS.items():
        text = text.replace(f'/{ref}"', f'/{NEW_REFS[alias]}"')
    return text


# Another value for every setting except enable and flake, which select the managed hosts.
DRIFT = {
    "allowReboot": True,
    "channel": "https://nixos.org/channels/nixos-unstable",
    "dates": "hourly",
    "fixedRandomDelay": False,
    "flags": ["--impure"],
    "operation": "boot",
    "persistent": False,
    "randomizedDelaySec": "0",
    "rebootWindow": {"lower": "01:00", "upper": "05:00"},
    "runGarbageCollection": True,
    "upgrade": True,
    "futureSetting": "x",  # One that nixpkgs may add and this guard does not know.
}


def fleet(release="26.05"):
    """What Nix reports: two managed Linux hosts, an unmanaged one and a Mac."""

    def host(platform, smoke=False, settings=None):
        return {
            "platform": platform,
            "releases": [release] * 3,
            "smoke": smoke,
            "upgrade": settings,
        }

    return {
        NIXOS: {
            "alpha": host("x86_64-linux", settings=upgrade("alpha")),
            "beta": host("aarch64-linux", True, upgrade("beta")),
            "lab": host("x86_64-linux"),
        },
        DARWIN: {"mac": host("aarch64-darwin")},
    }


class PromoteCase(TempCase):
    def setUp(self):
        super().setUp()
        self.origin, self.work = self.dir / "origin.git", self.dir / "work"
        self.git("init", "-q", "--bare", "-b", "main", str(self.origin), cwd=self.dir)
        self.git("init", "-q", "-b", "main", str(self.work), cwd=self.dir)
        self.git("remote", "add", "origin", str(self.origin))
        self.sources()
        self.write("hosts/alpha.nix", "{}\n")
        self.old = self.commit()
        self.git("push", "-q", "origin", "main", "main:refs/heads/deploy")

        self.fleets = {"work": fleet(), "deployed": fleet(), "candidate": fleet("26.11")}
        self.output, self.summary = self.dir / "output", self.dir / "summary"
        self.env = {
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_REPOSITORY_OWNER": "owner",
            "GITHUB_ACTOR": "github-actions[bot]",
            "GITHUB_TRIGGERING_ACTOR": "github-actions[bot]",
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_RUN_ID": "9",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_OUTPUT": str(self.output),
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "GH_TOKEN": "hunter2",
        }
        self.evaluated = []

    def git(self, *args, cwd=None):
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        command = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        result = subprocess.run(
            [*command, *args], cwd=cwd or self.work, env=env, check=True, capture_output=True
        )
        return result.stdout.decode().strip()

    def write(self, name, text):
        path = self.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def sources(self, flake=FLAKE, lock=None):
        self.write("flake.nix", flake)
        self.write("flake.lock", json.dumps(lock or make_lock(OLD_REFS, OLD_REVS)))

    def commit(self):
        # A unique message: equal commits made in the same second share one SHA.
        self.count = getattr(self, "count", 0) + 1
        self.git("add", ".")
        self.git("commit", "-q", "--allow-empty", "-m", f"commit {self.count}")
        return self.git("rev-parse", "HEAD")

    def push(self):
        commit = self.commit()
        self.git("push", "-q", "origin", "main")
        return commit

    def hold(self, commit):
        self.git("push", "-q", "origin", f"{commit}:refs/heads/{promote.HOLD}")

    def remote(self, name):
        output = self.git("for-each-ref", "--format=%(objectname)", f"refs/heads/{name}", cwd=self.origin)
        return output or None

    def refs(self):
        return self.remote("main"), self.remote("deploy")

    def as_owner(self, **changes):
        self.env.update(
            GITHUB_ACTOR="owner",
            GITHUB_TRIGGERING_ACTOR="owner",
            GITHUB_EVENT_NAME="workflow_dispatch",
            **changes,
        )

    def nix_eval(self, directory, family, function):
        self.evaluated.append(Path(directory).name)
        return copy.deepcopy(self.fleets[Path(directory).name][family])

    def api(self, path):
        raise AssertionError(f"unexpected API call {path}")

    def promote(self, *args):
        for path in (self.output, self.summary):
            path.unlink(missing_ok=True)
        out, err = io.StringIO(), io.StringIO()
        names = [*promote.RELEASE_INPUTS, "POLICY_COMMIT", "RETIRED_HOSTS", "EVIDENCE_DIGEST"]
        clean = {**dict.fromkeys(names, ""), **self.env}
        with (
            mock.patch.dict(os.environ, clean),
            mock.patch.object(deployment, "nix_eval", self.nix_eval),
            mock.patch.object(promote, "api", lambda path: self.api(path)),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = promote.main([str(arg) for arg in args])
        self.assertNotIn("hunter2", out.getvalue() + err.getvalue())
        lines = self.output.read_text().splitlines() if self.output.exists() else []
        return code, err.getvalue(), dict(line.split("=", 1) for line in lines)

    def assert_blocked(self, message, *args):
        code, err, outputs = self.promote(*args)
        self.assertEqual((code, outputs), (1, {}), err)
        self.assertIn(message, err)


class StartTests(PromoteCase):
    def start(self):
        return self.promote("start", "--git", self.work)

    def test_routine_events_resolve_the_remote_refs(self):
        head = self.push()
        for event in ("push", "workflow_dispatch", "schedule"):
            self.env["GITHUB_EVENT_NAME"] = event
            code, err, outputs = self.start()
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(outputs, {"mode": "routine", "main": head, "deploy": self.old})

    def test_other_branches_and_events_block(self):
        for change in (
            {"GITHUB_REF": "refs/heads/other"},
            {"GITHUB_REF": "refs/tags/main"},
            {"GITHUB_EVENT_NAME": "pull_request_target"},
        ):
            with self.subTest(change=change), mock.patch.dict(self.env, change):
                self.assert_blocked("only", "start", "--git", self.work)

    def test_moved_main_hold_or_missing_deploy_blocks(self):
        self.commit()
        self.assert_blocked("main: expected", "start", "--git", self.work)
        self.git("push", "-q", "origin", "main")
        self.hold(self.old)
        self.assert_blocked(f"{promote.HOLD}: expected absent", "start", "--git", self.work)
        self.git("push", "-q", "origin", f":refs/heads/{promote.HOLD}")
        self.assertEqual(self.start()[0], 0)
        self.git("update-ref", "-d", "refs/heads/deploy", cwd=self.origin)
        self.assert_blocked("deploy", "start", "--git", self.work)

    def test_unreadable_remote_is_not_an_absent_hold(self):
        self.origin.rename(self.dir / "gone")
        self.assert_blocked("ls-remote", "start", "--git", self.work)

    def test_refs_that_only_end_in_a_known_name_are_ignored(self):
        name = f"x/refs/heads/{promote.HOLD}"
        self.git("push", "-q", "origin", f"main:refs/heads/{name}")
        self.assertEqual(self.start()[0], 0)


class PlanTests(PromoteCase):
    def setUp(self):
        super().setUp()
        self.git("clone", "-q", str(self.origin), str(self.dir / "deployed"), cwd=self.dir)

    def plan(self):
        return self.promote(*self.args())

    def args(self):
        deployed = self.dir / "deployed"
        return "plan", "--git", self.work, "--deployed", deployed, "--deploy", self.old

    def assert_owner_only(self, message):
        """The change blocks by itself and passes only for the owner's exact commit."""
        head = self.push()
        self.assert_blocked(message, *self.args())
        original = dict(self.env)
        for change in (
            {"GITHUB_ACTOR": "other"},
            {"GITHUB_TRIGGERING_ACTOR": "other"},
            {"GITHUB_EVENT_NAME": "push"},
            {"POLICY_COMMIT": self.old},
            {"POLICY_COMMIT": head[:12]},
        ):
            with self.subTest(change=change):
                self.as_owner(POLICY_COMMIT=head)
                self.env.update(change)
                self.assertEqual(self.plan()[0], 1)
        self.as_owner(POLICY_COMMIT=head)
        code, err, _ = self.plan()
        self.assertEqual((code, err), (0, ""))
        self.assertIn(message, self.summary.read_text())
        self.env = original

    def test_matrix_has_only_the_managed_linux_hosts(self):
        self.write("hosts/alpha.nix", "{ }\n")
        self.push()
        code, err, outputs = self.plan()
        self.assertEqual((code, err), (0, ""))
        alpha = {"host": "alpha", "runner": "ubuntu-24.04", "smoke": False}
        beta = {"host": "beta", "runner": "ubuntu-24.04-arm", "smoke": True}
        self.assertEqual(json.loads(outputs["matrix"]), [alpha, beta])
        self.assertEqual(json.loads(outputs["smoke_matrix"]), [beta])
        self.assertEqual(set(self.evaluated), {"work", "deployed"})

    def test_same_line_updates_stay_automatic(self):
        def nixpkgs(lock):
            lock["nodes"]["nixpkgs_2"]["locked"]["rev"] = "e" * 40
            lock["nodes"]["nixpkgs-unstable"]["locked"]["rev"] = "f" * 40

        def hermes(lock):
            node = lock["nodes"]["hermes-agent"]
            node["original"]["ref"] = "v1.2.0"
            node["locked"]["rev"] = "e" * 40
            lock["nodes"]["nixpkgs"]["locked"]["rev"] = "f" * 40

        for change, flake in ((nixpkgs, FLAKE), (hermes, FLAKE.replace("v1.0.8", "v1.2.0"))):
            for committed in (False, True):  # An updater plans its uncommitted pins.
                with self.subTest(change=change.__name__, committed=committed):
                    lock = make_lock(OLD_REFS, OLD_REVS)
                    change(lock)
                    self.sources(flake, lock)
                    if committed:
                        self.push()
                    code, err, _ = self.plan()
                    self.assertEqual((code, err), (0, ""))

    def test_release_change_always_blocks(self):
        self.sources(new_flake(), make_lock(NEW_REFS, NEW_REVS))
        self.assert_blocked("release", *self.args())  # Uncommitted, as in an updater.
        self.push()
        self.assert_blocked("release", *self.args())
        self.write("hosts/linux-oci-nixos/agy.json", "{}\n")  # A later tool update.
        head = self.push()
        self.assert_blocked("release", *self.args())
        self.as_owner(POLICY_COMMIT=head)
        self.assert_blocked("release", *self.args())
        self.assertEqual(self.evaluated, [])

    def test_reverted_release_in_the_history_is_owner_only(self):
        self.sources(new_flake(), make_lock(NEW_REFS, NEW_REVS))
        self.push()
        self.sources()
        self.assert_owner_only("26.11")

    def test_merged_side_branch_is_part_of_the_history(self):
        self.git("checkout", "-q", "-b", "side")
        self.sources(new_flake(), make_lock(NEW_REFS, NEW_REVS))
        self.commit()
        self.sources()
        self.commit()
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m", "merge", "side")
        self.assert_owner_only("26.11")

    def test_policy_and_wiring_changes_are_owner_only(self):
        names = (".github/workflows/x.yml", "scripts/release/x.py", "lib/x.nix", "outputs/x.nix")
        for name in names:
            with self.subTest(name=name):
                self.write(name, "x\n")
                self.assert_owner_only(name)
                (self.work / name).unlink()

    def test_flake_and_lock_structure_is_owner_only(self):
        def follows(nodes):
            nodes["nix-darwin"]["inputs"]["nixpkgs"] = ["nixpkgs-unstable"]

        def escape(nodes):
            nodes["hermes-agent"]["inputs"]["nixpkgs"] = ["nixpkgs"]
            del nodes["nixpkgs"]

        def retarget(nodes):
            for part in ("original", "locked"):
                nodes["nixpkgs-unstable"][part]["owner"] = "fork"

        for change in (follows, escape, retarget):
            with self.subTest(change=change.__name__):
                lock = make_lock(OLD_REFS, OLD_REVS)
                change(lock["nodes"])
                self.sources(lock=lock)
                self.assert_owner_only("flake.lock")
        self.sources(FLAKE.replace("import ./outputs", "import ./other"))
        self.assert_owner_only("flake.nix")

    def test_unknown_or_contradictory_sources_always_block(self):
        def edit(alias, part, key, value):
            lock = make_lock(OLD_REFS, OLD_REVS)
            lock["nodes"][alias][part][key] = value
            return lock

        cases = (
            (FLAKE, edit("nixpkgs-unstable", "locked", "owner", "fork")),
            (FLAKE, edit("nixpkgs_2", "locked", "type", "path")),
            (FLAKE, edit("nixpkgs_2", "original", "ref", "nixpkgs-26.11")),
            (FLAKE, edit("hermes-agent", "original", "ref", "v9.9.9")),
            (FLAKE, make_lock(NEW_REFS, NEW_REVS)),
            (FLAKE.replace("release-26.05", "release-26.11"), None),
            (FLAKE.replace("github:NixOS/nixpkgs/nixpkgs-26.05-darwin", "path:/x"), None),
        )
        for index, (flake, lock) in enumerate(cases):
            with self.subTest(index=index):
                self.sources(flake, lock)
                self.as_owner(POLICY_COMMIT=self.push())
                self.assert_blocked("flake", *self.args())
                self.assertEqual(self.evaluated, [])

    def test_evaluated_release_must_agree_with_the_pins(self):
        for side in ("work", "deployed"):
            for family, name in ((NIXOS, "lab"), (DARWIN, "mac")):
                for index in range(3):
                    with self.subTest(side=side, name=name, index=index):
                        self.fleets[side] = fleet()
                        self.fleets[side][family][name]["releases"][index] = "26.11"
                        self.assert_blocked("release", *self.args())
            self.fleets[side] = fleet()

    def test_lost_host_needs_its_exact_retirement(self):
        self.fleets["work"][NIXOS]["alpha"]["upgrade"] = None
        self.assert_blocked("alpha", *self.args())
        head = self.push()
        for retired in ("", "beta", "alpha beta"):
            self.as_owner(POLICY_COMMIT=head, RETIRED_HOSTS=retired)
            self.assert_blocked("alpha", *self.args())
        self.env.update(POLICY_COMMIT="", RETIRED_HOSTS="alpha")
        self.assert_blocked("alpha", *self.args())
        self.env["POLICY_COMMIT"] = head
        self.assertEqual(self.plan()[0], 0)
        self.fleets["work"] = fleet()
        self.assert_blocked("retired", *self.args())

    def test_deployment_setting_changes_are_owner_only(self):
        def host(name="alpha"):
            return self.fleets["work"][NIXOS][name]

        def added():
            host("lab")["upgrade"] = upgrade("lab")

        def override():
            host()["upgrade"]["flags"].append("--override-input nixpkgs path:/x")

        def unheld():
            host()["upgrade"]["held"] = False

        def reboot():
            host()["upgrade"]["allowReboot"] = True

        def smoke():
            host("beta")["smoke"] = False

        for change, message in (
            (added, "lab: newly upgrades"),
            (override, "alpha: the autoUpgrade settings"),
            (unheld, "alpha: no longer honours"),
            (reboot, "alpha: the autoUpgrade settings"),
            (smoke, "beta: dropped"),
        ):
            with self.subTest(change=change.__name__):
                self.fleets["work"] = fleet()
                change()
                self.assert_owner_only(message)

    def test_every_upgrade_setting_is_owner_only(self):
        self.assertEqual({*DRIFT, "enable", "flake", "held"}, {*upgrade("x"), "futureSetting"})
        for key, value in DRIFT.items():
            with self.subTest(key=key):
                self.fleets["work"] = fleet()
                self.fleets["work"][NIXOS]["alpha"]["upgrade"][key] = value
                self.assert_owner_only(f"alpha: the autoUpgrade settings changed: {key}")

    def test_removed_unknown_setting_is_owner_only(self):
        self.fleets["deployed"][NIXOS]["alpha"]["upgrade"]["futureSetting"] = None
        self.assert_owner_only("alpha: the autoUpgrade settings changed: futureSetting")

    def test_missing_known_setting_always_blocks(self):
        for key in upgrade("alpha"):
            for side in ("work", "deployed"):
                with self.subTest(key=key, side=side):
                    self.fleets.update(work=fleet(), deployed=fleet())
                    del self.fleets[side][NIXOS]["alpha"]["upgrade"][key]
                    self.assert_blocked(key, *self.args())

    def test_first_hold_rollout_is_not_a_setting_change(self):
        for host in ("alpha", "beta"):
            self.fleets["deployed"][NIXOS][host]["upgrade"]["held"] = False
        self.assertEqual(self.plan()[0], 0)

    def test_unknown_upgrade_source_and_malformed_metadata_block(self):
        def flake(value):
            return lambda host: host["upgrade"].update(flake=value)

        for change in (
            flake("github:owner/repo/deploy#beta"),
            flake("github:owner/repo#alpha"),
            flake("github:owner/repo/release#alpha"),
            flake(None),
            lambda host: host.update(platform="riscv64-linux"),
            lambda host: host.update(smoke="yes"),
            lambda host: host.update(releases=[]),
            lambda host: host.pop("smoke"),
            lambda host: host["upgrade"].pop("held"),
            lambda host: host["upgrade"].update(enable=False),
            lambda host: host.update(upgrade=[]),
        ):
            self.fleets["work"] = fleet()
            change(self.fleets["work"][NIXOS]["alpha"])
            self.assertEqual(self.plan()[0], 1)
        self.fleets["work"] = {NIXOS: {}, DARWIN: {}}
        self.assertEqual(self.plan()[0], 1)

    def test_unrelated_or_wrong_deploy_commit_blocks(self):
        other = self.git("commit-tree", "-m", "other", f"{self.old}^{{tree}}")
        self.git("fetch", "-q", str(self.work), other, cwd=self.dir / "deployed")
        self.git("checkout", "-q", other, cwd=self.dir / "deployed")
        args = list(self.args())
        self.assert_blocked("expected", *args)
        self.assert_blocked("merge-base", *args[:-1], other)

    def test_nix_expressions_read_the_real_options(self):
        text = "\n".join(deployment.EXPRESSIONS.values())
        for option in (
            "system.nixos.release",
            "system.darwinRelease",
            "home.version.release",
            "trivial.release",
            "hermes-agent",
            f'"{deployment.CONDITION}"',
            "if cfg.system.autoUpgrade.enable then cfg.system.autoUpgrade // {",
        ):
            self.assertIn(option, text)
        # A list of names here would silently omit any other setting.
        self.assertNotIn("inherit (cfg.system.autoUpgrade)", text)

    def test_deployment_command_prints_every_evaluated_host(self):
        for release, code in (("26.05", 0), ("26.11", 1)):
            out, err = io.StringIO(), io.StringIO()
            with (
                self.subTest(release=release),
                mock.patch.object(deployment, "nix_eval", self.nix_eval),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                self.assertEqual(deployment.main([str(self.work), release]), code)
            if code:
                self.assertEqual(out.getvalue(), "")
                self.assertIn("evaluated release", err.getvalue())
            else:
                hosts = json.loads(out.getvalue())
                self.assertEqual(set(deployment.managed(hosts, "owner/repo")), {"alpha", "beta"})
                self.assertIn(f"{NIXOS}.lab", hosts)
                with self.assertRaisesRegex(InventoryError, "upgrades from"):
                    deployment.managed(hosts, "fork/repo")


class RepositoryTests(unittest.TestCase):
    def test_this_repository_has_recognized_sources(self):
        files = [(ROOT / name).read_bytes() for name in ("flake.nix", "flake.lock")]
        source = promote.parse_source(*files)
        self.assertEqual(promote.source_changes(source, source), [])
        self.assertLessEqual(set(promote.TOOLS), set(source.tree["inputs"]))
        # The tools follow only what flake.nix makes them follow.
        shapes = promote.shape(source.tree)
        follows = {alias: shapes[alias]["inputs"] for alias in promote.TOOLS}
        unstable = [(("nixpkgs",), ["nixpkgs-unstable"])]
        expected = {"claude-code": unstable, "codex-cli-nix": unstable, "hermes-agent": []}
        self.assertEqual(follows, expected)


class PublishTests(PromoteCase):
    def setUp(self):
        super().setUp()
        self.new = self.push()
        self.args = ("--git", self.work, "--main", self.new, "--deploy", self.old)

    def test_fast_forwards_deploy_only(self):
        self.assertEqual(self.promote("publish", *self.args)[:2], (0, ""))
        self.assertEqual(self.refs(), (self.new, self.new))

    def test_already_deployed_commit_is_a_noop(self):
        args = ("--git", self.work, "--main", self.new, "--deploy", self.new)
        self.git("push", "-q", "origin", "main:deploy")
        self.assertEqual(self.promote("publish", *args)[0], 0)

    def test_hold_or_drift_stops_every_writer(self):
        def held():
            self.hold(self.old)

        def main():
            self.push()

        def deploy():
            self.git("push", "-q", "origin", f"{self.new}:refs/heads/deploy")

        for change in (held, main, deploy):
            change()
            before = self.refs()
            for command in ("recheck", "publish"):
                with self.subTest(change=change.__name__, command=command):
                    self.assert_blocked("expected", command, *self.args)
            self.assertEqual(self.refs(), before)

    def test_diverged_deploy_is_never_forced(self):
        other = self.git("commit-tree", "-p", self.old, "-m", "x", f"{self.old}^{{tree}}")
        self.git("push", "-q", "origin", f"{other}:refs/heads/deploy")
        args = ("--git", self.work, "--main", self.new, "--deploy", other)
        self.assert_blocked("merge-base", "publish", *args)
        with self.assertRaisesRegex(InventoryError, "push failed"):
            promote.push(self.work, self.new, "deploy")
        self.assertEqual(self.refs(), (self.new, other))

    def test_token_travels_only_in_the_environment(self):
        done = subprocess.CompletedProcess([], 0, b"", b"")
        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "hunter2"}),
            mock.patch.object(promote.subprocess, "run", return_value=done) as run,
        ):
            promote.network(self.work, "ls-remote", "origin")
        env = run.call_args.kwargs["env"]
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("hunter2", str(run.call_args.args))
        # The empty value drops a credential that checkout may have persisted.
        self.assertEqual((env["GIT_CONFIG_COUNT"], env["GIT_CONFIG_VALUE_0"]), ("2", ""))
        self.assertTrue(env["GIT_CONFIG_VALUE_1"].startswith("AUTHORIZATION: basic "))


class PullTests(PromoteCase):
    def setUp(self):
        super().setUp()
        self.lock = self.dir / "flake.lock"
        self.lock.write_text("updated")
        self.head = self.update({"flake.lock": "updated"})

    def update(self, files):
        self.git("checkout", "-q", "-B", "update", "main")
        for name, text in files.items():
            self.write(name, text)
        commit = self.commit()
        self.git("push", "-q", "-f", "origin", f"HEAD:refs/heads/{promote.UPDATE_BRANCH}")
        self.git("checkout", "-q", "main")
        self.pull = {
            "state": "open",
            "head": {
                "sha": commit,
                "ref": promote.UPDATE_BRANCH,
                "repo": {"full_name": "owner/repo"},
            },
            "base": {"ref": "main"},
        }
        return commit

    def api(self, path):
        self.assertEqual(path, "repos/owner/repo/pulls/5")
        return self.pull

    def args(self, head=None):
        refs = ("--git", self.work, "--main", self.old, "--deploy", self.old)
        return "check-pull", *refs, "--pull", "5", "--head", head or self.head, "--lock", self.lock

    def test_exact_update_is_accepted(self):
        self.assertEqual(self.promote(*self.args())[:2], (0, ""))

    def test_head_drift_blocks(self):
        self.update({"flake.lock": "other"})
        self.assertEqual(self.promote(*self.args())[0], 1)
        self.pull["head"]["sha"] = self.head  # A stale record does not hide the branch.
        self.assert_blocked(promote.UPDATE_BRANCH, *self.args())

    def test_other_content_blocks(self):
        for files in (
            {"flake.lock": "other"},
            {"flake.lock": "updated", "extra": "x"},
        ):
            with self.subTest(files=files):
                self.assert_blocked("pull request", *self.args(self.update(files)))

    def test_record_must_match(self):
        for change in ({"state": "closed"}, {"base": {"ref": "other"}}):
            original, self.pull = self.pull, {**self.pull, **change}
            self.assert_blocked("pull request", *self.args())
            self.pull = original
        self.pull["head"]["repo"]["full_name"] = "fork/repo"
        self.assert_blocked("pull request", *self.args())

    def test_moved_base_and_hold_block(self):
        self.hold(self.old)
        self.assert_blocked(promote.HOLD, *self.args())
        self.git("push", "-q", "origin", f":refs/heads/{promote.HOLD}")
        self.push()
        self.assert_blocked("main: expected", *self.args())


class ReleaseCase(PromoteCase):
    BRANCH = "release/26.11"

    def setUp(self):
        super().setUp()
        self.candidate = self.make_candidate()
        self.hold(self.old)
        self.as_owner(
            RELEASE_RUN_ID="5",
            RELEASE_CANDIDATE=self.candidate,
            RELEASE_BRANCH=self.BRANCH,
            RELEASE_ACKNOWLEDGMENTS=ACKS,
        )
        self.verified, self.digests = [], []
        module = types.SimpleNamespace(verify=self.verify)
        patch = mock.patch.dict(sys.modules, evidence=module)
        patch.start()
        self.addCleanup(patch.stop)
        created = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)
        self.run_record = {
            "id": 9,
            "run_attempt": 1,
            "head_sha": self.old,
            "head_branch": "main",
            "event": "workflow_dispatch",
            "path": promote.WORKFLOW + "@refs/heads/main",
            "actor": {"login": "owner"},
            "created_at": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        self.environment = {
            "protection_rules": [
                {"type": "branch_policy"},
                {
                    "type": "required_reviewers",
                    "reviewers": [{"type": "User", "reviewer": {"login": "owner"}}],
                },
            ],
            "can_admins_bypass": False,
            "deployment_branch_policy": {
                "protected_branches": False,
                "custom_branch_policies": True,
            },
        }
        self.policies = [{"name": "main", "type": "branch"}]
        self.approvals = [self.review()]
        self.on_api = lambda path: None

    def make_candidate(self, flake=None, refs=NEW_REFS, files=(), commits=1):
        self.git("checkout", "-q", "-B", "candidate", self.old)
        self.sources(flake or new_flake(), make_lock(refs, NEW_REVS))
        for name, text in dict(files).items():
            self.write(name, text)
        for _ in range(commits):
            commit = self.commit()
        self.git("push", "-q", "-f", "origin", f"HEAD:refs/heads/{self.BRANCH}")
        self.git("checkout", "-q", "main")
        return commit

    def review(self, state="approved", login="owner", name=promote.ENVIRONMENT):
        return {"state": state, "user": {"login": login}, "environments": [{"name": name}]}

    def verify(self, *args):
        self.verified.append(args)
        digest = self.digests.pop(0) if self.digests else DIGEST
        if isinstance(digest, Exception):
            raise digest
        return digest

    def api(self, path):
        self.on_api(path)
        environment = f"repos/owner/repo/environments/{promote.ENVIRONMENT}"
        return {
            "repos/owner/repo/actions/runs/9": self.run_record,
            "repos/owner/repo/actions/runs/9/approvals": self.approvals,
            environment: self.environment,
            f"{environment}/deployment-branch-policies": {"branch_policies": self.policies},
        }[path]


class ReleaseStartTests(ReleaseCase):
    ARGS = ("start", "--git")

    def assert_rejected(self, message=""):
        self.assert_blocked(message, *self.ARGS, self.work)

    def test_exact_request_is_verified_before_approval(self):
        code, err, outputs = self.promote(*self.ARGS, self.work)
        self.assertEqual((code, err), (0, ""))
        expires = outputs.pop("expires")
        self.assertGreater(datetime.datetime.fromisoformat(expires), promote.utcnow())
        expected = {"mode": "release", "main": self.old, "deploy": self.old, "digest": DIGEST}
        self.assertEqual(outputs, expected)
        call = ("owner/repo", 5, self.old, self.candidate, self.old, self.work)
        self.assertEqual(self.verified, [(*call, ["alpha", "beta"])])

    def test_partial_or_malformed_request_blocks(self):
        for change in (
            {"RELEASE_RUN_ID": ""},
            {"RELEASE_RUN_ID": "latest"},
            {"RELEASE_CANDIDATE": self.candidate[:12]},
            {"RELEASE_CANDIDATE": self.BRANCH},
            {"RELEASE_BRANCH": "main"},
            {"RELEASE_BRANCH": promote.HOLD},
            {"RELEASE_BRANCH": "release/*"},
            {"RELEASE_BRANCH": "a..b"},
            {"RELEASE_ACKNOWLEDGMENTS": ""},
            {"RELEASE_ACKNOWLEDGMENTS": "alpha beta"},
            {"RELEASE_ACKNOWLEDGMENTS": "alpha=held"},
            {"RELEASE_ACKNOWLEDGMENTS": f"{ACKS} alpha=held+drained"},
            {"POLICY_COMMIT": self.old},
            {"RETIRED_HOSTS": "alpha"},
        ):
            with self.subTest(change=change), mock.patch.dict(self.env, change):
                self.assert_rejected()
        self.assertEqual(self.verified, [])

    def test_only_the_owners_first_attempt_is_accepted(self):
        for change in (
            {"GITHUB_EVENT_NAME": "push"},
            {"GITHUB_ACTOR": "github-actions[bot]"},
            {"GITHUB_TRIGGERING_ACTOR": "other"},
            {"GITHUB_RUN_ATTEMPT": "2"},
        ):
            with self.subTest(change=change), mock.patch.dict(self.env, change):
                self.assert_rejected()

    def test_run_record_must_match_and_be_fresh(self):
        for change in (
            {"run_attempt": 2},
            {"head_sha": self.candidate},
            {"head_branch": "other"},
            {"event": "push"},
            {"path": ".github/workflows/other.yml"},
            {"actor": {"login": "other"}},
            {"created_at": "2020-01-01T00:00:00Z"},
        ):
            with self.subTest(change=change), mock.patch.dict(self.run_record, change):
                self.assert_rejected("run")

    def test_refs_must_be_exact_and_held(self):
        self.git("push", "-q", "origin", f":refs/heads/{promote.HOLD}")
        self.assert_rejected(f"{promote.HOLD}: expected {self.old}, found absent")
        self.hold(self.candidate)
        self.assert_rejected(promote.HOLD)
        self.git("push", "-q", "-f", "origin", f"{self.old}:refs/heads/{promote.HOLD}")
        self.make_candidate()  # The branch no longer ends at the requested commit.
        self.assert_rejected(self.BRANCH)

    def test_base_must_equal_deploy(self):
        self.run_record["head_sha"] = head = self.push()
        self.git("push", "-q", "origin", f"{head}:refs/heads/{promote.HOLD}")
        self.assert_rejected("deploy: expected")

    def test_candidate_must_be_one_clean_step(self):
        extra = new_flake().replace("import ./outputs", "import ./other")
        skipped = FLAKE.replace("26.05-darwin", "27.05").replace("26.05", "27.05")
        later = {alias: ref.replace("26.11", "27.05") for alias, ref in NEW_REFS.items()}
        for name, message, options in (
            ("two commits", "single commit", {"commits": 2}),
            ("unchanged", "release 26.11", {"flake": FLAKE, "refs": OLD_REFS}),
            ("wiring", "beyond the release pins", {"flake": extra}),
            ("skipped", "release 26.11", {"flake": skipped, "refs": later}),
            ("workflow", "cannot change", {"files": {".github/workflows/x.yml": "x"}}),
            ("script", "cannot change", {"files": {"scripts/x": "x"}}),
        ):
            with self.subTest(name=name):
                self.env["RELEASE_CANDIDATE"] = self.make_candidate(**options)
                self.assert_rejected(message)
                for path in options.get("files", ()):
                    (self.work / path).unlink(missing_ok=True)
        self.assertEqual(self.verified, [])

    def test_evidence_failure_blocks(self):
        for failure in (InventoryError("expired"), "", "D" * 64, None):
            with self.subTest(failure=failure):
                self.digests = [failure]
                self.assert_rejected()
        with mock.patch.dict(sys.modules, evidence=None):  # Not installed.
            self.assert_rejected("evidence")

    def test_unprotected_environment_blocks(self):
        reviewer = {"type": "User", "reviewer": {"login": "other"}}
        rule = {"type": "required_reviewers", "reviewers": [reviewer]}
        for change in (
            {"protection_rules": []},
            {"protection_rules": [rule]},
            {"protection_rules": [*self.environment["protection_rules"], rule]},
            {"can_admins_bypass": True},
            {"deployment_branch_policy": None},
        ):
            with self.subTest(change=change), mock.patch.dict(self.environment, change):
                self.assert_rejected("environment")
        for policies in ([], [{"name": "*"}], [{"name": "main"}, {"name": "x"}]):
            self.policies = policies
            self.assert_rejected("environment")
        self.api = mock.Mock(side_effect=OSError("HTTP Error 404"))
        self.assert_rejected("404")


class ReleasePlanTests(ReleaseCase):
    def setUp(self):
        super().setUp()
        self.git("worktree", "add", "-q", str(self.dir / "candidate"), self.candidate)
        self.env.update(EVIDENCE_DIGEST=DIGEST, EXPIRES="2026-12-23T00:00:00+00:00")

    ARGS = ("release-plan", "--git")

    def args(self):
        return *self.ARGS, self.work, "--candidate", self.dir / "candidate"

    def test_summary_shows_the_owner_the_exact_transition(self):
        self.assertEqual(self.promote(*self.args())[:2], (0, ""))
        text = self.summary.read_text()
        expected = (self.old, self.candidate, DIGEST, "26.05", "26.11", "alpha", "beta")
        for value in (*expected, "runs/5", "runs/9", "2026-12-23", "flake.lock"):
            self.assertIn(value, text)
        self.assertNotIn("lab", text)

    def test_every_managed_host_must_be_acknowledged(self):
        for acks in ("alpha=held+drained", f"{ACKS} lab=held+drained"):
            with self.subTest(acks=acks):
                self.env["RELEASE_ACKNOWLEDGMENTS"] = acks
                self.assert_blocked("acknowledg", *self.args())

    def test_hold_must_exist_before_and_after(self):
        for side in ("work", "candidate"):
            self.fleets["work"], self.fleets["candidate"] = fleet(), fleet("26.11")
            self.fleets[side][NIXOS]["alpha"]["upgrade"]["held"] = False
            self.assert_blocked("alpha", *self.args())

    def test_fleet_changes_block(self):
        def lost(hosts):
            hosts["alpha"]["upgrade"] = None

        def added(hosts):
            hosts["lab"]["upgrade"] = upgrade("lab")

        def smoke(hosts):
            hosts["beta"]["smoke"] = False

        def flags(hosts):
            hosts["alpha"]["upgrade"]["flags"].append("--impure")

        def release(hosts):
            hosts["lab"]["releases"][1] = "26.05"

        for change in (lost, added, smoke, flags, release):
            with self.subTest(change=change.__name__):
                self.fleets["candidate"] = fleet("26.11")
                change(self.fleets["candidate"][NIXOS])
                self.assertEqual(self.promote(*self.args())[0], 1)

    def test_every_upgrade_setting_change_blocks(self):
        for key, value in DRIFT.items():
            with self.subTest(key=key):
                self.fleets["candidate"] = fleet("26.11")
                self.fleets["candidate"][NIXOS]["alpha"]["upgrade"][key] = value
                message = f"alpha: the autoUpgrade settings changed: {key}"
                self.assert_blocked(message, *self.args())

    def test_wrong_candidate_checkout_blocks(self):
        self.git("checkout", "-q", self.old, cwd=self.dir / "candidate")
        self.assert_blocked("expected", *self.args())


class ReleaseTests(ReleaseCase):
    def setUp(self):
        super().setUp()
        self.env["EVIDENCE_DIGEST"] = DIGEST
        self.nix_eval = mock.Mock(side_effect=AssertionError("Nix in the write job"))

    def release(self):
        return self.promote("release", "--git", self.work)

    def assert_unchanged(self, message, refs=None):
        refs = refs or (self.old, self.old)
        self.assert_blocked(message, "release", "--git", self.work)
        self.assertEqual(self.refs(), refs)

    def test_moves_both_refs_to_the_exact_candidate(self):
        self.assertEqual(self.release()[:2], (0, ""))
        self.assertEqual(self.refs(), (self.candidate, self.candidate))
        # Compared with the evidence here as well, without evaluating anything.
        self.assertEqual([call[-1] for call in self.verified], [["alpha", "beta"]])
        self.assertEqual(self.remote(promote.HOLD), self.old)
        self.assertIn(self.candidate, self.summary.read_text())
        self.assert_unchanged("expected", (self.candidate, self.candidate))  # A replay.

    def test_missing_foreign_or_rejected_review_blocks(self):
        for reviews in (
            [],  # A missing environment is created unprotected and needs no review.
            [self.review(login="other")],
            [self.review(name="other")],
            [self.review(state="rejected")],
            [self.review(state="pending")],
            [self.review(), self.review(state="rejected")],
            [self.review(), self.review(login="other")],
            {},
        ):
            with self.subTest(reviews=reviews):
                self.approvals = reviews
                self.assert_unchanged("approv")

    def test_second_attempt_and_stale_run_block(self):
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.assert_unchanged("attempt")
        self.env["GITHUB_RUN_ATTEMPT"] = "1"
        self.run_record["created_at"] = "2020-01-01T00:00:00Z"
        self.assert_unchanged("run")

    def test_changed_or_expired_evidence_blocks(self):
        self.digests = ["e" * 64]
        self.assert_unchanged("digest")
        self.digests = [InventoryError("expired")]
        self.assert_unchanged("expired")
        self.env["EVIDENCE_DIGEST"] = ""
        self.assert_unchanged("digest")

    def test_refs_are_read_again_after_the_evidence(self):
        def verify(*args):
            self.git("push", "-q", "origin", f":refs/heads/{promote.HOLD}")
            return DIGEST

        with mock.patch.dict(sys.modules, evidence=types.SimpleNamespace(verify=verify)):
            self.assert_unchanged(promote.HOLD)

    def race(self, action):
        """Run action between the last ref check and the push."""
        network, done = promote.network, []

        def racing(directory, *args):
            if args[0] == "push" and not done:
                done.append(action())
            return network(directory, *args)

        return mock.patch.object(promote, "network", racing)

    def test_competing_write_to_either_branch_leaves_both(self):
        for branch in ("main", "deploy"):
            with self.subTest(branch=branch):
                tree = f"{self.old}^{{tree}}"
                other = self.git("commit-tree", "-p", self.old, "-m", branch, tree)
                refs = tuple(other if name == branch else self.old for name in ("main", "deploy"))
                target = f"{other}:refs/heads/{branch}"
                with self.race(lambda t=target: self.git("push", "-q", "origin", t)):
                    self.assert_unchanged("push failed", refs)
                self.git("push", "-q", "-f", "origin", f"{self.old}:refs/heads/{branch}")

    def test_server_rejection_of_one_branch_leaves_both(self):
        hook = self.origin / "hooks/update"
        hook.parent.mkdir(exist_ok=True)
        for branch in ("main", "deploy"):
            with self.subTest(branch=branch):
                hook.write_text(f'#!/bin/sh\n[ "$1" != refs/heads/{branch} ]\n')
                hook.chmod(0o755)
                self.assert_unchanged("push failed")

    def test_server_without_atomic_support_is_not_written(self):
        self.git("config", "receive.advertiseAtomic", "false", cwd=self.origin)
        self.assert_unchanged("push failed")

    def test_interrupted_client_reports_the_actual_refs(self):
        network = promote.network

        def interrupted(directory, *args):
            result = network(directory, *args)
            if args[0] == "push":
                raise subprocess.TimeoutExpired("git", 1)
            return result

        with mock.patch.object(promote, "network", interrupted):
            code, err, _ = self.release()
        self.assertEqual(code, 1)
        self.assertIn(self.candidate, err)
        self.assertEqual(self.refs(), (self.candidate, self.candidate))

    def test_unexpected_readback_blocks(self):
        with mock.patch.object(promote, "network", self.lost_push(promote.network)):
            self.assert_unchanged("after the push")

    def lost_push(self, network):
        return lambda directory, *args: b"" if args[0] == "push" else network(directory, *args)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        names = ("promote-deploy", "update-nixpkgs", "update-oci-tools")
        self.texts = {name: (WORKFLOWS / f"{name}.yml").read_text() for name in names}

    def jobs(self, name):
        text = self.texts[name].split("\njobs:\n")[1]
        parts = re.split(r"^  ([\w-]+):\n", text, flags=re.M)[1:]
        return dict(zip(parts[::2], parts[1::2]))

    def test_actions_are_pinned_and_shell_never_interpolates(self):
        for name, text in self.texts.items():
            with self.subTest(name=name):
                pins = re.findall(r"uses: \S+@[0-9a-f]{40} # v", text)
                self.assertEqual(len(pins), text.count("uses:"))
                for block in re.findall(r"^( +)run: (.*(?:\n\1  .*|\n)*)", text, re.M):
                    self.assertNotIn("${{", block[1])

    def test_no_static_roster(self):
        for name, text in self.texts.items():
            with self.subTest(name=name):
                self.assertNotRegex(text, r"host: |matrix\.host ==|nixosConfigurations\.[a-z]")
                expected = "include: ${{ fromJSON(needs."
                includes = re.findall(r"include:.*", text)
                self.assertEqual([i.startswith(expected) for i in includes], [True])

    def test_every_write_is_rechecked_in_its_own_or_the_previous_step(self):
        for name, text in self.texts.items():
            steps = re.split(r"^      - name: ", text, flags=re.M)
            for index, step in enumerate(steps):
                if not re.search(r"cachix push|git push|gh pr merge|create-pull-request@", step):
                    continue
                with self.subTest(name=name, step=step.splitlines()[0]):
                    guards = steps[index - 1] + step
                    self.assertRegex(guards, r"promote\.py (recheck|check-pull)")

    def test_only_terminal_jobs_can_write(self):
        writers = {
            "promote-deploy": {"promote", "release"},
            "update-nixpkgs": {"pull-request"},
            "update-oci-tools": {"publish"},
        }
        for name, expected in writers.items():
            header = self.texts[name].split("\njobs:\n")[0]
            self.assertNotRegex(header, r":\s*write")
            jobs = self.jobs(name)
            self.assertEqual({j for j, t in jobs.items() if ": write" in t}, expected)
            for job in expected:
                for word in ("nix-installer-action", "nix build", "secrets.CACHIX"):
                    self.assertNotIn(word, jobs[job])

    def test_release_job_is_gated_and_separate(self):
        jobs = self.jobs("promote-deploy")
        release = jobs["release"]
        self.assertIn(f"environment: {promote.ENVIRONMENT}\n", release)
        self.assertIn("if: needs.guard.outputs.mode == 'release'", release)
        self.assertIn("ref: ${{ github.sha }}", release)
        self.assertNotIn("CACHIX", release)
        self.assertEqual(self.texts["promote-deploy"].count("environment:"), 1)
        for job in ("check", "build", "promote"):
            self.assertIn("if: needs.guard.outputs.mode == 'routine'", jobs[job])
        self.assertIn("if: github.ref == 'refs/heads/main'", jobs["guard"])
        for text in self.texts.values():
            self.assertNotRegex(text, r"--force|push -f|\+HEAD")

    def test_original_checks_remain(self):
        for name, text in self.texts.items():
            with self.subTest(name=name):
                check = "run: nix flake check --no-update-lock-file --print-build-logs\n"
                self.assertIn(check, text)
                self.assertIn("config.system.build.toplevel", text)
                self.assertIn("if: matrix.smoke", text)
        for name in ("update-nixpkgs", "update-oci-tools"):
            self.assertIn("gh workflow run promote-deploy.yml --ref main", self.texts[name])
        self.assertIn('--match-head-commit "$HEAD"', self.texts["update-nixpkgs"])

    def test_only_the_updaters_may_change_the_lock_file(self):
        updates = {
            "promote-deploy": [],
            "update-nixpkgs": ["nix flake update nixpkgs nixpkgs-unstable"],
            "update-oci-tools": ['nix flake update "$TOOL"'],
        }
        for name, text in self.texts.items():
            with self.subTest(name=name):
                commands = re.findall(r"(?:run: |\$\(|^ +)(nix (?:flake|build|eval)\b.*)", text, re.M)
                strict = [c for c in commands if "--no-update-lock-file" in c.split()]
                self.assertEqual([c for c in commands if c not in strict], updates[name])
                self.assertEqual([c.split()[1] for c in strict], ["flake", "build"])

    def test_checkout_credentials_and_scripts(self):
        text = self.texts["promote-deploy"]
        count = text.count("uses: actions/checkout@")
        self.assertEqual(text.count("persist-credentials: false"), count)
        # A step that evaluates or builds never holds the API token.
        for step in re.split(r"^      - name: ", text, flags=re.M):
            if re.search(r"promote\.py (plan|release-plan)|nix build|nix flake check", step):
                self.assertNotIn("GH_TOKEN", step)

    def test_host_marker_is_the_one_the_guard_evaluates(self):
        module = (ROOT / "modules/nixos/default.nix").read_text()
        self.assertEqual(module.count(f'"{deployment.CONDITION}"'), 1)
        self.assertIn("lib.mkIf config.system.autoUpgrade.enable", module)
        for unit in ("services", "timers"):
            self.assertRegex(module, rf"{unit}\.nixos-upgrade\.unitConfig")
        docs = (ROOT / "docs/release-promotion.md").read_text()
        self.assertIn(deployment.MARKER, docs)


if __name__ == "__main__":
    unittest.main()
