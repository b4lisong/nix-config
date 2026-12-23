"""Run: python3 -B -m unittest discover -s tests/release -p test_decision.py

Every test is offline and uses a frozen clock; HTTP, git and nix are synthetic fakes.
"""

import contextlib
import datetime
import hashlib
import io
import json
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts/release"))
import decision
import prepare
from test_prepare import (
    FLAKE,
    NEW_REFS,
    OLD_ITEM,
    OLD_LINK,
    OLD_REFS,
    OLD_REVS,
    PrepareCase,
    feed,
    item,
    link,
    make_lock,
)

NOW = datetime.datetime(2026, 12, 22, 12, tzinfo=datetime.timezone.utc)
BASE, OTHER, DRAFT = "b" * 40, "e" * 40, "d" * 40


def refs(main=BASE, deploy=BASE, hold=None):
    return {"main": main, "deploy": deploy, "release-hold": hold}


def facts(status="prepared", **changes):
    return {
        "base": BASE,
        "before": refs(),
        "after": refs(),
        "preparation": {"status": status},
        "installed": "26.05",
        "target": "26.11",
        "supportedUntil": "2026-12-31",
        **changes,
    }


def validation(**changes):
    return {
        "status": "validated",
        "base": BASE,
        "deploy": BASE,
        "candidate": DRAFT,
        "target": "26.11",
        "startedAt": "2026-12-22T10:00:00+00:00",
        **changes,
    }


class DecideTests(unittest.TestCase):
    def check(self, state, reason, now=NOW, **changes):
        result = decision.decide(facts(**changes), now)
        self.assertEqual(result["state"], state, result)
        self.assertIn(reason, result["reasons"])
        self.assertLessEqual(set(result["reasons"]), set(decision.REASONS))
        return result

    def test_current(self):
        self.check("current", "newest-release", status="current")

    def test_current_needs_a_supported_line(self):
        self.check("blocked", "support-ended", status="current", supportedUntil="2026-12-21")
        self.check("blocked", "deadline-unverified", status="current", supportedUntil=None)

    def test_prepared_waits_for_validation(self):
        self.check("waiting", "validation-required")

    def test_unknown_preparation_blocks(self):
        self.check("blocked", "preparation-unclear", status="surprise")

    def test_failed_preparation_blocks(self):
        failed = {"status": "failed", "reason": "sources-unavailable"}
        self.check("blocked", "sources-unavailable", preparation=failed)

    def test_hold_wins(self):
        for status in ("current", "prepared"):
            held = refs(hold=BASE)
            self.check("held", "release-hold", status=status, before=held, after=held)
        self.check("held", "refs-moved", after=refs(hold=BASE))

    def test_confirmed_hold_wins_over_unknown_refs(self):
        for before, after in (
            (None, refs(hold=BASE)),
            (refs(), refs(deploy=None, hold=BASE)),
        ):
            with self.subTest(before=before, after=after):
                result = self.check("held", "release-hold", before=before, after=after)
                self.assertEqual(result["reasons"], ["release-hold", "refs-unknown"])

    def test_moved_refs_are_stale(self):
        moved = refs(OTHER, OTHER)
        for before, after in (
            (refs(), moved),
            (moved, moved),
            (refs(), refs(deploy=OTHER)),
            (refs(hold=BASE), refs()),
        ):
            with self.subTest(before=before, after=after):
                for status in ("prepared", "current"):
                    moves = {"before": before, "after": after}
                    self.check("stale", "refs-moved", status=status, **moves)

    def test_unknown_refs_block(self):
        for side in ("before", "after"):
            for value in (None, refs(deploy=None), refs(main=None)):
                with self.subTest(side=side, value=value):
                    evidence = {"candidate": DRAFT, "validation": validation()}
                    self.check("blocked", "refs-unknown", **{side: value}, **evidence)

    def test_pending_promotion_waits(self):
        apart = refs(deploy=OTHER)
        evidence = {"candidate": DRAFT, "validation": validation(deploy=OTHER)}
        for changes in ({"status": "current"}, evidence):
            self.check("waiting", "promotion-pending", before=apart, after=apart, **changes)

    def test_validation(self):
        for state, reason, changes in (
            ("ready-for-review", "validated", {}),
            ("validating", "validation-running", {"status": "running"}),
            ("blocked", "validation-failed", {"status": "blocked"}),
            ("blocked", "validation-failed", {"status": "unverified"}),
            ("stale", "evidence-mismatch", {"base": OTHER}),
            ("stale", "evidence-mismatch", {"deploy": OTHER}),
            ("stale", "evidence-mismatch", {"candidate": OTHER}),
            ("stale", "evidence-mismatch", {"target": "27.05"}),
            ("stale", "evidence-expired", {"startedAt": "2026-12-21T11:59:59+00:00"}),
            ("stale", "evidence-expired", {"startedAt": "2026-12-22T13:00:00+00:00"}),
        ):
            with self.subTest(changes=changes):
                evidence = validation(**changes)
                self.check(state, reason, candidate=DRAFT, validation=evidence)
        # Evidence for nothing in particular is not evidence for an unknown draft.
        self.check("stale", "evidence-mismatch", validation=validation(candidate=None))

    def test_ready_is_never_authorized(self):
        result = self.check(
            "ready-for-review", "validated", candidate=DRAFT, validation=validation()
        )
        self.assertEqual(result["authorization"], "none")

    def test_reminders(self):
        for day, days, reminder in (
            ("2026-12-16", 15, None),
            ("2026-12-17", 14, "14-days"),
            ("2026-12-23", 8, "14-days"),
            ("2026-12-24", 7, "7-days"),
            ("2026-12-29", 2, "2-days"),
            ("2026-12-31", 0, "2-days"),  # The last supported day.
            ("2027-01-01", -1, "expired"),
        ):
            with self.subTest(day):
                now = datetime.datetime.fromisoformat(f"{day}T23:59:59+00:00")
                deadline = decision.decide(facts(), now)["deadline"]
                expected = {"release": "26.05", "supportedUntil": "2026-12-31"}
                expected.update(verified=True, daysLeft=days, reminder=reminder)
                self.assertEqual(deadline, expected)

    def test_unverified_deadline_is_not_guessed(self):
        deadline = decision.decide(facts(supportedUntil=None), NOW)["deadline"]
        expected = {"release": "26.05", "supportedUntil": None}
        expected.update(verified=False, daysLeft=None, reminder=None)
        self.assertEqual(deadline, expected)


class RehearsalTests(PrepareCase):
    """Run the whole command against the fakes of the preparer."""

    def setUp(self):
        super().setUp()
        self.refs = [refs(), refs()]
        self.committed = None
        self.clock = NOW
        self.summary = self.dir / "summary.md"

    def read_refs(self, directory):
        self.assertEqual(directory, self.dir)
        value = self.refs.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    def git(self, directory, action, spec):
        self.assertEqual((directory, action), (self.dir, "show"))
        commit, _, name = spec.partition(":")
        self.assertEqual(commit, BASE)
        return self.committed or (self.base / name).read_bytes()

    def rehearse(self, *extra):
        out, err = io.StringIO(), io.StringIO()
        arguments = [f"--git={self.dir}", f"--commit={BASE}", f"--summary={self.summary}"]
        with (
            mock.patch.object(prepare.urllib.request, "urlopen", self.urlopen),
            mock.patch.object(prepare.subprocess, "run", self.run_command),
            mock.patch.object(prepare, "today", self.clock.date),
            mock.patch.object(decision, "utcnow", lambda: self.clock),
            mock.patch.object(decision, "read_refs", self.read_refs),
            mock.patch.object(decision, "git", self.git),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = decision.main([*arguments, *extra, str(self.base), str(self.dest)])
        self.assertEqual(self.refs, [], "the branches are read before and after")
        text = (self.dest / "decision.json").read_text()
        self.assertEqual(out.getvalue(), text)
        self.assertNotIn(str(self.dir), text)
        self.assertLess(len(text), 8192)
        return code, json.loads(text)

    def assert_blocked(self, reason, until, names=("decision.json",)):
        code, result = self.rehearse()
        self.assertEqual((code, result["state"]), (1, "blocked"), result)
        self.assertEqual(result["reasons"], [reason])
        self.assertEqual(result["deadline"]["supportedUntil"], until)
        self.assertEqual(sorted(p.name for p in self.dest.iterdir()), sorted(names))
        self.assertNotIn("files", result)
        self.assertIn(decision.REASONS[reason], self.summary.read_text())
        return result

    def install(self, version):
        text = FLAKE.replace("26.05", version)
        locked = {alias: ref.replace("26.05", version) for alias, ref in OLD_REFS.items()}
        self.write("flake.nix", text)
        self.write("flake.lock", json.dumps(make_lock(locked, OLD_REVS)))

    def test_prepared(self):
        code, result = self.rehearse()
        self.assertEqual((code, result["state"]), (0, "waiting"), result)
        self.assertEqual(result["reasons"], ["validation-required"])
        self.assertEqual((result["base"], result["target"]), (BASE, "26.11"))
        self.assertEqual(result["refs"], {"before": refs(), "after": refs()})
        self.assertEqual(result["deadline"]["supportedUntil"], "2026-12-31")
        self.assertEqual(result["deadline"]["release"], "26.05")
        self.assertEqual(result["inputs"]["nixpkgs"]["rev"], "a" * 40)
        names = ["decision.json", "flake.lock", "flake.nix"]
        self.assertEqual(sorted(p.name for p in self.dest.iterdir()), names)
        self.assertEqual(set(result["files"]), {"flake.lock", "flake.nix"})
        for name, digest in result["files"].items():
            data = (self.dest / name).read_bytes()
            self.assertEqual(hashlib.sha256(data).hexdigest(), digest)
        self.assertIn(b"nixpkgs-26.11", (self.dest / "flake.nix").read_bytes())
        self.assertEqual(sorted(self.dir.iterdir()), [self.base, self.dest, self.summary])
        summary = self.summary.read_text()
        for text in ("waiting", "26.11", "2026-12-31", BASE):
            self.assertIn(text, summary)

    def test_current(self):
        self.write("flake.nix", FLAKE.replace("26.05-darwin", "26.11").replace("26.05", "26.11"))
        self.write("flake.lock", json.dumps(make_lock(NEW_REFS, OLD_REVS)))
        code, result = self.rehearse()
        self.assertEqual((code, result["state"]), (0, "current"), result)
        self.assertEqual(result["deadline"]["supportedUntil"], "2027-06-30")
        self.assertNotIn("files", result)
        self.assertEqual(self.commands, [])

    def test_unavailable_source(self):
        self.manual = TimeoutError("timed out")
        result = self.assert_blocked("sources-unavailable", None)
        self.assertFalse(result["deadline"]["verified"])

    def test_disagreement_keeps_the_verified_deadline(self):
        self.manual = link(date="2026.12/04") + OLD_LINK
        self.assert_blocked("sources-disagree", "2026-12-31")

    def test_unclear_announcement_keeps_the_verified_deadline(self):
        self.feed = feed(item(body="no dates"), OLD_ITEM)
        self.assert_blocked("sources-unclear", "2026-12-31")

    def test_deadline_needs_both_sources(self):
        self.manual = link(date="2026.12/04")
        self.assert_blocked("sources-disagree", None)

    def test_contradictory_deadline_is_unverified(self):
        self.manual = link(date="2026.12/04") + OLD_LINK
        moved = "up until 2027-06-30. The old release 26.05 ends after 2027-01-15."
        self.feed = feed(item(body=moved), OLD_ITEM)
        self.assert_blocked("sources-disagree", None)

    def test_skipped_release(self):
        self.install("25.11")
        older = item(
            "NixOS 25.11 released",
            "Sun, 30 Nov 2025 08:00:00 GMT",
            "up until 2026-06-30. The old release 25.05 ends after 2025-12-31.",
        )
        self.feed = feed(item(), OLD_ITEM, older)
        self.manual += link("25.11", "2025.11/30")
        result = self.assert_blocked("unsupported-step", "2026-06-30")
        self.assertEqual(result["deadline"]["reminder"], "expired")

    def test_missing_branch(self):
        self.heads.pop("home-manager")
        self.assert_blocked("refs-unverified", "2026-12-31")

    def test_failed_update(self):
        self.nix_status = 1
        self.assert_blocked("update-failed", "2026-12-31")

    def test_rejected_candidate(self):
        self.tamper = lambda root: (root / "extra").write_text("x")
        self.assert_blocked("candidate-rejected", "2026-12-31")

    def test_oversized_candidate(self):
        with mock.patch.object(decision, "MAX_FILE", 10):
            self.assert_blocked("candidate-rejected", "2026-12-31")

    def test_base_must_match_its_commit(self):
        self.committed = b"other"
        self.assert_blocked("base-unusable", None)
        self.assertEqual(self.fetches, [])

    def test_unreadable_refs(self):
        for index in (0, 1):
            with self.subTest(index):
                self.dest = self.dir / f"new{index}"
                self.refs = [refs(), refs()]
                self.refs[index] = decision.InventoryError("git ls-remote failed")
                code, result = self.rehearse()
                self.assertEqual((code, result["state"]), (1, "blocked"))
                self.assertEqual(result["reasons"], ["refs-unknown"])

    def test_drift_and_hold(self):
        for index, (after, state, code) in enumerate(
            ((refs(OTHER, OTHER), "stale", 1), (refs(hold=BASE), "held", 0))
        ):
            with self.subTest(state):
                self.dest = self.dir / f"new{index}"
                self.refs = [refs(), after]
                actual, result = self.rehearse()
                self.assertEqual((actual, result["state"]), (code, state))

    def test_bad_requests_are_usage_errors(self):
        for arguments in (
            [f"--commit={BASE[1:]}", f"--git={self.dir}", str(self.base), str(self.dest)],
            [f"--commit={BASE}", f"--git={self.dir}", str(self.base), str(self.base / "x")],
            [f"--commit={BASE}", f"--git={self.dir}", str(self.dir / "no"), str(self.dest)],
        ):
            with self.subTest(arguments), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    decision.main(arguments)
                self.assertEqual(caught.exception.code, 2)


class WorkflowTests(unittest.TestCase):
    """Check the text of the workflow, because the standard library cannot parse YAML."""

    def setUp(self):
        folder = REPO / ".github/workflows"
        self.text = (folder / "rehearse-release.yml").read_text()
        self.trusted = (folder / "validate-release.yml").read_text()
        lines = (line.split(" #")[0].rstrip() for line in self.text.splitlines())
        self.code = "\n".join(line for line in lines if not line.lstrip().startswith("#"))

    def test_only_a_plain_dispatch_starts_it(self):
        self.assertIn("\non:\n  workflow_dispatch:\n\npermissions:\n", self.code)
        self.assertNotIn("inputs", self.code)
        self.assertIn("    if: github.ref == 'refs/heads/main'\n", self.code)

    def test_it_can_only_read(self):
        self.assertEqual(self.code.count("permissions:"), 1)
        self.assertIn("\npermissions:\n  contents: read\n\n", self.code)
        self.assertNotIn("write", self.code)
        for word in ("secrets", "github.token", "GH_TOKEN", "GITHUB_TOKEN"):
            self.assertNotIn(word, self.code)
        checkouts = self.code.count("actions/checkout@")
        self.assertEqual(checkouts, 1)
        self.assertEqual(self.code.count("persist-credentials: false"), checkouts)

    def test_actions_are_the_pinned_ones(self):
        used = re.findall(r"uses: (\S+)", self.code)
        self.assertEqual(len(used), 3)
        for action in used:
            self.assertRegex(action, r"@[0-9a-f]{40}$")
            self.assertIn(f"uses: {action} ", self.trusted)

    def test_it_archives_and_uploads_only_what_is_documented(self):
        self.assertRegex(self.code, r'archive --output=\S+ "\$GITHUB_SHA"\n')
        paths = re.findall(r"^ {12}(\S.*/rehearsal/\S+)$", self.code, re.M)
        names = ["decision.json", "flake.lock", "flake.nix"]
        self.assertEqual([path.rsplit("/")[-1] for path in paths], names)

    def test_expressions_never_reach_a_shell(self):
        for block in re.findall(r"run: \|\n((?: {10}.*\n|\n)+)", self.code + "\n"):
            self.assertNotIn("${{", block)


del PrepareCase  # Its own tests run from test_prepare.py.


if __name__ == "__main__":
    unittest.main()
