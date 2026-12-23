"""Run: python3 -B -m unittest discover -s tests/release

Offline, on the fake GitHub of test_evidence. Run 7 validated the required hosts and run 20
is the advisory run that follows it.
"""

import contextlib
import hashlib
import io
import json
import re
import unittest
from unittest import mock

# test_validate comes first because it puts scripts/release on sys.path.
from test_validate import ADVISORY, ALPHA, B, BETA, C, D, GAMMA, LAB, MAC, REQUIRED, ROOT
from test_validate import make_evidence, make_manifest
from test_evidence import REPO, EvidenceCase
from test_retry import find, write_rows

import advisory
import validate
from inventory import InventoryError


class AdvisoryCase(EvidenceCase):
    def setUp(self):
        super().setUp()
        self.branches = b"refs/remotes/origin/candidate\n"
        patch = mock.patch.object(validate, "git", lambda *_: self.branches)
        patch.start()
        self.addCleanup(patch.stop)
        self.plan, self.output = self.dir / "advisory", self.dir / "github-output"
        self.summary = self.dir / "summary.md"

    def cli(self, *args, module=validate):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = module.main([str(arg) for arg in args])
        return code, out.getvalue(), err.getvalue()

    def prepare(self, source=7, base=B):
        self.output.unlink(missing_ok=True)
        code, _, err = self.cli(
            "prepare",
            "--repository=owner/repo",
            f"--source={source}",
            f"--base={base}",
            f"--git={self.dir}",
            f"--output={self.plan}",
            f"--github-output={self.output}",
            module=advisory,
        )
        lines = self.output.read_text().splitlines() if self.output.exists() else []
        return code, err, dict(line.split("=", 1) for line in lines)

    def assert_refused(self, message, **options):
        code, err, outputs = self.prepare(**options)
        self.assertEqual((code, outputs), (1, {}), err)
        self.assertIn(message, err)
        self.assertFalse(self.plan.exists())

    def block(self):
        """Replace run 7 by one whose required job was cancelled."""
        self.add_run(self.source, "failure", self.previous, self.report)

    def retry(self):
        """Publish run 9, a targeted retry of a blocked run 7."""
        self.manifest["retry"], _ = validate.reuse(self.manifest, self.folder, self.source)
        self.block()
        self.complete(self.manifest, retry_run_id="7", previous=self.folder)


class PrepareTests(AdvisoryCase):
    def test_matrix_has_exactly_the_advisory_hosts(self):
        self.complete(make_manifest())
        code, err, outputs = self.prepare()
        self.assertEqual((code, err), (0, ""))
        runners = {row["id"]: row["runner"] for row in json.loads(outputs["matrix"])}
        self.assertEqual(runners, {LAB: "ubuntu-24.04", MAC: "macos-15"})
        self.assertEqual(outputs["candidate"], C)
        data = (self.plan / "manifest.json").read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(), outputs["digest"])

    def test_a_blocked_required_run_does_not_stop_the_advice(self):
        self.block()
        code, _, outputs = self.prepare()
        self.assertEqual((code, len(json.loads(outputs["matrix"]))), (0, 2))

    def test_the_source_run_is_checked_before_anything_is_downloaded(self):
        self.complete(make_manifest())
        for fields in (
            {"status": "in_progress"},
            {"conclusion": "cancelled"},
            {"conclusion": "skipped"},
            {"id": 6},
            {"head_sha": C},
            {"head_branch": "other"},
            {"event": "push"},
            {"event": "workflow_run"},
            {"path": ".github/workflows/advise-release.yml"},
            {"repository": {"full_name": "fork/repo"}},
        ):
            with self.subTest(fields=fields), mock.patch.dict(self.record(), fields):
                self.calls.clear()
                self.assert_refused("run")
                self.assertFalse([path for path in self.calls if "artifacts" in path])
        for source in ("", "0", "x", "7;id", "7/../8"):
            with self.subTest(source=source):
                self.assert_refused("not a run ID", source=source)
        self.assert_refused("run record", base=C)  # main moved since then.

    def test_source_jobs_and_report_must_describe_a_full_run(self):
        self.complete(make_manifest())
        saved = json.dumps(self.hub["runs"][7]["jobs"])
        for change in (
            lambda jobs: find(jobs, "plan").update(conclusion="failure"),
            lambda jobs: find(jobs, "plan").update(run_attempt=1),
            lambda jobs: jobs.remove(find(jobs, "aggregate")),
            lambda jobs: jobs.append({**find(jobs, ALPHA), "name": f"validate {LAB}"}),
        ):
            jobs = self.hub["runs"][7]["jobs"] = json.loads(saved)
            change(jobs)
            self.assert_refused("job")
        self.hub["runs"][7]["jobs"] = json.loads(saved)
        self.forge_report(lambda report: report.update(retry={}))
        self.assert_refused("itself a retry")

    def test_missing_tampered_or_old_plans_are_refused(self):
        self.complete(make_manifest())
        name = self.names["plan"]
        records = self.hub["artifacts"].pop(name)
        self.assert_refused("found 0")
        self.hub["artifacts"][name] = records
        with mock.patch.dict(records[0], digest=f"sha256:{'0' * 64}"):
            self.assert_refused("expected digest")
        self.forge_report(lambda report: report.update(manifest="0" * 64))
        self.assert_refused("expected digest")
        self.forge_plan(lambda manifest: manifest.update(schema=1))
        self.assert_refused("unsupported schema")

    def test_candidate_must_be_the_planned_commit_on_a_branch_here(self):
        self.complete(make_manifest())
        self.branches = b""
        self.assert_refused("not on a branch")
        self.branches = b"refs/remotes/origin/candidate\n"
        self.hub["sides"][C] = {**self.hub["sides"][C], "tree": "a" * 40}
        self.assert_refused("identity")

    def test_a_retry_has_nothing_to_advise(self):
        self.retry()
        code, err, outputs = self.prepare(source=9)
        self.assertEqual((code, err, outputs["matrix"]), (0, "", "[]"))

    def test_no_advisory_hosts_give_an_empty_matrix(self):
        manifest = make_manifest()
        for inventory in manifest["inventories"].values():
            inventory["hosts"] = inventory["hosts"][:3]
            inventory["enumerated"].update(
                nixosConfigurations=["alpha", "beta", "gamma"], darwinConfigurations=[]
            )
        manifest["scope"]["advisory"] = []
        self.complete(manifest)
        code, _, outputs = self.prepare()
        self.assertEqual((code, outputs["matrix"]), (0, "[]"))


class ReportTests(AdvisoryCase):
    def ready(self, source=7):
        """Prepare run 20 and publish the records of its successful advisory jobs."""
        code, err, self.outputs = self.prepare(source)
        self.assertEqual((code, err), (0, ""))
        self.source_id, self.rows = source, self.dir / "advisory-rows"
        manifest = json.loads((self.plan / "manifest.json").read_text())
        write_rows(self.rows, make_evidence(manifest, self.outputs["digest"], "advisory"))
        runners = {row["id"]: row["runner"] for row in json.loads(self.outputs["matrix"])}
        names = {"prepare": "ubuntu-24.04", "report": "ubuntu-24.04"}
        names.update({f"advise {row_id}": runner for row_id, runner in runners.items()})
        jobs = [
            {
                "name": name,
                "status": "completed",
                "conclusion": "success",
                "head_sha": B,
                "run_id": 20,
                "run_attempt": 1,
                "labels": [runner],
                "html_url": f"https://github.com/owner/repo/{index}",
            }
            for index, (name, runner) in enumerate(names.items())
        ]
        jobs[1].update(status="in_progress", conclusion=None)
        self.hub["runs"][20] = {"run": {"run_attempt": 1}, "jobs": jobs}
        self.calls.clear()

    def advice(self, name):
        return next(j for j in self.hub["runs"][20]["jobs"] if j["name"] == f"advise {name}")

    def finish(self, **changes):
        options = {
            "repository": "owner/repo",
            "source": self.source_id,
            "base": B,
            "run-id": 20,
            "run-attempt": 1,
            "digest": self.outputs["digest"],
            "manifest": self.plan / "manifest.json",
            "evidence": self.rows,
            "output": self.dir / "advisory-report.json",
            "summary": self.summary,
            **changes,
        }
        self.summary.unlink(missing_ok=True)
        arguments = (f"--{key}={value}" for key, value in options.items())
        code, _, _ = self.cli("report", *arguments, module=advisory)
        return code, json.loads(options["output"].read_text())

    def assert_failed(self, message, **changes):
        code, report = self.finish(**changes)
        self.assertEqual((code, report["status"]), (1, "failed"))
        self.assertIn(message, "\n".join(report["reasons"]))
        self.assertIn("Advisory builds: failed", self.summary.read_text())
        return report

    def test_success_names_every_host_and_authorizes_nothing(self):
        self.complete(make_manifest())
        self.ready()
        code, report = self.finish()
        self.assertEqual((code, report["status"], report["reasons"]), (0, "passed", []))
        found = {host["id"]: host["conclusion"] for host in report["hosts"]}
        self.assertEqual(found, dict.fromkeys(ADVISORY, "success"))
        self.assertEqual(report["authorization"], "none")
        text = self.summary.read_text()
        for value in (*ADVISORY, C, "actions/runs/7", "delays or blocks no release"):
            self.assertIn(value, text)
        for row_id in REQUIRED:
            self.assertNotIn(row_id, text)

    def test_cancelled_and_failed_hosts_are_reported_by_name(self):
        self.complete(make_manifest())
        self.ready()
        path = self.rows / f"row-{MAC}.json"
        path.unlink()
        for conclusion in ("cancelled", "failure", "timed_out", None):
            with self.subTest(conclusion=conclusion):
                self.advice(MAC)["conclusion"] = conclusion
                report = self.assert_failed(f"{MAC}: 0 evidence rows")
                found = {host["id"]: host["conclusion"] for host in report["hosts"]}
                self.assertEqual(found, {LAB: "success", MAC: conclusion or "unknown"})
                self.assertIn(f"`{MAC}`: {conclusion or 'unknown'}", self.summary.read_text())
        # The verdict of the required run does not depend on any of this.
        self.assertTrue(self.verify())

    def test_a_failed_check_of_a_manual_linux_host_is_reported(self):
        self.complete(make_manifest())
        self.ready()
        path = self.rows / f"row-{LAB}.json"
        document = json.loads(path.read_text())
        document["checks"]["build"].update(status="failed", error="x")
        validate.write_json(path, document)
        self.assert_failed(f"{LAB}: build is 'failed'")

    def test_only_this_runs_advisory_evidence_counts(self):
        self.complete(make_manifest())
        self.ready()
        path = self.rows / f"row-{LAB}.json"
        original = json.loads(path.read_text())
        for message, fields in (
            ("manifest does not match", {"manifest": "0" * 64}),
            ("scope does not match", {"scope": "required"}),
            (f"unknown row '{ALPHA}'", {"id": ALPHA}),
            ("outPath does not match", {"outPath": None}),
        ):
            with self.subTest(fields=fields):
                validate.write_json(path, {**original, **fields})
                self.assert_failed(message)
        validate.write_json(path, original)
        for message, fields in (
            ("labels", {"labels": ["self-hosted"]}),
            ("run_attempt", {"run_attempt": 2}),
            ("head_sha", {"head_sha": C}),
            ("found 0", {"name": f"advise {BETA}"}),
            ("unexpected job", {"name": f"advise {BETA}"}),
        ):
            with self.subTest(fields=fields), mock.patch.dict(self.advice(LAB), fields):
                self.assert_failed(message)

    def test_a_failed_prepare_job_still_gives_a_report(self):
        self.complete(make_manifest())
        self.ready()
        report = self.assert_failed("prepare", digest="", manifest=self.dir / "absent")
        self.assertEqual(report["hosts"], [])

    def test_another_source_base_or_manifest_is_refused(self):
        self.complete(make_manifest())
        self.ready()
        for change in ({"source": 8}, {"base": D}, {"repository": "fork/repo"}):
            with self.subTest(change=change):
                self.assert_failed("expected", **change)
        self.assert_failed("digest", digest="0" * 64)

    def test_unavailable_records_leave_the_hosts_unknown(self):
        self.complete(make_manifest())
        self.ready()
        with mock.patch.object(validate, "api", side_effect=OSError("down")):
            report = self.assert_failed("down")
        self.assertEqual({host["conclusion"] for host in report["hosts"]}, {"unknown"})

    def test_a_retry_is_reported_as_skipped(self):
        self.retry()
        self.ready(source=9)
        code, report = self.finish()
        self.assertEqual((code, report["status"], report["hosts"]), (0, "skipped", []))
        self.assertIn("run 7", self.summary.read_text())
        self.assertEqual(self.calls, [])

    def test_no_advisory_hosts_are_reported_as_none(self):
        self.complete(make_manifest())
        self.ready()
        rows = mock.patch.object(validate, "scoped", return_value={})
        with rows:  # GitHub also lists the skipped job of an empty matrix.
            code, report = self.finish()
        self.assertEqual((code, report["status"], report["hosts"]), (0, "none", []))

    def test_an_advisory_run_is_never_release_evidence(self):
        self.complete(make_manifest())
        self.ready()
        run = {**self.record(), "id": 20, "run_attempt": 1, "event": "workflow_run"}
        self.hub["runs"][20]["run"] = {**run, "path": advisory.WORKFLOW}
        with self.assertRaisesRegex(InventoryError, "run record"):
            self.verify(run_id=20)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / advisory.WORKFLOW).read_text()
        self.required = (ROOT / validate.WORKFLOW).read_text()
        parts = re.split(r"^  ([\w-]+):\n", self.text.split("\njobs:\n")[1], flags=re.M)[1:]
        self.jobs = dict(zip(parts[::2], parts[1::2]))

    def test_it_follows_the_completed_required_workflow(self):
        triggers = re.search(r"^on:\n(.*?)^\S", self.text, re.M | re.S)[1]
        found = re.findall(r"^  (\w+):", triggers, re.M)
        self.assertEqual(found, ["workflow_run", "workflow_dispatch"])
        name = re.search(r"^name: (.*)", self.required, re.M)[1]
        for line in (f"workflows: [{name}]", "types: [completed]", "branches: [main]"):
            self.assertIn(f"    {line}\n", triggers)
        # The required workflow neither starts nor awaits it.
        self.assertNotRegex(self.required, r"gh workflow|uses: \./|macos")

    def test_only_trusted_sources_start_it(self):
        condition = self.jobs["prepare"].split("    steps:\n")[0]
        for part in (
            "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)",
            "github.event.workflow_run.event == 'workflow_dispatch'",
            "github.event.workflow_run.head_branch == github.event.repository.default_branch",
            "github.event.workflow_run.head_repository.full_name == github.repository",
        ):
            self.assertIn(part, condition)
        # Everything else about the source run is read again from the API.
        used = set(re.findall(r"github\.event\.workflow_run\.(\w+)", self.text))
        self.assertEqual(used, {"event", "head_branch", "head_repository", "id"})

    def test_read_only_pinned_and_credential_free(self):
        self.assertIsNone(re.search(r":\s*write", self.text))
        self.assertEqual(self.text.split("\njobs:\n")[0].count("contents: read"), 1)
        for word in ("secrets.", "sudo", "cachix", "actions/cache", "git push", "environment:"):
            self.assertNotIn(word, self.text)
        checkouts = self.text.count("uses: actions/checkout@")
        self.assertEqual(self.text.count("persist-credentials: false"), checkouts)
        pattern = r"uses: (\S+@[0-9a-f]{40} # v\S+)"
        pins = re.findall(pattern, self.text)
        self.assertEqual(len(pins), self.text.count("uses:"))
        self.assertLessEqual(set(pins), set(re.findall(pattern, self.required)))

    def test_shell_never_interpolates_expressions(self):
        blocks = re.findall(r"^( +)run: (.*(?:\n\1  .*)*)", self.text, re.M)
        self.assertEqual(len(blocks), 3)
        for block in blocks:
            self.assertNotIn("${{", block[1])

    def test_the_token_and_the_candidate_never_share_a_job(self):
        self.assertEqual(set(self.jobs), {"prepare", "advise", "report"})
        for name, text in self.jobs.items():
            builds = name == "advise"
            with self.subTest(name=name):
                self.assertEqual("github.token" not in text, builds)
                self.assertEqual("actions: read" not in text, builds)
                self.assertEqual("nix-installer-action@" in text, builds)
                self.assertEqual("path: candidate" in text, builds)
                self.assertIn("ref: ${{ github.sha }}\n          path: trusted", text)
        build = self.jobs["advise"]
        self.assertIn("ref: ${{ needs.prepare.outputs.candidate }}\n", build)
        self.assertIn("determinate: false", build)
        self.assertIn('github-token: ""', build)
        self.assertIn("--scope=advisory", build)

    def test_every_outcome_is_reported_and_an_empty_matrix_is_skipped(self):
        self.assertIn("if: needs.prepare.outputs.matrix != '[]'\n", self.jobs["advise"])
        self.assertIn("name: advise ${{ matrix.id }}\n", self.jobs["advise"])
        self.assertIn("fail-fast: false\n", self.jobs["advise"])
        report = self.jobs["report"]
        self.assertIn("needs: [prepare, advise]\n", report)
        self.assertIn("if: always() && needs.prepare.result != 'skipped'\n", report)

    def test_only_json_is_uploaded(self):
        pattern = r"uses: actions/upload-artifact@.*\n(?: {8,}.*\n)*? +path: (.*)"
        names = ("plan/manifest.json", "row/row-*.json", "report.json")
        expected = [f"${{{{ runner.temp }}}}/{name}" for name in names]
        self.assertEqual(re.findall(pattern, self.text), expected)
        # evidence.py only accepts names that start with "release-".
        uploads = re.findall(r"upload-artifact@.*\n +with:\n +name: (\S+)", self.text)
        self.assertEqual(len(uploads), 3)
        for name in uploads:
            self.assertTrue(name.startswith("advisory-"), name)


if __name__ == "__main__":
    unittest.main()
