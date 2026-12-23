"""Run: python3 -B -m unittest discover -s tests/release -p test_draft.py

Every test is offline. Git runs for real against a temporary bare origin, and the real
decision.py makes each rehearsal. nixos.org, Nix and the GitHub API are replaced.
"""

import contextlib
import copy
import datetime
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import unittest
from pathlib import Path
from unittest import mock

from test_evidence import pack
from test_prepare import NEW_REFS, NEW_REVS, OLD_ITEM, OLD_LINK, feed, item, link, make_lock
from test_promote import WORKFLOWS, PromoteCase

import decision
import draft
import evidence
import prepare
import validate

BRANCH = "automated/release-26.11"
API = "repos/owner/repo"
LISTING = f"{API}/actions/workflows/validate-release.yml/runs?per_page=100"


class DraftCase(PromoteCase):
    """A fake GitHub around the real origin. Run 9 is the first run of the workflow."""

    def setUp(self):
        super().setUp()
        self.run_id, self.count_rehearsals = 9, 0
        self.pulls, self.runs, self.artifacts, self.blobs = [], {}, {}, {}
        self.validations, self.posts, self.reads = [], [], []
        self.unlisted = 0  # Validation runs that are counted, but in no page.
        self.revs, self.feed, self.manual = dict(NEW_REVS), feed(item(), OLD_ITEM), link() + OLD_LINK
        self.on_api = self.on_post = lambda path: None
        self.answer = {"workflow_run_id": 70}
        self.at(self.old)
        for target, name, value in (
            (prepare, "fetch", lambda url: (self.feed if url == prepare.FEED else self.manual).encode()),
            (prepare, "probe", self.probe),
            (prepare, "run", self.update),
            (prepare, "today", lambda: datetime.date(2026, 12, 22)),
            (validate, "api", self.api),
            (evidence, "download", lambda path: self.blobs[path]),
            (draft, "post", self.post),
            (draft.time, "sleep", lambda _: None),
        ):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def at(self, base):
        """Dispatch the next run from this commit of main."""
        self.base = base
        self.env.update(
            GITHUB_EVENT_NAME="workflow_dispatch",
            GITHUB_SHA=base,
            GITHUB_WORKFLOW_SHA=base,
            GITHUB_WORKFLOW_REF=f"owner/repo/{draft.WORKFLOW}@refs/heads/main",
        )

    def probe(self, alias, ref):
        self.assertEqual(ref, NEW_REFS[alias])
        return self.revs[alias]

    def update(self, command, cwd, timeout):
        self.assertEqual(command[:3], ["nix", "flake", "update"])
        lock = make_lock(NEW_REFS, self.revs, hermes="_2", ours="")
        (cwd / "flake.lock").write_text(json.dumps(lock))

    # GitHub

    def pull(self, number=5, **changes):
        repo = {"full_name": "owner/repo"}
        record = {"id": 500 + number, "number": number, "state": "open", "draft": True}
        record.update(auto_merge=None, base={"ref": "main", "repo": repo})
        record["head"] = {"ref": BRANCH, "repo": repo, "sha": self.remote(BRANCH)}
        return {**record, **changes}

    def api(self, path):
        self.reads.append(path)
        self.on_api(path)
        for record in self.pulls:  # An open pull request follows its branch.
            if record["state"] == "open" and (tip := self.remote(BRANCH)):
                record["head"]["sha"] = tip
        if path == f"{API}/pulls?state=all&head=owner:{BRANCH}&per_page=100":
            found = self.pulls
        elif match := re.fullmatch(rf"{re.escape(LISTING)}(?:&page=(\d+))?", path):
            total, end = len(self.validations) + self.unlisted, int(match[1] or 1) * 100
            found = {"total_count": total, "workflow_runs": self.validations[end - 100 : end]}
        elif match := re.fullmatch(rf"{API}/pulls/(\d+)", path):
            found = next(r for r in self.pulls if r["number"] == int(match[1]))
        elif match := re.fullmatch(rf"{API}/actions/runs/\d+/artifacts\?name=(.+)&per_page=100", path):
            records = self.artifacts.get(match[1], [])
            found = {"total_count": len(records), "artifacts": records}
        elif match := re.fullmatch(rf"{API}/actions/runs/(\d+)/attempts/1(/jobs.*)?", path):
            state = self.runs[int(match[1])]
            jobs = {"total_count": len(state["jobs"]), "jobs": state["jobs"]}
            found = jobs if match[2] else state["run"]
        else:
            run_id = int(re.fullmatch(rf"{API}/actions/runs/(\d+)", path)[1])
            found = next(r for r in self.validations if r["id"] == run_id)
        return copy.deepcopy(found)

    def post(self, path, payload):
        self.posts.append((path, payload))
        self.on_post(path)
        if path == f"{API}/pulls":
            self.pulls.append(self.pull())
            return copy.deepcopy(self.pulls[-1])
        self.assertEqual(path, f"{API}/actions/workflows/validate-release.yml/dispatches")
        if self.answer and self.answer.get("workflow_run_id") == 70:
            self.validations.insert(0, self.validation(candidate=payload["inputs"]["candidate"]))
        return self.answer

    def record(self, run_id, path, **changes):
        repo = {"full_name": "owner/repo"}
        record = {"id": run_id, "run_attempt": 1, "head_sha": self.base, "head_branch": "main"}
        record.update(event="workflow_dispatch", path=path, repository=repo, head_repository=repo)
        # A re-run keeps the creation time of its first attempt, so only the start counts.
        times = {"created_at": "2026-12-22T10:00:00Z", "run_started_at": "2026-12-22T12:00:00Z"}
        record.update(status="completed", conclusion="success", **times)
        record["html_url"] = f"https://github.com/owner/repo/actions/runs/{run_id}"
        return {**record, **changes}

    def validation(self, run_id=70, candidate="c" * 40, **changes):
        """A validation run after the draft was written, by default of an unrelated commit."""
        values = {"status": "queued", "created_at": "2026-12-22T12:10:00Z"}
        values["display_title"] = f"Validate release {candidate}"
        return {**self.record(run_id, validate.WORKFLOW), **values, **changes}

    def upload(self, run_id, receipt):
        """Record what GitHub keeps of a successful publish job."""
        job = {"name": "publish", "status": "completed", "conclusion": "success"}
        job.update(head_sha=self.base, run_id=run_id, run_attempt=1)
        self.runs[run_id] = {"run": self.record(run_id, draft.WORKFLOW), "jobs": [job]}
        name, data = f"release-draft-{run_id}-1", pack(("receipt.json", receipt))
        self.blobs[f"{API}/actions/artifacts/{run_id}/zip"] = data
        self.artifacts[name] = [
            {
                "id": run_id,
                "name": name,
                "size_in_bytes": len(data),
                "expired": False,
                "expires_at": "2999-01-01T00:00:00Z",
                "digest": f"sha256:{hashlib.sha256(data).hexdigest()}",
                "workflow_run": {"id": run_id, "head_sha": self.base},
            }
        ]

    # Commands

    def rehearse(self):
        self.count_rehearsals += 1
        export = self.dir / f"export{self.count_rehearsals}"
        self.rehearsal = self.dir / f"rehearsal{self.count_rehearsals}"
        archive = self.dir / "base.tar"
        self.git("archive", f"--output={archive}", self.base)
        with tarfile.open(archive) as handle:
            handle.extractall(export, filter="data")
        arguments = ["--git", self.work, "--commit", self.base, export, self.rehearsal]
        with contextlib.redirect_stdout(io.StringIO()):
            decision.main([str(argument) for argument in arguments])

    def draft(self, *args):
        for path in (self.output, self.summary):
            path.unlink(missing_ok=True)
        err = io.StringIO()
        with mock.patch.dict(os.environ, self.env), contextlib.redirect_stderr(err):
            code = draft.main([str(arg) for arg in args])
        self.assertNotIn("hunter2", err.getvalue())
        lines = self.output.read_text().splitlines() if self.output.exists() else []
        return code, err.getvalue(), dict(line.split("=", 1) for line in lines)

    def gate(self):
        return self.draft("gate", "--rehearsal", self.rehearsal)

    def publish(self, digest=None):
        """Run the publish job on the current rehearsal, and upload its receipt."""
        digest = digest or hashlib.sha256((self.rehearsal / "decision.json").read_bytes()).hexdigest()
        receipt = self.dir / f"receipt{self.count_rehearsals}.json"
        self.env["GITHUB_RUN_ID"] = str(self.run_id)
        arguments = ("--git", self.work, "--rehearsal", self.rehearsal, "--digest", digest)
        result = self.draft("publish", *arguments, "--receipt", receipt)
        self.assertEqual(receipt.exists(), result[2].get("published") == "true")
        if receipt.exists():
            self.upload(self.run_id, receipt.read_bytes())
        self.run_id += 1
        return result

    def published(self):
        self.rehearse()
        code, err, outputs = self.publish()
        self.assertEqual((code, err, outputs["published"]), (0, "", "true"))
        return outputs["candidate"]

    def assert_stops(self, message):
        """The publisher fails without writing anything."""
        before, posts = self.remote(BRANCH), len(self.posts)
        code, err, outputs = self.publish()
        self.assertEqual((code, outputs), (1, {}), err)
        self.assertIn(message, err)
        self.assertEqual((self.remote(BRANCH), len(self.posts)), (before, posts))


class GateTests(DraftCase):
    def edit(self, **changes):
        path = self.rehearsal / "decision.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))

    def test_only_the_exact_prepared_decision_opens_it(self):
        self.rehearse()
        code, err, outputs = self.gate()
        digest = hashlib.sha256((self.rehearsal / "decision.json").read_bytes()).hexdigest()
        self.assertEqual((code, err, outputs), (0, "", {"ready": "true", "digest": digest}))
        for changes in (
            {"state": "current", "reasons": ["newest-release"], "preparation": "current"},
            {"reasons": ["promotion-pending", "validation-required"]},
            {"reasons": ["promotion-pending"]},
            {"state": "held", "reasons": ["release-hold", "validation-required"]},
            {"preparation": "current"},
        ):
            with self.subTest(changes=changes):
                self.rehearse()
                self.edit(**changes)
                self.assertEqual(self.gate(), (0, "", {"ready": "false"}))
                self.assert_stops("decision")

    def test_contradictory_decision_fails(self):
        for changes in (
            {"schema": 2},
            {"base": "e" * 40},
            {"target": "26.11/../main"},
            {"target": None},
            {"refs": {"before": None, "after": None}},
            {"files": {"flake.nix": "0" * 64}},
            {"authorization": "all"},
        ):
            with self.subTest(changes=changes):
                self.rehearse()
                self.edit(**changes)
                code, _, outputs = self.gate()
                self.assertEqual((code, outputs), (1, {}))
                self.assert_stops("decision")


class CreateTests(DraftCase):
    def test_one_commit_and_one_draft(self):
        candidate = self.published()
        self.assertEqual(self.remote(BRANCH), candidate)
        self.assertEqual(self.git("rev-list", "--parents", "-1", candidate), f"{candidate} {self.old}")
        changed = self.git("diff", "--name-only", self.old, candidate).split()
        self.assertEqual(changed, ["flake.lock", "flake.nix"])
        for name in changed:
            data = (self.rehearsal / name).read_text().strip()
            self.assertEqual(self.git("show", f"{candidate}:{name}"), data)
        self.assertEqual(self.refs(), (self.old, self.old))
        [(path, payload)] = self.posts
        self.assertEqual(path, f"{API}/pulls")
        self.assertEqual((payload["head"], payload["base"], payload["draft"]), (BRANCH, "main", True))
        receipt = json.loads((self.dir / "receipt1.json").read_text())
        expected = {"schema": 1, "repository": "owner/repo", "runId": 9, "runAttempt": 1}
        expected.update(base=self.old, branch=BRANCH, candidate=candidate, pull=5, pullId=505)
        self.assertEqual(receipt, expected)
        self.assertIn(candidate, self.summary.read_text())

    def test_the_checkout_is_never_touched(self):
        self.rehearse()
        self.write("staged.nix", "{ }\n")
        self.git("add", "staged.nix")
        self.write("flake.nix", "unstaged")
        index = self.work / ".git/index"
        before = index.read_bytes(), self.git("status", "--porcelain"), self.git("rev-parse", "HEAD")
        with mock.patch.object(subprocess, "run", wraps=subprocess.run) as run:
            code, err, outputs = self.publish()
        self.assertEqual((code, err), (0, ""))
        words = {word for call in run.call_args_list for word in call.args[0]}
        self.assertEqual(words & {"worktree", "checkout", "add", "--force", "-f"}, set())
        after = index.read_bytes(), self.git("status", "--porcelain"), self.git("rev-parse", "HEAD")
        self.assertEqual(after, before)
        changed = self.git("diff", "--name-only", self.old, outputs["candidate"]).split()
        self.assertEqual(changed, ["flake.lock", "flake.nix"])

    def test_the_commit_keeps_regular_file_modes_and_exact_bytes(self):
        (self.work / "flake.nix").chmod(0o755)
        self.write(".gitattributes", "* text eol=lf\n")  # Must not convert the proposal.
        base = self.commit()
        files = {"flake.nix": b"a\r\n", "flake.lock": b"b"}
        commit = draft.build(self.work, base, files, "message")
        listing = self.git("ls-tree", commit, "--", *files).splitlines()
        self.assertEqual([line.split()[0] for line in listing], ["100644", "100755"])
        for name, data in files.items():
            self.assertEqual(validate.git(self.work, "show", f"{commit}:{name}"), data)

    def test_a_base_without_the_regular_files_is_refused(self):
        files = {"flake.lock": b"b"}
        (self.work / "flake.lock").unlink()
        missing = self.commit()
        (self.work / "flake.lock").symlink_to("hosts/alpha.nix")
        for base in (missing, self.commit()):
            with self.subTest(base=base), self.assertRaisesRegex(draft.InventoryError, "regular"):
                draft.build(self.work, base, files, "message")

    def test_only_the_trusted_run_may_write(self):
        self.rehearse()
        for change in (
            {"GITHUB_REF": "refs/heads/other"},
            {"GITHUB_EVENT_NAME": "push"},
            {"GITHUB_WORKFLOW_REF": "owner/repo/.github/workflows/x.yml@refs/heads/main"},
            {"GITHUB_WORKFLOW_SHA": "e" * 40},
            {"GITHUB_SHA": "e" * 40, "GITHUB_WORKFLOW_SHA": "e" * 40},
        ):
            with self.subTest(change=change), mock.patch.dict(self.env, change):
                self.assert_stops("expected")

    def test_moved_branches_and_hold_stop(self):
        def hold():
            self.hold(self.old)

        def deploy():
            self.git("push", "-q", "origin", f":refs/heads/{draft.HOLD}")
            other = self.git("commit-tree", "-p", self.old, "-m", "x", f"{self.old}^{{tree}}")
            self.git("push", "-q", "origin", f"{other}:refs/heads/deploy")

        def main():
            self.push()
            self.git("push", "-q", "-f", "origin", "main:deploy")
            self.git("reset", "-q", "--hard", self.old)

        self.rehearse()
        for change in (hold, deploy, main):
            with self.subTest(change=change.__name__):
                change()
                self.assert_stops("branches")

    def test_hold_during_the_last_checks_stops(self):
        self.rehearse()
        self.on_api = lambda path: "/runs?" in path and self.hold(self.old)
        self.assert_stops("branches")

    def test_changed_sources_stop(self):
        def moved():
            self.revs["nixpkgs"] = "f" * 40

        def disagree():
            self.manual = link(date="2026.12/04") + OLD_LINK

        def newer():
            self.feed = feed(item(body="up until 2027-07-31. The old release 26.05 ends after 2026-12-31."))

        original = dict(self.revs), self.feed, self.manual
        for change, message in ((moved, "nixpkgs"), (disagree, "sources"), (newer, "sources")):
            with self.subTest(change=change.__name__):
                self.revs, self.feed, self.manual = dict(original[0]), *original[1:]
                self.rehearse()
                change()
                self.assert_stops(message)

    def test_tampered_files_stop(self):
        def sign(name, data):
            """Even a matching digest does not make another edit acceptable."""
            (self.rehearsal / name).write_bytes(data)
            path = self.rehearsal / "decision.json"
            manifest = json.loads(path.read_text())
            manifest["files"][name] = hashlib.sha256(data).hexdigest()
            path.write_text(json.dumps(manifest))

        def flake(old, new):
            return lambda: sign("flake.nix", (self.rehearsal / "flake.nix").read_bytes().replace(old, new))

        def lock():
            tree = json.loads((self.rehearsal / "flake.lock").read_text())
            tree["nodes"]["nixpkgs-unstable"]["locked"]["rev"] = "f" * 40
            sign("flake.lock", json.dumps(tree).encode())

        for change, message in (
            (lambda: (self.rehearsal / "flake.nix").write_text("x"), "digest"),
            (lambda: (self.rehearsal / "extra").write_text("x"), "files"),
            (lambda: (self.rehearsal / "flake.lock").unlink(), "files"),
            (flake(b"./outputs", b"./other"), "beyond the release pins"),
            (flake(b'nixpkgs-26.11"', b'nixpkgs-26.11-darwin"'), "flake.lock"),
            (lock, "beyond the release pins"),
        ):
            with self.subTest(message):
                self.rehearse()
                change()
                self.assert_stops(message)
        self.rehearse()
        self.assertEqual(self.publish(digest="0" * 64)[0], 1)
        self.assertIsNone(self.remote(BRANCH))

    def test_active_validation_defers_the_draft(self):
        self.rehearse()
        self.validations = [self.validation(status="in_progress")]
        self.assert_stops("active")

    def test_incomplete_validation_listing_defers_the_draft(self):
        self.rehearse()
        self.validations, self.unlisted = [self.validation(status="completed")], 1
        self.assert_stops("1 of 2")

    def test_lost_answer_is_never_repeated(self):
        def lost(path):
            raise TimeoutError("timed out")

        self.rehearse()
        self.on_post = lost
        code, err, outputs = self.publish()
        self.assertEqual((code, outputs, len(self.posts)), (1, {}, 1))
        self.assertIn("pull request", err)
        self.on_post = lambda path: None
        self.assertIsNotNone(self.remote(BRANCH))
        self.assert_stops("without exactly one pull request")

    def test_lease_refuses_a_branch_that_appears_last(self):
        for expected in (None, "e" * 40):
            with self.subTest(expected=expected):
                self.git("push", "-q", "-f", "origin", f"{self.old}:refs/heads/{BRANCH}")
                other = self.git("commit-tree", "-p", self.old, "-m", "x", f"{self.old}^{{tree}}")
                with self.assertRaisesRegex(draft.InventoryError, "push"):
                    draft.push(self.work, BRANCH, other, expected)
                self.assertEqual(self.remote(BRANCH), self.old)


class RepeatTests(DraftCase):
    def setUp(self):
        super().setUp()
        self.candidate = self.published()
        self.posts.clear()

    def assert_refreshed(self):
        code, err, outputs = self.publish()
        self.assertEqual((code, err, outputs["published"]), (0, "", "true"))
        new = outputs["candidate"]
        self.assertNotEqual(new, self.candidate)
        self.assertEqual(self.remote(BRANCH), new)
        self.assertEqual(self.git("rev-list", "--parents", "-1", new), f"{new} {self.base}")
        self.assertEqual(self.posts, [])
        return new

    def human(self, message="fix", parent=None):
        """Push a commit on top of the draft, or in place of it."""
        tree = f"{self.candidate}^{{tree}}"
        commit = self.git("commit-tree", "-p", parent or self.candidate, "-m", message, tree)
        self.git("push", "-q", "-f", "origin", f"{commit}:refs/heads/{BRANCH}")

    def advance(self):
        self.write("hosts/alpha.nix", "{ }\n")
        self.at(self.push())
        self.git("push", "-q", "origin", "main:deploy")

    def test_identical_input_changes_nothing(self):
        for _ in range(2):
            self.rehearse()
            # Not even while the draft is being validated.
            self.validations = [self.validation(status="in_progress")]
            code, err, outputs = self.publish()
            self.assertEqual((code, err), (0, ""))
            expected = {"published": "false", "candidate": self.candidate, "target": "26.11"}
            self.assertEqual(outputs, expected)
            self.assertEqual((self.remote(BRANCH), self.posts), (self.candidate, []))

    def test_upstream_and_base_changes_replace_the_owned_commit(self):
        self.revs["nixpkgs"] = "f" * 40
        self.rehearse()
        self.candidate = self.assert_refreshed()
        self.advance()
        self.rehearse()
        self.candidate = self.assert_refreshed()
        self.rehearse()  # The newest receipt now proves the ownership.
        self.assertEqual(self.publish()[2]["published"], "false")
        self.assertEqual(len(self.pulls), 1)

    def test_hold_right_after_the_write_does_not_orphan_the_draft(self):
        push = draft.push

        def push_and_hold(*args):
            push(*args)
            self.hold(self.old)

        self.revs["nixpkgs"] = "f" * 40
        self.rehearse()
        with mock.patch.object(draft, "push", push_and_hold):
            self.candidate = self.assert_refreshed()  # With a receipt, but not validated.
        result = self.draft(
            *("dispatch", "--git", self.work, "--candidate", self.candidate),
            *("--target", "26.11", "--record", self.dir / "dispatch.json"),
        )
        self.assertEqual((result[0], self.posts), (1, []))
        self.assertIn("branches", result[1])
        self.git("push", "-q", "origin", f":refs/heads/{draft.HOLD}")
        self.advance()
        self.rehearse()
        self.assert_refreshed()

    def test_active_validation_defers_a_replacement(self):
        self.revs["nixpkgs"] = "f" * 40
        self.rehearse()
        self.validations = [self.validation(status="queued")]
        self.assert_stops("active")

    def test_human_commits_stop(self):
        message = self.git("log", "-1", "--format=%B", self.candidate)
        for arguments in ({}, {"message": message}, {"message": message, "parent": self.old}):
            with self.subTest(arguments=arguments):
                self.human(**arguments)
                self.rehearse()
                self.assert_stops("")
                self.assertNotEqual(self.remote(BRANCH), self.candidate)

    def test_changed_pull_request_stops(self):
        self.revs["nixpkgs"] = "f" * 40
        self.rehearse()
        fork = {"full_name": "fork/repo"}
        for changes in (
            {"state": "closed"},
            {"state": "merged"},
            {"draft": False},
            {"draft": None},
            {"auto_merge": {"merge_method": "squash"}},
            {"base": {"ref": "deploy", "repo": {"full_name": "owner/repo"}}},
            {"head": {"ref": BRANCH, "repo": fork, "sha": self.candidate}},
            {"head": {"ref": BRANCH, "repo": None, "sha": self.candidate}},
            {"id": 1},
        ):
            with self.subTest(changes=changes):
                self.pulls = [self.pull(**changes)]
                self.assert_stops("")
        self.pulls = [self.pull()]
        del self.pulls[0]["auto_merge"]
        self.assert_stops("auto_merge")
        for self.pulls in ([], [self.pull(6, state="closed"), self.pull()]):
            self.assert_stops("without exactly one pull request")

    def test_deleted_branch_with_a_pull_request_stops(self):
        self.git("push", "-q", "origin", f":refs/heads/{BRANCH}")
        for state in ("open", "closed"):
            self.pulls[0]["state"] = state
            self.rehearse()
            self.assert_stops("absent, without exactly one pull request")

    def test_ownership_needs_the_receipt_of_a_successful_trusted_run(self):
        run, [job] = self.runs[9]["run"], self.runs[9]["jobs"]
        [artifact] = self.artifacts["release-draft-9-1"]
        other = {"full_name": "fork/repo"}
        elsewhere = self.git("commit-tree", "-m", "x", f"{self.old}^{{tree}}")
        for record, changes in (
            (run, {"path": ".github/workflows/other.yml"}),
            (run, {"head_branch": "other"}),
            (run, {"head_sha": elsewhere}),
            (run, {"event": "push"}),
            (run, {"run_attempt": 2}),
            (run, {"id": 8}),
            (run, {"repository": other}),
            (run, {"head_repository": other}),
            (job, {"conclusion": "failure"}),
            (job, {"name": "other"}),
            (job, {"run_attempt": 2}),
            (artifact, {"expired": True}),
            (artifact, {"digest": f"sha256:{'0' * 64}"}),
            (artifact, {"workflow_run": {"id": 8, "head_sha": self.old}}),
        ):
            original = dict(record)
            with self.subTest(changes=changes):
                record.update(changes)
                self.rehearse()
                self.assert_stops("")
            record.update(original)
        self.artifacts.clear()
        self.rehearse()
        self.assert_stops("found 0")

    def test_receipt_must_name_this_draft(self):
        original = json.loads((self.dir / "receipt1.json").read_text())
        for changes in (
            {"schema": 2},
            {"runId": 8},
            {"base": "e" * 40},
            {"candidate": "e" * 40},
            {"branch": "automated/release-27.05"},
            {"pull": 6},
            {"pullId": 6},
            {"extra": 1},
        ):
            with self.subTest(changes=changes):
                self.upload(9, json.dumps({**original, **changes}))
                self.rehearse()
                self.assert_stops("receipt")
        self.upload(9, "not JSON")
        self.rehearse()
        self.assert_stops("receipt")

    def test_changes_during_the_checks_stop(self):
        def commit():
            self.human()

        def ready():
            self.pulls[0]["draft"] = False

        self.revs["nixpkgs"] = "f" * 40
        self.rehearse()
        for change in (ready, commit):
            with self.subTest(change=change.__name__):
                # Only after the ownership was proven.
                self.on_api = lambda path: "validate-release.yml/runs" in path and change()
                code, _, outputs = self.publish()
                self.assertEqual((code, outputs, self.posts), (1, {}, []))
                self.assertEqual(self.git("log", "-1", "--format=%an", self.tip()), self.author(change))
                self.pulls[0]["draft"] = True

    def tip(self):
        self.git("fetch", "-q", "origin", BRANCH)
        return "FETCH_HEAD"

    def author(self, change):
        return "t" if change.__name__ == "commit" else draft.BOT[0]


class DispatchTests(DraftCase):
    def setUp(self):
        super().setUp()
        self.candidate = self.published()
        self.posts.clear()
        self.result = self.dir / "dispatch.json"

    def dispatch(self, candidate=None):
        self.result.unlink(missing_ok=True)
        arguments = ("--git", self.work, "--candidate", candidate or self.candidate)
        return self.draft("dispatch", *arguments, "--target", "26.11", "--record", self.result)

    def assert_undispatched(self, message, posts=0, **options):
        self.posts.clear()
        code, err, outputs = self.dispatch(**options)
        self.assertEqual((code, outputs, len(self.posts)), (1, {}, posts), err)
        self.assertIn(message, err)
        self.assertFalse(self.result.exists())

    def test_requests_exactly_one_validation_of_the_candidate(self):
        old = {"created_at": "2026-12-22T11:00:00Z", "status": "completed"}
        self.validations = [self.validation(60, **old)]  # A baseline probe before the draft.
        self.assertEqual(self.dispatch(), (0, "", {"dispatched": "true"}))
        payload = {"ref": "main", "inputs": {"candidate": self.candidate}}
        payload["return_run_details"] = True
        path = f"{API}/actions/workflows/validate-release.yml/dispatches"
        self.assertEqual(self.posts, [(path, payload)])
        expected = {"schema": 1, "repository": "owner/repo", "base": self.old, "target": "26.11"}
        expected.update(candidate=self.candidate, pull=5, validationRunId=70)
        self.assertEqual(json.loads(self.result.read_text()), expected)
        self.assertIn("/runs/70", self.summary.read_text())
        self.assertIn(self.candidate, self.summary.read_text())
        self.assertIn("not validated yet", self.summary.read_text())

    def test_completed_validation_of_another_commit_does_not_cover_the_draft(self):
        for conclusion in ("success", "failure"):
            for other in (self.old, "c" * 40):
                with self.subTest(conclusion=conclusion, other=other):
                    self.posts.clear()
                    done = {"status": "completed", "conclusion": conclusion}
                    self.validations = [self.validation(60, other, **done)]
                    self.assertEqual(self.dispatch(), (0, "", {"dispatched": "true"}))
                    self.assertEqual(len(self.posts), 1)

    def test_ambiguous_validations_stop(self):
        done = {"status": "completed"}
        for changes in (
            {"display_title": "Validate release candidate"},  # The name, without a candidate.
            {"display_title": f"Validate release {self.candidate[:12]}"},
            {"display_title": f"Validate release {self.candidate} "},
            {"display_title": f"validate release {self.candidate}"},
            {"display_title": ""},
            {"display_title": None},
            {"candidate": self.candidate, "head_sha": "e" * 40},
            {"candidate": self.candidate, "head_branch": "other"},
            {"candidate": self.candidate, "event": "push"},
            {"candidate": self.candidate, "path": draft.WORKFLOW},
        ):
            with self.subTest(changes=changes):
                self.validations = [self.validation(60, **done, **changes)]
                self.assert_undispatched("ambiguous")
        self.validations = [self.validation(60, **done)]
        del self.validations[0]["display_title"]
        self.assert_undispatched("display_title")

    def test_incomplete_listing_stops(self):
        self.validations, self.unlisted = [self.validation(60, status="completed")], 1
        self.assert_undispatched("1 of 2")

    def test_an_existing_validation_is_never_repeated(self):
        self.dispatch()
        self.posts.clear()
        for changes in (
            {"status": "queued"},
            {"status": "in_progress"},
            {"status": "completed", "conclusion": "failure"},
            {"status": "completed", "conclusion": "cancelled"},
        ):
            with self.subTest(changes=changes):
                other = self.validation(60, status="completed")
                self.validations = [other, self.validation(candidate=self.candidate, **changes)]
                self.assertEqual(self.dispatch(), (0, "", {"dispatched": "false"}))
                self.assertEqual(self.posts, [])
                self.assertIn("/runs/70", self.summary.read_text())
                self.assertNotIn("/runs/60", self.summary.read_text())

    def test_another_active_validation_is_never_displaced(self):
        for status in ("queued", "pending", "waiting", "requested", "in_progress"):
            for changes in ({}, {"created_at": "2026-12-22T11:00:00Z"}, {"head_sha": "e" * 40}):
                with self.subTest(status=status, changes=changes):
                    self.validations = [self.validation(60, status=status, **changes)]
                    self.assert_undispatched("active")

    def test_live_state_is_checked_first(self):
        self.assert_undispatched("expected", candidate="e" * 40)
        for changes in ({"state": "closed"}, {"draft": False}, {"auto_merge": {}}):
            with self.subTest(changes=changes):
                self.pulls = [self.pull(**changes)]
                self.assert_undispatched("pull request")
        self.pulls = [self.pull()]
        saved = self.artifacts.pop("release-draft-9-1")
        self.assert_undispatched("found 0")
        self.artifacts["release-draft-9-1"] = saved
        self.on_api = lambda path: "/runs?" in path and self.hold(self.old)
        self.assert_undispatched("branches")
        self.on_api = lambda path: None
        self.git("push", "-q", "origin", f":refs/heads/{draft.HOLD}")
        self.git("push", "-q", "origin", f":refs/heads/{BRANCH}")
        self.assert_undispatched("absent")

    def test_lost_answer_is_reported_and_reconciled_later(self):
        def lost(path):
            self.validations = [self.validation(candidate=self.candidate)]
            raise TimeoutError("timed out")

        self.on_post = lost
        self.assert_undispatched("may have been accepted", posts=1)
        self.on_post = lambda path: None
        self.posts.clear()
        self.assertEqual(self.dispatch(), (0, "", {"dispatched": "false"}))
        self.assertEqual(self.posts, [])

    def test_malformed_answers_stop(self):
        for self.answer in (None, [], {}, *({"workflow_run_id": i} for i in ("70", True, 0, None))):
            with self.subTest(answer=self.answer):
                self.assert_undispatched("may have been accepted", posts=1)

    def test_returned_run_must_be_the_requested_one(self):
        for changes in (
            {"path": draft.WORKFLOW},
            {"head_sha": "e" * 40},
            {"head_branch": "other"},
            {"event": "push"},
            {"run_attempt": 2},
            {"repository": {"full_name": "fork/repo"}},
            {"display_title": f"Validate release {'c' * 40}"},
            {"display_title": "Validate release candidate"},
        ):
            with self.subTest(changes=changes):
                self.validations, self.answer = [], {"workflow_run_id": 71}
                other = {**self.validation(71, self.candidate), **changes}
                self.on_post = lambda path, other=other: self.validations.append(other)
                self.assert_undispatched("run 71", posts=1)
        old = {"created_at": "2026-12-22T11:00:00Z", "status": "completed"}
        self.validations, self.answer = [self.validation(60, **old)], {"workflow_run_id": 60}
        self.on_post = lambda path: None
        self.assert_undispatched("60", posts=1)

    def test_lagging_receipt_is_read_again(self):
        saved = self.artifacts.pop("release-draft-9-1")

        def lag(path):
            if "/artifacts?" in path and self.reads.count(path) == 3:
                self.artifacts["release-draft-9-1"] = saved

        self.on_api = lag
        self.assertEqual(self.dispatch(), (0, "", {"dispatched": "true"}))

    def test_lagging_record_is_read_again(self):
        failures = [OSError("HTTP Error 404")] * 2

        def lag(path):
            if path.endswith("/runs/70") and failures:
                raise failures.pop()

        self.on_api = lag
        self.assertEqual(self.dispatch(), (0, "", {"dispatched": "true"}))
        self.assertEqual((failures, len(self.posts)), ([], 1))


class ListingTests(DraftCase):
    """The number of past validation runs must not limit the workflow."""

    def fill(self, count):
        self.reads.clear()
        self.validations = [self.validation(1000 + i, status="completed") for i in range(count)]

    def assert_refused(self, message, reads):
        self.reads.clear()
        with self.assertRaisesRegex(draft.InventoryError, message):
            draft.validations("owner/repo")
        self.assertEqual(len(self.reads), reads)

    def test_every_page_is_read_once(self):
        for count, pages in ((0, 1), (1, 1), (100, 1), (101, 2), (200, 2), (1000, 10)):
            with self.subTest(count=count):
                self.fill(count)
                self.assertEqual(draft.validations("owner/repo"), self.validations)
                expected = [f"{LISTING}&page={number}" for number in range(1, pages + 1)]
                self.assertEqual(self.reads, expected)

    def test_101_past_runs_do_not_stop_the_workflow(self):
        self.fill(101)
        candidate = self.published()
        arguments = ("--git", self.work, "--candidate", candidate, "--target", "26.11")
        result = self.draft("dispatch", *arguments, "--record", self.dir / "dispatch.json")
        self.assertEqual(result, (0, "", {"dispatched": "true"}))

    def test_runs_on_the_second_page_count(self):
        self.fill(101)
        self.validations[-1]["status"] = "in_progress"
        self.rehearse()
        self.assert_stops("active")
        self.validations[-1]["status"] = "completed"
        candidate = self.publish()[2]["candidate"]
        self.validations[-1]["display_title"] = f"Validate release {candidate}"
        arguments = ("--git", self.work, "--candidate", candidate, "--target", "26.11")
        result = self.draft("dispatch", *arguments, "--record", self.dir / "dispatch.json")
        self.assertEqual(result, (0, "", {"dispatched": "false"}))

    def test_incomplete_pages_stop(self):
        for count, unlisted, message, reads in (
            (0, 1, "0 of 1 ", 1),
            (99, 101, "99 of 200 ", 1),  # A short page before the last one.
            (100, 1, "100 of 101 ", 2),  # An empty page must not be read again.
            (101, 1, "101 of 102 ", 2),
            (2, -1, "2 of 1 ", 1),
        ):
            with self.subTest(count=count, unlisted=unlisted):
                self.fill(count)
                self.unlisted = unlisted
                self.assert_refused(message, reads)

    def test_changes_between_pages_stop(self):
        def started():
            self.validations.insert(0, self.validation(70))

        def deleted():
            del self.validations[0]

        def both():  # The count stays, but the last run of the first page moves to the second.
            started()
            del self.validations[-1]

        for change, message in ((started, "changed"), (deleted, "changed"), (both, "duplicate")):
            with self.subTest(change=change.__name__):
                self.fill(101)
                self.on_api = lambda path: path.endswith("&page=2") and change()
                self.assert_refused(message, 2)

    def test_too_many_runs_stop_at_once(self):
        self.fill(1001)
        self.assert_refused("1001 validation runs", 1)

    def test_invalid_count_stops(self):
        for count in (None, "1", True, 1.0):
            page = {"total_count": count, "workflow_runs": [self.validation()]}
            with self.subTest(count=count), mock.patch.object(validate, "api", return_value=page):
                self.assert_refused("count", 0)


class PostTests(unittest.TestCase):
    def test_token_is_not_redirected_and_the_answer_is_bounded(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"id": 1}'
        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "hunter2"}),
            mock.patch.object(draft.urllib.request, "urlopen", return_value=response) as urlopen,
        ):
            self.assertEqual(draft.post("repos/x", {"a": 1}), {"id": 1})
        [request], options = urlopen.call_args
        target = (request.get_method(), request.full_url)
        self.assertEqual(target, ("POST", "https://api.github.com/repos/x"))
        self.assertEqual(json.loads(request.data), {"a": 1})
        self.assertEqual(request.unredirected_hdrs, {"Authorization": "Bearer hunter2"})
        self.assertNotIn("Authorization", request.headers)
        self.assertGreater(options["timeout"], 0)
        response.__enter__.return_value.read.assert_called_once_with(draft.MAX_FILE)


class WorkflowTests(unittest.TestCase):
    """Check the text of the workflow, because the standard library cannot parse YAML."""

    def setUp(self):
        text = (WORKFLOWS / "draft-release.yml").read_text()
        lines = (line.split(" #")[0].rstrip() for line in text.splitlines())
        self.code = "\n".join(line for line in lines if not line.lstrip().startswith("#")) + "\n"
        self.header, jobs = self.code.split("\njobs:\n")
        parts = re.split(r"^  ([\w-]+):\n", jobs, flags=re.M)[1:]
        self.jobs = dict(zip(parts[::2], parts[1::2]))

    def permissions(self, job):
        block = re.search(r"^    permissions:\n((?: {6}.*\n)+)", self.jobs[job], re.M)[1]
        return dict(line.split(": ") for line in block.replace(" " * 6, "").splitlines())

    def test_only_a_plain_serialized_dispatch_starts_it(self):
        self.assertIn("\non:\n  workflow_dispatch:\n\npermissions:\n  contents: read\n\n", self.header)
        self.assertIn("  group: draft-release\n  cancel-in-progress: false\n", self.header)
        for word in ("inputs", "schedule", "pull_request_target", "secrets", "environment:"):
            self.assertNotIn(word, self.code)
        self.assertIn("    if: github.ref == 'refs/heads/main'\n", self.jobs["rehearse"])

    def test_each_job_has_only_its_own_permissions(self):
        self.assertEqual(list(self.jobs), ["rehearse", "publish", "dispatch"])
        self.assertEqual(self.permissions("rehearse"), {"contents": "read"})
        expected = {"contents": "write", "pull-requests": "write", "actions": "read"}
        self.assertEqual(self.permissions("publish"), expected)
        expected = {"contents": "read", "pull-requests": "read", "actions": "write"}
        self.assertEqual(self.permissions("dispatch"), expected)

    def test_nix_never_meets_a_token(self):
        rehearse = self.jobs["rehearse"]
        for word in ("GH_TOKEN", "github.token", "GITHUB_TOKEN"):
            self.assertNotIn(word, rehearse)
        self.assertIn('github-token: ""', rehearse)
        self.assertIn("decision.py", rehearse)
        for job in ("publish", "dispatch"):
            self.assertNotRegex(self.jobs[job], r"nix-installer|\bnix |decision\.py|ref: \$\{\{ needs")
            self.assertEqual(self.jobs[job].count("GH_TOKEN"), 1)
        for text in self.jobs.values():
            self.assertEqual(text.count("actions/checkout@"), 1)
            self.assertIn("ref: ${{ github.sha }}", text)
            self.assertIn("persist-credentials: false", text)

    def test_writers_are_gated(self):
        self.assertIn("ready: ${{ steps.gate.outputs.ready }}", self.jobs["rehearse"])
        self.assertIn("    needs: rehearse\n", self.jobs["publish"])
        self.assertIn("    if: needs.rehearse.outputs.ready == 'true'\n", self.jobs["publish"])
        self.assertIn("    needs: publish\n", self.jobs["dispatch"])
        self.assertIn("    if: needs.publish.outputs.candidate != ''\n", self.jobs["dispatch"])

    def test_job_and_artifact_names_are_the_ones_the_script_expects(self):
        for job, text in self.jobs.items():
            self.assertIn(f"    name: {job}\n", text)
        suffix = "${{ github.run_id }}-${{ github.run_attempt }}"
        uploads = re.findall(r"name: (release-\S+-)\$\{\{ github.run_id", self.code)
        expected = ["release-rehearsal-"] * 2 + ["release-draft-", "release-dispatch-"]
        self.assertEqual(uploads, expected)
        self.assertEqual(self.code.count(suffix), 4)
        self.assertIn("path: ${{ runner.temp }}/receipt.json\n", self.jobs["publish"])
        self.assertIn("retention-days: 90", self.jobs["publish"])

    def test_validation_runs_name_their_candidate(self):
        lines = (WORKFLOWS / "validate-release.yml").read_text().splitlines()
        found = [line for line in lines if line.startswith("run-name:")]
        self.assertEqual(found, ["run-name: Validate release ${{ inputs.candidate }}"])

    def test_actions_are_pinned_and_expressions_never_reach_a_shell(self):
        trusted = (WORKFLOWS / "validate-release.yml").read_text()
        used = re.findall(r"uses: (\S+)", self.code)
        self.assertEqual(len(used), self.code.count("uses:"))
        for action in used:
            self.assertRegex(action, r"@[0-9a-f]{40}$")
            self.assertIn(f"uses: {action} ", trusted)
        blocks = re.findall(r"^( +)run: (.*(?:\n\1  .*|\n)*)", self.code, re.M)
        self.assertGreater(len(blocks), 4)
        for block in blocks:
            self.assertNotIn("${{", block[1])
        self.assertNotRegex(self.code, r"gh pr|gh workflow|merge|git push")


if __name__ == "__main__":
    unittest.main()
