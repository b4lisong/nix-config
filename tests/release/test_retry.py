"""Run: python3 -B -m unittest discover -s tests/release

The fixture replays a real pattern: two required hosts passed, the job of the third was
cancelled without evidence, and the aggregate job failed. Run 7 attempt 2 is the previous full run
and run 9 attempt 1 retries it.
"""

import copy
import json
import re
from unittest import mock

import validate
from inventory import InventoryError
from test_inventory import evidence, host
from test_validate import ALPHA, B, BETA, C, D, GAMMA, LAB, MAC, REQUIRED, ROOT, TempCase
from test_validate import deployment_hosts, make_evidence, make_github, make_manifest

FULL = "without retry_run_id"


def find(jobs, row_id):
    return next(job for job in jobs if job["name"] in (row_id, f"validate {row_id}"))


def write_rows(directory, documents):
    for document in documents:
        directory.mkdir(exist_ok=True)
        validate.write_json(directory / f"row-{document['id']}.json", document)


class RetryCase(TempCase):
    def setUp(self):
        super().setUp()
        self.previous = make_manifest()
        self.folder = self.dir / "previous"
        for name in ("plan", "report"):
            (self.folder / name).mkdir(parents=True)
        path = self.folder / "plan/manifest.json"
        digest = validate.write_json(path, self.previous)
        documents = make_evidence(self.previous, digest)
        self.originals = {d["id"]: d for d in documents if d["id"] != GAMMA}
        write_rows(self.dir / "old-rows", self.originals.values())
        github = make_github(self.previous)
        find(github["jobs"], GAMMA)["conclusion"] = "cancelled"
        # The report comes from the real aggregator, not from a hand-written fixture.
        code, self.report = self.aggregate(
            github,
            manifest=path,
            digest=digest,
            evidence=self.dir / "old-rows",
            output=self.folder / "report/report.json",
        )
        self.assertEqual((code, self.report["status"]), (1, "blocked"))
        self.assertNotIn("retry", self.report)
        find(github["jobs"], "aggregate").update(status="completed", conclusion="failure")
        run = {**github["run"], "status": "completed"}
        self.source = {"run": run, "jobs": github["jobs"]}
        self.manifest = make_manifest()
        self.manifest["createdAt"] = "2026-01-02T00:00:00+00:00"
        self.manifest["identity"].update(runId=9, runAttempt=1)

    def aggregate(self, state, **changes):
        options = {"repository": "owner/repo", "base": B, "candidate": C}
        options.update({"run-id": 7, "run-attempt": 2})
        options.update({k.replace("_", "-"): v for k, v in changes.items()})
        with mock.patch.object(validate, "github_state", return_value=state):
            code, _, _ = self.cli("aggregate", *(f"--{k}={v}" for k, v in options.items()))
        return code, json.loads(options["output"].read_text())


class SelectTests(RetryCase):
    def select(self):
        return validate.select(self.manifest, self.previous, self.report, self.source)

    def rejects(self, message, change):
        """Apply change to this case, expect a rejection, and undo the change."""
        names = ("manifest", "previous", "report", "source")
        saved = {name: copy.deepcopy(getattr(self, name)) for name in names}
        change()
        with self.assertRaisesRegex(InventoryError, message):
            self.select()
        vars(self).update(saved)

    def test_passing_hosts_are_reused_unchanged_and_the_cancelled_one_is_not(self):
        self.assertEqual(self.select(), self.originals)
        self.assertEqual({d["runId"] for d in self.select().values()}, {7})

    def test_hosts_without_a_successful_job_are_built_again(self):
        job = find(self.source["jobs"], ALPHA)
        for conclusion in ("failure", "cancelled", "skipped", "timed_out", None):
            with self.subTest(conclusion=conclusion):
                job["conclusion"] = conclusion
                self.assertEqual(set(self.select()), {BETA})
        self.source["jobs"].remove(job)
        self.assertEqual(set(self.select()), {BETA})

    def test_successful_job_without_a_row_is_built_again(self):
        self.report["rows"] = [d for d in self.report["rows"] if d["id"] != ALPHA]
        self.assertEqual(set(self.select()), {BETA})

    def test_changed_inputs_reject(self):
        def check(name, *path, value):
            def change():
                target = self.manifest
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value

            with self.subTest(path=path):
                self.rejects(f"changed since the previous run: {name};.*{FULL}", change)

        for key in ("repository", "branch", "deploy"):
            check(key, "identity", key, value="other")
        for side in ("base", "candidate"):
            for key in validate.SIDE:
                check(side, "identity", side, key, value="other")
            check("inventories", "inventories", side, value=evidence(host("alpha")))
        check("smoke", "smoke", value=[])
        # A host that only now became required has no evidence that could be reused.
        check("scope", "scope", value={"required": [*REQUIRED, LAB], "advisory": [MAC]})

    def test_untrustworthy_rows_reject(self):
        rows = {
            "schema": 1,
            "scope": "advisory",
            "manifest": "0" * 64,
            "runId": 6,
            "runAttempt": 1,
            "runner": "self-hosted",
            "drvPath": None,
            "outPath": None,
            "checks": {},
        }
        for field, value in rows.items():
            with self.subTest(field=field):
                self.rejects(ALPHA, lambda: self.report["rows"][0].update({field: value}))
        failed = {"status": "failed", "seconds": 1, "error": "x"}
        for message, change in (
            ("build is 'failed'", lambda r: r[0]["checks"].update(build=failed)),
            ("expected exactly", lambda r: r[0].update(ready=True)),
            ("duplicate or unknown", lambda r: r.append(copy.deepcopy(r[0]))),
            ("duplicate or unknown", lambda r: r[0].update(id="ghost")),
            ("duplicate or unknown", lambda r: r[0].update(id=LAB)),
        ):
            with self.subTest(message=message):
                self.rejects(message, lambda: change(self.report["rows"]))

    def test_contradictory_or_ambiguous_jobs_reject(self):
        for name, fields in (
            (ALPHA, {"labels": ["self-hosted"]}),
            (ALPHA, {"run_attempt": 1}),
            (ALPHA, {"run_id": 6}),
            (ALPHA, {"head_sha": C}),
            (ALPHA, {"status": "in_progress"}),
            (ALPHA, {"name": f"validate {BETA}"}),
            (ALPHA, {"name": "validate ghost"}),
            ("plan", {"conclusion": "failure"}),
            ("plan", {"run_attempt": 1}),
            ("aggregate", {"conclusion": "success"}),
        ):
            with self.subTest(name=name, fields=fields):
                self.rejects("job", lambda: find(self.source["jobs"], name).update(fields))
        for name in ("plan", "aggregate"):
            with self.subTest(missing=name):
                jobs = self.source["jobs"]
                self.rejects("job", lambda: jobs.remove(find(jobs, name)))

    def test_only_the_latest_attempt_of_a_completed_run_counts(self):
        for fields in (
            {"status": "in_progress"},
            {"run_attempt": 3},
            {"id": 6},
            {"head_sha": C},
            {"event": "push"},
            {"path": ".github/workflows/other.yml"},
            {"repository": {"full_name": "fork/repo"}},
        ):
            with self.subTest(fields=fields):
                self.rejects("run", lambda: self.source["run"].update(fields))

    def test_report_must_be_blocked_and_match_its_plan(self):
        for status in ("validated", "unverified"):
            self.rejects(FULL, lambda: self.report.update(status=status))
        self.rejects("does not match", lambda: self.report.update(identity=None))

    def test_retries_are_never_chained(self):
        self.rejects("itself a retry", lambda: self.previous.update(retry={}))
        self.rejects("itself a retry", lambda: self.report.update(retry={}))

    def test_nothing_to_reuse_or_nothing_to_build_is_an_actionable_error(self):
        self.rejects(f"nothing to reuse.*{FULL}", lambda: self.report.update(rows=[]))
        digest = self.report["manifest"]
        self.report["rows"] = make_evidence(self.previous, digest)
        find(self.source["jobs"], GAMMA)["conclusion"] = "success"
        self.rejects(f"no host left.*{FULL}", lambda: None)


class FlowTests(RetryCase):
    """Run plan and aggregate through the command line."""

    def setUp(self):
        super().setUp()
        validate.write_json(self.folder / "source.json", self.source)
        validate.write_json(self.dir / "identity.json", self.manifest["identity"])

    def plan(self, retry="7", name="plan"):
        def run(command, directory, log, allowed=None):
            if "emit" in command:
                return json.dumps(self.manifest["inventories"][directory.name]).encode()
            return b"" if "check" in command else json.dumps(deployment_hosts()).encode()

        output = self.dir / f"{name}-output"
        with mock.patch.object(validate, "run", side_effect=run):
            with mock.patch.object(validate, "check_checkout"):
                code, _, err = self.cli(
                    "plan",
                    f"--identity={self.dir / 'identity.json'}",
                    f"--base={self.dir / 'base'}",
                    f"--candidate={self.dir / 'candidate'}",
                    f"--output={self.dir / name}",
                    f"--github-output={output}",
                    f"--retry-run-id={retry}",
                    f"--previous={self.folder}",
                )
        lines = output.read_text().splitlines() if output.exists() else []
        return code, err, dict(line.split("=", 1) for line in lines)

    def prepare(self, change=None):
        """Plan the retry and return the GitHub state of a run that built only GAMMA."""
        code, err, outputs = self.plan()
        self.assertEqual((code, err), (0, ""))
        self.path, self.digest = self.dir / "plan/manifest.json", outputs["digest"]
        if change:
            manifest = json.loads(self.path.read_text())
            change(manifest)
            self.digest = validate.write_json(self.path, manifest)
        self.documents = make_evidence(self.manifest, self.digest)
        for document in self.documents:
            document.update(runId=9, runAttempt=1)
        write_rows(self.dir / "rows", [d for d in self.documents if d["id"] == GAMMA])
        github = make_github(self.manifest)
        github["run"].update(id=9, run_attempt=1)
        for job in github["jobs"]:
            job.update(run_id=9, run_attempt=1)
        self.all_jobs = github["jobs"]
        skipped = [find(self.all_jobs, row_id) for row_id in (ALPHA, BETA)]
        github["jobs"] = [job for job in self.all_jobs if job not in skipped]
        github["source"] = self.source
        return github

    def finish(self, state, **changes):
        options = {
            "run_id": 9,
            "run_attempt": 1,
            "manifest": self.path,
            "digest": self.digest,
            "evidence": self.dir / "rows",
            "output": self.dir / "report.json",
            "retry_run_id": "7",
            "previous": self.folder,
        }
        return self.aggregate(state, **{**options, **changes})

    def assert_blocked(self, message, github, **changes):
        code, report = self.finish(github, **changes)
        self.assertEqual((code, report["status"]), (1, "blocked"))
        self.assertIn(message, "\n".join(report["reasons"]))

    def test_plan_builds_only_the_missing_host(self):
        code, err, outputs = self.plan()
        self.assertEqual((code, err), (0, ""))
        matrix = json.loads(outputs["matrix"])
        self.assertEqual(matrix, [{"id": GAMMA, "runner": "ubuntu-24.04"}])
        path = self.dir / "plan/manifest.json"
        retry = validate.load_manifest(path, outputs["digest"])["retry"]
        self.assertEqual((retry["runId"], retry["runAttempt"]), (7, 2))
        self.assertEqual(retry["manifest"], self.report["manifest"])
        self.assertEqual(retry["reused"], [ALPHA, BETA])

    def test_plan_without_a_retry_ignores_previous_evidence(self):
        code, _, outputs = self.plan(retry="")
        self.assertEqual((code, len(json.loads(outputs["matrix"]))), (0, 3))
        self.assertNotIn("retry", json.loads((self.dir / "plan/manifest.json").read_text()))

    def test_plan_rejects_other_tampered_or_missing_sources(self):
        self.assertEqual(self.plan(retry="8", name="other")[0], 1)
        for name in ("plan/manifest.json", "report/report.json", "source.json"):
            path = self.folder / name
            original = path.read_bytes()
            with self.subTest(missing=name):
                path.unlink()
                code, _, outputs = self.plan(name=f"missing-{path.stem}")
                self.assertEqual((code, outputs), (1, {}))
            path.write_bytes(original)
        path = self.folder / "plan/manifest.json"
        path.write_bytes(path.read_bytes() + b"\n")
        code, err, _ = self.plan(name="tampered")
        self.assertEqual(code, 1)
        self.assertIn("expected digest", err)

    def test_retry_validates_and_keeps_the_original_attribution(self):
        github = self.prepare()
        code, report = self.finish(github, summary=self.dir / "summary.md")
        self.assertEqual((code, report["status"], report["reasons"]), (0, "validated", []))
        self.assertEqual([(d["id"], d["runId"]) for d in report["rows"]], [(GAMMA, 9)])
        retry = report["retry"]
        self.assertEqual({d["id"]: d for d in retry["rows"]}, self.originals)
        self.assertEqual(set(retry["jobs"]), {ALPHA, BETA})
        self.assertEqual([item["id"] for item in report["onDevice"]], [LAB, MAC])
        text = (self.dir / "summary.md").read_text()
        built, reused = re.findall(r"^- (?:assigned|reused).*", text, re.M)
        self.assertIn(GAMMA, built)
        self.assertNotIn(ALPHA, built)
        self.assertIn("actions/runs/7/attempts/2", reused)
        for row_id in (ALPHA, BETA):
            self.assertIn(row_id, reused)

    def test_offline_retry_is_never_validated(self):
        github = self.prepare()
        validate.write_json(self.dir / "github.json", github)
        code, report = self.finish(None, github=self.dir / "github.json")
        self.assertEqual((code, report["status"]), (3, "unverified"))

    def test_request_must_match_the_manifest(self):
        github = self.prepare()
        for value in ("", "8"):
            self.assert_blocked("expected run", github, retry_run_id=value)
        self.assert_blocked("not a run ID", github, retry_run_id="7;x")

    def test_the_split_between_built_and_reused_is_exact(self):
        github = self.prepare()
        jobs = github["jobs"]
        github["jobs"] = self.all_jobs
        self.assert_blocked(f"unexpected job 'validate {ALPHA}'", github)
        github["jobs"] = [job for job in jobs if job["name"] != f"validate {GAMMA}"]
        self.assert_blocked(f"job validate {GAMMA}: found 0", github)
        github["jobs"] = jobs
        self.assert_blocked(f"{GAMMA}: 0 evidence", github, evidence=self.dir / "absent")
        write_rows(self.dir / "rows", self.documents[:1])
        self.assert_blocked(f"unknown row '{ALPHA}'", github)

    def test_a_retry_record_that_differs_from_the_source_blocks(self):
        github = self.prepare(lambda m: m["retry"].update(report="0" * 64))
        self.assert_blocked("retry record", github)

    def test_malformed_retry_records_block(self):
        self.prepare()
        cases = ([], REQUIRED, ["ghost"], [BETA, ALPHA], [ALPHA, ALPHA], [ALPHA, LAB])
        for reused in cases:
            with self.subTest(reused=reused):
                manifest = json.loads(self.path.read_text())
                manifest["retry"]["reused"] = reused
                digest = validate.write_json(self.dir / "bad.json", manifest)
                with self.assertRaisesRegex(InventoryError, "reused"):
                    validate.load_manifest(self.dir / "bad.json", digest)

    def test_source_is_verified_again_after_the_builds(self):
        github = self.prepare()
        run = self.source["run"]
        run.update(run_attempt=3)
        self.assert_blocked("run record", github)
        run.update(run_attempt=2, status="in_progress")
        self.assert_blocked("not completed", github)
        run.update(status="completed")
        find(self.source["jobs"], ALPHA)["conclusion"] = "failure"
        self.assert_blocked("retry record", github)
        find(self.source["jobs"], ALPHA)["conclusion"] = "success"
        github["refs"]["deploy"] = C
        self.assert_blocked("deploy moved", github)
        github["refs"]["deploy"] = D
        path = self.folder / "report/report.json"
        path.write_bytes(path.read_bytes() + b"\n")
        self.assert_blocked("retry record", github)
        path.unlink()
        self.assert_blocked("No such file", github)

    def test_a_reused_host_cannot_be_built(self):
        self.prepare()
        code, _, err = self.cli(
            "build",
            f"--manifest={self.path}",
            f"--digest={self.digest}",
            f"--id={ALPHA}",
            "--runner=ubuntu-24.04",
            "--base=b",
            "--candidate=c",
            f"--output={self.dir / 'row'}",
        )
        self.assertEqual(code, 1)
        self.assertIn("unknown row", err)

    def live_api(self, *changes):
        """Mock the API; each read of the source run applies the next of changes."""
        repository, paths = "repos/owner/repo", []
        records = iter([{**self.source["run"], **fields} for fields in changes])

        def api(path):
            paths.append(path)
            if path == repository:
                return {"default_branch": "main"}
            if path.startswith(f"{repository}/git/ref/heads/"):
                return {"object": {"sha": B if path.endswith("/main") else D}}
            if path.endswith("/jobs?per_page=100"):
                return {"total_count": 5, "jobs": self.source["jobs"]}
            if path == f"{repository}/actions/runs/7":
                return next(records)
            self.assertEqual(path, f"{repository}/actions/runs/9/attempts/1")
            return {"id": 9}

        return paths, mock.patch.object(validate, "api", side_effect=api)

    def test_live_source_is_read_again_after_its_jobs(self):
        run = "repos/owner/repo/actions/runs/7"
        paths, patch = self.live_api({"updated_at": "old"}, {"updated_at": "new"})
        with patch:
            source = validate.github_source("owner/repo", 7)
        refreshed = {**self.source["run"], "updated_at": "new"}
        self.assertEqual(source, {"run": refreshed, "jobs": self.source["jobs"]})
        self.assertEqual(paths, [run, f"{run}/attempts/2/jobs?per_page=100", run])

    def test_live_source_must_be_completed_before_its_jobs_are_read(self):
        for status in ("queued", "in_progress"):
            with self.subTest(status=status):
                paths, patch = self.live_api({"status": status}, {})
                with patch, self.assertRaisesRegex(InventoryError, "not completed"):
                    validate.github_source("owner/repo", 7)
                self.assertEqual(paths, ["repos/owner/repo/actions/runs/7"])

    def test_live_source_superseded_between_reads_rejects(self):
        for fields in (
            {"run_attempt": 3},
            {"run_attempt": 3, "status": "in_progress"},
            {"status": "queued"},
            {"status": "in_progress"},
        ):
            with self.subTest(fields=fields):
                _, patch = self.live_api({}, fields)
                with patch, self.assertRaisesRegex(InventoryError, "superseded"):
                    validate.github_source("owner/repo", 7)

    def test_live_state_reads_the_refs_last(self):
        paths, patch = self.live_api({}, {})
        with patch:
            state = validate.github_state(self.manifest["identity"], 7)
        self.assertEqual(state["source"], self.source)
        self.assertEqual(state["refs"], {"branch": "main", "head": B, "deploy": D})
        refs = [f"repos/owner/repo/git/ref/heads/{name}" for name in ("main", "deploy")]
        self.assertEqual(paths[-3:], ["repos/owner/repo", *refs])


class RetryWorkflowTests(TempCase):
    def setUp(self):
        super().setUp()
        text = (ROOT / validate.WORKFLOW).read_text()
        self.text = text
        self.steps = re.split(r"^      - name: ", text.split("\njobs:\n")[1], flags=re.M)

    def test_input_is_optional_and_reaches_only_validating_steps(self):
        block = re.search(r"^      retry_run_id:\n((?:        .*\n)+)", self.text, re.M)[1]
        self.assertIn("required: false", block)
        self.assertIn('default: ""', block)
        raw = [step for step in self.steps if "inputs.retry_run_id" in step]
        self.assertEqual(len(raw), 2)
        for step, command in zip(raw, ("preflight", "aggregate")):
            self.assertIn(f"validate.py {command}", step)
            self.assertIn("RETRY_RUN_ID: ${{ inputs.retry_run_id }}", step)

    def test_no_step_that_uses_the_candidate_gets_a_token(self):
        for step in self.steps:
            if "validate.py plan" in step or "validate.py build" in step:
                self.assertNotIn("github.token", step)
        for step in (s for s in self.steps if "github-token: ${{ github.token }}" in s):
            self.assertIn("uses: actions/download-artifact@", step)

    def test_previous_artifacts_use_only_validated_names(self):
        steps = [step for step in self.steps if "run-id: " in step]
        self.assertEqual(len(steps), 4)
        for index, step in enumerate(steps):
            outputs = ("steps.request" if index < 2 else "needs.plan") + ".outputs"
            kind = ("plan", "report")[index % 2]
            run = f"${{{{ {outputs}.retry_run_id }}}}"
            name = f"release-{kind}-{run}-${{{{ {outputs}.retry_attempt }}}}"
            for line in (f"name: {name}", f"run-id: {run}", f"previous/{kind}"):
                self.assertIn(f"{line}\n", step)
            self.assertIn(f"if: {outputs}.retry_run_id != ''\n", step)
        # plan fetches them before the candidate is even checked out.
        candidate = next(s for s in self.steps if s.startswith("Check out the candidate"))
        self.assertLess(self.steps.index(steps[1]), self.steps.index(candidate))
