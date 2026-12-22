"""Run: python3 -B -m unittest discover -s tests/release

Every test is offline: HTTP, git and nix are replaced with synthetic fakes.
"""

import contextlib
import datetime
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts/release"))
import prepare

FLAKE = """{
  # nixpkgs-26.05-darwin and release-26.05 in comments stay put
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-26.05-darwin"; # stable
    nixpkgs-unstable.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
    nix-darwin.url = "github:nix-darwin/nix-darwin/nix-darwin-26.05";
    nix-darwin.inputs.nixpkgs.follows = "nixpkgs";
    home-manager.url = "github:nix-community/home-manager/release-26.05";
    home-manager.inputs.nixpkgs.follows = "nixpkgs";
    hermes-agent.url = "github:NousResearch/hermes-agent/v1.0.8";
  };
  outputs = inputs: import ./outputs inputs;
}
"""
OLD_REFS = {
    "nixpkgs": "nixpkgs-26.05-darwin",
    "nix-darwin": "nix-darwin-26.05",
    "home-manager": "release-26.05",
}
NEW_REFS = {
    "nixpkgs": "nixpkgs-26.11",
    "nix-darwin": "nix-darwin-26.11",
    "home-manager": "release-26.11",
}
OLD_REVS = {"nixpkgs": "1" * 40, "nix-darwin": "2" * 40, "home-manager": "3" * 40}
NEW_REVS = {"nixpkgs": "a" * 40, "nix-darwin": "b" * 40, "home-manager": "c" * 40}
REPOS = {
    "https://github.com/NixOS/nixpkgs.git": "nixpkgs",
    "https://github.com/nix-darwin/nix-darwin.git": "nix-darwin",
    "https://github.com/nix-community/home-manager.git": "home-manager",
}


def node(owner, repo, rev, ref=None, inputs=None):
    source = {"owner": owner, "repo": repo, "type": "github"}
    result = {
        "locked": {
            **source,
            "lastModified": 1796000000,
            "narHash": f"sha256-{'A' * 43}=",
            "rev": rev,
        },
        "original": {**source, "ref": ref} if ref else source,
    }
    return {**result, "inputs": inputs} if inputs else result


def make_lock(refs, revs, hermes="", ours="_2"):
    """hermes/ours are the node name suffixes, which Nix may swap at will."""
    follows = {"nixpkgs": ["nixpkgs"]}
    return {
        "nodes": {
            "root": {
                "inputs": {
                    "hermes-agent": "hermes-agent",
                    "home-manager": f"home-manager{ours}",
                    "nix-darwin": "nix-darwin",
                    "nixpkgs": f"nixpkgs{ours}",
                    "nixpkgs-unstable": "nixpkgs-unstable",
                }
            },
            "hermes-agent": node(
                "NousResearch",
                "hermes-agent",
                "4" * 40,
                "v1.0.8",
                {"home-manager": f"home-manager{hermes}", "nixpkgs": f"nixpkgs{hermes}"},
            ),
            f"home-manager{hermes}": node(
                "nix-community",
                "home-manager",
                "5" * 40,
                inputs={"nixpkgs": ["hermes-agent", "nixpkgs"]},
            ),
            f"nixpkgs{hermes}": node("NixOS", "nixpkgs", "6" * 40, "nixos-unstable"),
            "nixpkgs-unstable": node("NixOS", "nixpkgs", "7" * 40, "nixpkgs-unstable"),
            f"nixpkgs{ours}": node("NixOS", "nixpkgs", revs["nixpkgs"], refs["nixpkgs"]),
            "nix-darwin": node(
                "nix-darwin", "nix-darwin", revs["nix-darwin"], refs["nix-darwin"], follows
            ),
            f"home-manager{ours}": node(
                "nix-community",
                "home-manager",
                revs["home-manager"],
                refs["home-manager"],
                follows,
            ),
        },
        "root": "root",
        "version": 7,
    }


def item(title="NixOS 26.11 released", date="Thu, 03 Dec 2026 08:00:00 GMT", body=None):
    body = body or (
        "<p>Updates for seven months (up until <b>2027-06-30</b>).</p>"
        "<p>The old release\n<b>26.05</b> “Yarara” is deprecated and stops "
        "receiving security updates after 2026-12-31.</p>"
    )
    return (
        f"<item><title>{title}</title><pubDate>{date}</pubDate>"
        f"<content:encoded><![CDATA[{body}]]></content:encoded></item>"
    )


def feed(*items):
    return (
        '<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">'
        f"<channel><title>News</title>{''.join(items)}</channel></rss>"
    )


def link(version="26.11", date="2026.12/03", label=None):
    text = f"Release {label or version} (“Zokor”, {date})"
    return f'<li><a href="release-notes#sec-release-{version}">{text}</a></li>'


OLD_ITEM = item(
    "NixOS 26.05 released",
    "Sat, 30 May 2026 08:00:00 GMT",
    "up until 2026-12-31. The old release 25.11 ends after 2026-06-30.",
)
OLD_LINK = link("26.05", "2026.05/30")


class Response(io.BytesIO):
    status = 200

    def __init__(self, body, url):
        super().__init__(body)
        self.url = url


class PrepareCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name).resolve()
        self.base, self.dest = self.dir / "base", self.dir / "new"
        self.write("flake.nix", FLAKE)
        self.write("flake.lock", json.dumps(make_lock(OLD_REFS, OLD_REVS)))
        self.write("hosts/nas/default.nix", '{ system.stateVersion = "26.05"; }\n')
        self.write(".github/workflows/ci.yml", "on: push\n")
        self.write("scripts/run.sh", "#!/bin/sh\n").chmod(0o755)
        self.feed, self.manual = feed(item(), OLD_ITEM), link() + OLD_LINK
        self.redirect = None
        self.fetches, self.commands = [], []
        self.heads = dict(NEW_REFS)
        self.revs = dict(NEW_REVS)
        self.new_lock = make_lock(NEW_REFS, NEW_REVS, hermes="_2", ours="")
        self.nix_status = 0
        self.tamper = lambda candidate: None
        self.now = datetime.date(2026, 12, 22)

    def write(self, name, text):
        path = self.base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def urlopen(self, request, timeout):
        self.assertGreater(timeout, 0)
        self.fetches.append(request.full_url)
        body = {prepare.FEED: self.feed, prepare.MANUAL: self.manual}[request.full_url]
        if isinstance(body, Exception):
            raise body
        return Response(body.encode(), self.redirect or request.full_url)

    def run_command(self, command, **kwargs):
        self.commands.append((command, kwargs))
        self.assertGreater(kwargs["timeout"], 0)
        self.assertFalse(kwargs.get("shell"))
        if command[0] == "git":
            self.assertEqual(command[:3], ["git", "ls-remote", "--exit-code"])
            alias, ref = REPOS[command[3]], command[4].removeprefix("refs/heads/")
            if self.heads.get(alias) != ref:
                return subprocess.CompletedProcess(command, 2, b"")
            line = f"{self.revs[alias]}\trefs/heads/{ref}\n"
            return subprocess.CompletedProcess(command, 0, line.encode())
        self.assertEqual(
            command, ["nix", "flake", "update", "nixpkgs", "nix-darwin", "home-manager"]
        )
        candidate = Path(kwargs["cwd"])
        self.assertNotEqual(candidate, self.base)
        (candidate / "flake.lock").write_text(json.dumps(self.new_lock))
        self.tamper(candidate)
        return subprocess.CompletedProcess(command, self.nix_status, b"noise")

    def cli(self, base=None, dest=None):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(prepare.urllib.request, "urlopen", self.urlopen),
            mock.patch.object(prepare.subprocess, "run", self.run_command),
            mock.patch.object(prepare, "today", lambda: self.now),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = 0
            try:
                prepare.main([str(base or self.base), str(dest or self.dest)])
            except SystemExit as error:
                code = error.code
        return code, out.getvalue(), err.getvalue()

    def assert_fails(self, kind, message, **kwargs):
        before = sorted(self.dir.iterdir())
        code, out, err = self.cli(**kwargs)
        self.assertEqual((code, out), (prepare.EXIT_CODES[kind], ""), err)
        self.assertIn(message, err)
        self.assertEqual(sorted(self.dir.iterdir()), before, "left files behind")

    def assert_no_nix(self):
        self.assertNotIn("nix", [command[0] for command, _ in self.commands])


class SuccessTests(PrepareCase):
    def test_prepares_candidate_despite_node_renumbering(self):
        original = {p: p.read_bytes() for p in self.base.rglob("*") if p.is_file()}
        code, out, err = self.cli()
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertEqual(result["status"], "prepared")
        self.assertEqual(result["current"], "26.05")
        self.assertEqual(result["candidate"], str(self.dest))
        self.assertEqual(result["changedPaths"], ["flake.lock", "flake.nix"])
        self.assertEqual(
            result["release"],
            {
                "version": "26.11",
                "released": "2026-12-03",
                "supportedUntil": "2027-06-30",
                "previous": {"version": "26.05", "supportedUntil": "2026-12-31"},
                "sources": [prepare.FEED, prepare.MANUAL],
            },
        )
        self.assertEqual(
            result["inputs"]["nixpkgs"],
            {"url": "github:NixOS/nixpkgs/nixpkgs-26.11", "rev": "a" * 40},
        )
        self.assertEqual(
            result["previousInputs"]["nixpkgs"],
            {"url": "github:NixOS/nixpkgs/nixpkgs-26.05-darwin", "rev": "1" * 40},
        )
        expected = FLAKE
        for alias, ref in OLD_REFS.items():
            expected = expected.replace(f'/{ref}"', f'/{NEW_REFS[alias]}"')
        self.assertEqual((self.dest / "flake.nix").read_text(), expected)
        self.assertTrue(os.access(self.dest / "scripts/run.sh", os.X_OK))
        self.assertEqual(original, {p: p.read_bytes() for p in original})
        self.assertEqual(sorted(self.dir.iterdir()), [self.base, self.dest])

    def test_git_probes_are_exact_https_heads(self):
        self.cli()
        probes = [command for command, _ in self.commands if command[0] == "git"]
        self.assertEqual({c[3] for c in probes}, set(REPOS))
        self.assertEqual({c[4] for c in probes}, {f"refs/heads/{r}" for r in NEW_REFS.values()})

    def test_already_current_is_a_noop(self):
        text = FLAKE
        for alias, ref in OLD_REFS.items():
            text = text.replace(f'/{ref}"', f'/{NEW_REFS[alias]}"')
        self.write("flake.nix", text)
        self.write("flake.lock", json.dumps(make_lock(NEW_REFS, OLD_REVS)))
        code, out, _ = self.cli()
        self.assertEqual((code, json.loads(out)["status"]), (0, "current"))
        self.assertFalse(self.dest.exists())
        self.assertEqual(self.commands, [])

    def test_subsequent_release(self):
        refs = {alias: ref.replace("26.11", "27.05") for alias, ref in NEW_REFS.items()}
        text = FLAKE.replace("26.05-darwin", "26.11").replace("26.05", "26.11")
        self.write("flake.nix", text)
        self.write("flake.lock", json.dumps(make_lock(NEW_REFS, OLD_REVS)))
        body = "up until 2027-12-31. The old release 26.11 ends after 2027-06-30."
        date = "Mon, 31 May 2027 08:00:00 GMT"
        self.feed = feed(item("NixOS 27.05 released", date, body), item())
        self.manual = link("27.05", "2027.05/31") + link()
        self.now, self.heads = datetime.date(2027, 6, 1), refs
        self.new_lock = make_lock(refs, NEW_REVS)
        code, out, err = self.cli()
        self.assertEqual((code, err), (0, ""))
        self.assertIn("nixpkgs/nixpkgs-27.05", json.loads(out)["inputs"]["nixpkgs"]["url"])

    def test_prereleases_are_skipped(self):
        betas = [item(f"NixOS 27.05{s} released") for s in ("beta", " beta", "-rc1")]
        self.feed = feed(*betas, item(), OLD_ITEM)
        self.manual = link("27.05", "2027.05/??") + self.manual
        code, out, err = self.cli()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["release"]["version"], "26.11")

    def test_repository_flake_is_supported(self):
        version, pins = prepare.read_pins((REPO / "flake.nix").read_text())
        self.assertRegex(version, r"^\d\d\.(05|11)$")
        tree = prepare.load_lock(REPO / "flake.lock")
        for alias, pin in pins.items():
            prepare.check_pin(tree, alias, pin["ref"])


class ReleaseTests(PrepareCase):
    def test_uncertain_evidence_blocks(self):
        good = "up until 2027-06-30. The old release 26.05 ends after 2026-12-31."
        manual = self.manual
        for name, page, notes, message in (
            ("feed beta only", feed(item("NixOS 26.11beta released")), manual, "no stable"),
            ("announced twice", feed(item(), item()), manual, "more than once"),
            ("feed behind manual", feed(OLD_ITEM), manual, "disagree"),
            ("manual behind feed", feed(item()), OLD_LINK, "disagree"),
            ("dates differ", feed(item()), link(date="2026.12/04"), "disagree"),
            ("bad pubDate", feed(item(date="soon")), manual, "ValueError"),
            ("no timezone", feed(item(date="Thu, 03 Dec 2026 08:00:00 -0000")), manual, "pubDate"),
            ("no support date", feed(item(body=good.replace("until", "to"))), manual, "support"),
            ("two support dates", feed(item(body=good + " up until 2027-07-31")), manual, "support"),
            ("no old release", feed(item(body="up until 2027-06-30")), manual, "old release"),
            ("wrong old release", feed(item(body=good.replace("26.05", "25.11"))), manual, "old release"),
            ("impossible date", feed(item(body=good.replace("06-30", "06-31"))), manual, "ValueError"),
            ("dates reversed", feed(item(body=good.replace("2027", "2025"))), manual, "order"),
            ("bad XML", "<rss>", manual, "ParseError"),
            ("no heading", feed(item()), "<p>nothing</p>", "no stable"),
            ("unreleased only", feed(item()), link(date="2026.12/??"), "no stable"),
            ("odd heading", feed(item()), link(date="soon"), "heading"),
            ("mislabelled anchor", feed(item()), link(label="26.05"), "heading"),
        ):
            with self.subTest(name):
                self.feed, self.manual = page, notes
                self.assert_fails("release", message)
        self.assertEqual(self.commands, [])

    def test_future_release_blocks(self):
        self.now = datetime.date(2026, 12, 2)
        self.assert_fails("release", "future")

    def test_skipped_or_newer_local_release_blocks(self):
        for version in ("25.11", "27.05"):
            with self.subTest(version):
                refs = {a: r.replace("26.05", version) for a, r in OLD_REFS.items()}
                self.write("flake.nix", FLAKE.replace("26.05", version))
                self.write("flake.lock", json.dumps(make_lock(refs, OLD_REVS)))
                self.assert_fails("release", "one step")

    def test_fetch_failures_block(self):
        self.redirect = "https://example.org/"
        self.assert_fails("fetch", "unexpected response")
        self.redirect = None
        with mock.patch.object(prepare, "MAX_BYTES", 10):
            self.assert_fails("fetch", "exceeds")
        self.manual = TimeoutError("timed out")
        self.assert_fails("fetch", "timed out")


class RefTests(PrepareCase):
    def test_each_missing_ref_blocks(self):
        for alias in NEW_REFS:
            with self.subTest(alias):
                self.heads = {k: v for k, v in NEW_REFS.items() if k != alias}
                self.assert_fails("refs", NEW_REFS[alias])
        self.assert_no_nix()

    def test_malformed_probe_blocks(self):
        good = f"{'a' * 40}\trefs/heads/nixpkgs-26.11\n"
        for stdout in ("", good * 2, good.replace("heads", "tags"), good[1:]):
            with self.subTest(stdout):
                result = subprocess.CompletedProcess([], 0, stdout.encode())
                self.run_command = lambda command, result=result, **kwargs: result
                self.assert_fails("refs", "nixpkgs-26.11")

    def test_git_unavailable_or_slow_blocks(self):
        for error in (FileNotFoundError("git"), subprocess.TimeoutExpired("git", 1)):
            with self.subTest(error):
                self.run_command = mock.Mock(side_effect=error)
                self.assert_fails("refs", "git")


class PathTests(PrepareCase):
    def test_bad_destinations_block(self):
        (self.dir / "dangling").symlink_to(self.dir / "missing")
        (self.dir / "alias").symlink_to(self.base)
        (self.dir / "file").touch()
        (self.dir / "repo/.git").mkdir(parents=True)
        for name, message in (
            ("base", "already exists"),
            ("file", "already exists"),
            ("dangling", "already exists"),
            ("missing/new", "parent"),
            ("base/new", "inside"),
            ("base/hosts/new", "inside"),
            ("alias/new", "inside"),
            ("repo/new", "Git"),
        ):
            with self.subTest(name):
                self.assert_fails("input", message, dest=self.dir / name)
        self.assertEqual(self.fetches, [])

    def test_bad_base_paths_block(self):
        (self.dir / "alias").symlink_to(self.base)
        self.assert_fails("input", "directory", base=self.dir / "alias")
        self.assert_fails("input", "directory", base=self.dir / "missing")
        for name, create in (
            ("file link", lambda p: p.symlink_to("flake.nix")),
            ("directory link", lambda p: p.symlink_to("hosts")),
            ("fifo", os.mkfifo),
        ):
            with self.subTest(name):
                path = self.base / "odd"
                create(path)
                self.assert_fails("input", "odd")
                path.unlink()
        (self.base / ".git").mkdir()
        self.assert_fails("input", ".git")
        self.assertEqual(self.fetches, [])

    def test_unsupported_flake_blocks(self):
        for name, text in (
            ("missing", FLAKE.replace("    nixpkgs.url", "    other.url")),
            ("duplicate", FLAKE + FLAKE),
            ("other owner", FLAKE.replace("github:nix-darwin", "github:fork")),
            ("path", FLAKE.replace("github:NixOS/nixpkgs/nixpkgs-26.05-darwin", "path:/x")),
            ("mixed", FLAKE.replace("/release-26.05", "/release-25.11")),
        ):
            with self.subTest(name):
                self.write("flake.nix", text)
                self.assert_fails("input", "flake.nix")

    def test_unsupported_lock_blocks(self):
        stale = make_lock(NEW_REFS, OLD_REVS)
        cyclic = make_lock(OLD_REFS, OLD_REVS)
        cyclic["nodes"]["nixpkgs"]["inputs"] = {"loop": "hermes-agent"}
        for name, text in (
            ("missing node", json.dumps({"nodes": {}, "root": "root", "version": 7})),
            ("version", json.dumps({**stale, "version": 8})),
            ("invalid", "{"),
            ("duplicate", '{"version": 7, "version": 7}'),
            ("stale", json.dumps(stale)),
            ("cycle", json.dumps(cyclic)),
        ):
            with self.subTest(name):
                self.write("flake.lock", text)
                self.assert_fails("input", "flake.lock")
        (self.base / "flake.lock").unlink()
        self.assert_fails("input", "flake.lock")


class CandidateTests(PrepareCase):
    def test_nix_failure_blocks(self):
        self.nix_status = 1
        self.assert_fails("update", "exit code 1")

    def test_untouched_lock_blocks(self):
        self.new_lock = make_lock(OLD_REFS, OLD_REVS)
        self.assert_fails("verify", "changed paths")

    def test_unrelated_file_changes_block(self):
        def edit(name):
            return lambda root: (root / name).write_text("changed")

        def relink(root):
            (root / "scripts/run.sh").unlink()
            (root / "scripts/run.sh").symlink_to("../flake.nix")

        for name, tamper, message in (
            ("state", edit("hosts/nas/default.nix"), "changed paths"),
            ("CI", edit(".github/workflows/ci.yml"), "changed paths"),
            ("added", edit("extra"), "changed paths"),
            ("added directory", lambda root: (root / "extra").mkdir(), "changed paths"),
            ("removed", lambda root: (root / "scripts/run.sh").unlink(), "changed paths"),
            ("mode", lambda root: (root / "scripts/run.sh").chmod(0o644), "changed paths"),
            ("lock mode", lambda root: (root / "flake.lock").chmod(0o755), "mode"),
            ("symlink", relink, "scripts/run.sh"),
            ("flake.nix", edit("flake.nix"), "flake.nix"),
            ("no lock", lambda root: (root / "flake.lock").unlink(), "flake.lock: missing"),
            ("no flake", lambda root: (root / "flake.nix").unlink(), "flake.nix: missing"),
            ("base", lambda root: self.write("late", "x"), "base"),
        ):
            with self.subTest(name):
                self.tamper = tamper
                self.assert_fails("verify", message)
                (self.base / "late").unlink(missing_ok=True)

    def test_lock_drift_blocks(self):
        def pin(alias, field, value, part="locked"):
            return lambda nodes: nodes[alias][part].update({field: value})

        for name, mutate in (
            ("unstable moved", pin("nixpkgs-unstable", "rev", "e" * 40)),
            ("tool moved", pin("hermes-agent", "rev", "e" * 40)),
            ("nested moved", pin("nixpkgs_2", "rev", "e" * 40)),
            ("nested swap", lambda n: n["hermes-agent"]["inputs"].update(nixpkgs="nixpkgs")),
            ("rev not probed", pin("nixpkgs", "rev", "e" * 40)),
            ("other owner", pin("nix-darwin", "owner", "fork")),
            ("other repo", pin("home-manager", "repo", "fork")),
            ("path type", pin("nixpkgs", "type", "path")),
            ("extra field", pin("nixpkgs", "path", "/tmp/x")),
            ("bad hash", pin("nixpkgs", "narHash", "")),
            ("old ref", pin("nixpkgs", "ref", "nixpkgs-26.05-darwin", "original")),
            ("path original", pin("nix-darwin", "type", "path", "original")),
            ("follows lost", lambda n: n["nix-darwin"].update(inputs={"nixpkgs": "nixpkgs"})),
            ("follows moved", pin("home-manager", "nixpkgs", ["nixpkgs-unstable"], "inputs")),
            ("new dependency", pin("home-manager", "extra", "nixpkgs-unstable", "inputs")),
            ("alias added", lambda n: n["root"]["inputs"].update(extra="nixpkgs")),
            ("alias removed", lambda n: n["root"]["inputs"].pop("hermes-agent")),
            ("orphan", lambda n: n.update(orphan=n["nixpkgs"])),
            ("not a node", lambda n: n["root"]["inputs"].update(nixpkgs=["nixpkgs-unstable"])),
        ):
            with self.subTest(name):
                self.new_lock = make_lock(NEW_REFS, NEW_REVS, hermes="_2", ours="")
                mutate(self.new_lock["nodes"])
                self.assert_fails("verify", "flake.lock")

    def test_failure_exit_codes_are_distinct(self):
        codes = list(prepare.EXIT_CODES.values())
        self.assertEqual(len(set(codes)), len(codes))
        self.assertFalse({0, 1, 2} & set(codes))


if __name__ == "__main__":
    unittest.main()
