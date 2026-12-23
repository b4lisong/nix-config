"""Run: python3 -B -m unittest discover -s tests/release

Everything is offline: a dictionary stands in for GitHub. The reports in it come from the
real aggregator. Run 7 attempt 2 is a full run; run 9 attempt 1 retries a blocked run 7.
"""

import contextlib
import copy
import hashlib
import io
import json
import os
import re
import struct
import urllib.request
import warnings
import zipfile
from unittest import mock

# test_validate comes first because it puts scripts/release on sys.path.
from test_validate import ADVISORY, ALPHA, B, BETA, C, D, GAMMA, LAB, MAC
from test_validate import make_evidence, make_github, make_manifest, side
from test_retry import RetryCase, find, write_rows

import evidence
import validate
from inventory import InventoryError

REPO = "repos/owner/repo"
NOW = "2026-01-02T12:00:00+00:00"
STARTED = "2026-01-02T09:00:00Z"
STALE = "2026-01-01T11:59:59Z"


def encode(value):
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


def pack(*files, method=zipfile.ZIP_DEFLATED):
    buffer = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # Duplicate names are deliberate in one test.
        with zipfile.ZipFile(buffer, "w", method) as archive:
            for name, data in files:
                archive.writestr(name, data)
    return buffer.getvalue()


class EvidenceCase(RetryCase):
    """A fake GitHub in self.hub, holding whatever runs a test publishes."""

    def setUp(self):
        for target, name, value in (
            (validate, "now", lambda: NOW),
            (validate, "api", self.api),
            (validate, "describe", lambda _, revision: self.hub["sides"][revision]),
            (validate.time, "sleep", lambda _: None),
            (evidence, "download", self.download),
        ):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        base = side(B, "26.05")
        self.hub = {
            "refs": {"branch": "main", "main": B, "deploy": D},
            "sides": {"HEAD": base, B: base, C: side(C, "26.11")},
            "runs": {},
            "artifacts": {},
            "blobs": {},
        }
        self.calls, self.after = [], {}
        super().setUp()

    def api(self, path):
        self.calls.append(path)
        if path == REPO:
            return {"default_branch": self.hub["refs"]["branch"]}
        if match := re.fullmatch(rf"{REPO}/git/ref/heads/(\w+)", path):
            return {"object": {"sha": self.hub["refs"][match[1]]}}
        match = re.fullmatch(rf"{REPO}/actions/runs/(\d+)(?:/(.*))?", path)
        run_id, rest = int(match[1]), match[2]
        state = copy.deepcopy(self.hub["runs"][run_id])
        if rest is None:
            return state["run"]
        if rest == f"attempts/{state['run']['run_attempt']}/jobs?per_page=100":
            return {"total_count": len(state["jobs"]), "jobs": state["jobs"]}
        name = re.fullmatch(r"artifacts\?name=([\w-]+)&per_page=100", rest)[1]
        found = copy.deepcopy(self.hub["artifacts"].get(name, []))
        return {"total_count": len(found), "artifacts": found}

    def download(self, path):
        self.calls.append(path)
        artifact_id = int(re.fullmatch(rf"{REPO}/actions/artifacts/(\d+)/zip", path)[1])
        data = self.hub["blobs"][artifact_id]
        for name, records in self.hub["artifacts"].items():
            if name in self.after and records[0]["id"] == artifact_id:
                self.after[name]()
        return data

    def publish(self, name, data):
        artifact_id = 100 + len(self.hub["blobs"])
        self.hub["blobs"][artifact_id] = data
        record = {
            "id": artifact_id,
            "name": name,
            "size_in_bytes": len(data),
            "expired": False,
            "expires_at": "2026-02-01T00:00:00Z",
            "digest": f"sha256:{hashlib.sha256(data).hexdigest()}",
            "workflow_run": {"id": int(name.split("-")[2]), "head_sha": B},
        }
        self.hub["artifacts"][name] = [record]

    def publish_plan(self, name, manifest):
        sides = [(f"{s}.json", encode(v)) for s, v in manifest["inventories"].items()]
        self.publish(name, pack(*sides, ("manifest.json", encode(manifest))))

    def add_run(self, state, conclusion, manifest, report):
        run = {**state["run"], "status": "completed", "conclusion": conclusion}
        run["run_started_at"] = STARTED
        self.hub["runs"][run["id"]] = {"run": run, "jobs": state["jobs"]}
        suffix = f"{run['id']}-{run['run_attempt']}"
        self.publish_plan(f"release-plan-{suffix}", manifest)
        self.publish(f"release-report-{suffix}", pack(("report.json", encode(report))))

    def complete(self, manifest, **options):
        """Aggregate a successful run of manifest and publish it."""
        identity, required = manifest["identity"], validate.targets(manifest)
        run_id, attempt = identity["runId"], identity["runAttempt"]
        folder = self.dir / "current"
        folder.mkdir()
        digest = validate.write_json(folder / "manifest.json", manifest)
        rows = [d for d in make_evidence(manifest, digest) if d["id"] in required]
        for document in rows:
            document.update(runId=run_id, runAttempt=attempt)
        write_rows(folder / "rows", rows)
        state = make_github(manifest)
        state["run"].update(id=run_id, run_attempt=attempt)
        names = {"plan", "aggregate", *(f"validate {row_id}" for row_id in required)}
        state["jobs"] = [job for job in state["jobs"] if job["name"] in names]
        for job in state["jobs"]:
            url = f"https://github.com/owner/repo/{run_id}/{job['name']}"
            job.update(run_id=run_id, run_attempt=attempt, html_url=url)
        if "retry" in manifest:
            state["source"] = self.source
        code, report = self.aggregate(
            state,
            run_id=run_id,
            run_attempt=attempt,
            manifest=folder / "manifest.json",
            digest=digest,
            evidence=folder / "rows",
            output=folder / "report.json",
            **options,
        )
        self.assertEqual((code, report["status"]), (0, "validated"))
        find(state["jobs"], "aggregate").update(status="completed", conclusion="success")
        self.add_run(state, "success", manifest, report)
        self.run_id = run_id
        self.names = {k: f"release-{k}-{run_id}-{attempt}" for k in ("plan", "report")}

    def verify(self, **changes):
        request = {"repository": "owner/repo", "run_id": self.run_id}
        request.update(base=B, candidate=C, deploy=D, checkout=self.dir)
        request.update(hosts=["alpha", "beta", "gamma"])
        return evidence.verify(**{**request, **changes})

    def rejects(self, message, change=lambda: None, **request):
        """Apply change to the hub, expect a rejection, and undo the change."""
        saved = copy.deepcopy(self.hub)
        try:
            change()
            with self.assertRaisesRegex(InventoryError, message):
                self.verify(**request)
        finally:
            self.hub, self.after = saved, {}

    def record(self, run_id=None):
        return self.hub["runs"][run_id or self.run_id]["run"]

    def job(self, name, run_id=None):
        return find(self.hub["runs"][run_id or self.run_id]["jobs"], name)

    def artifact(self, name):
        return self.hub["artifacts"][name][0]

    def raw(self, name, member):
        data = self.hub["blobs"][self.artifact(name)["id"]]
        return zipfile.ZipFile(io.BytesIO(data)).read(member)

    def forge_report(self, change, name=None):
        """Change a report and publish it again with a matching artifact digest."""
        name = name or self.names["report"]
        report = json.loads(self.raw(name, "report.json"))
        change(report)
        self.publish(name, pack(("report.json", encode(report))))

    def forge_plan(self, change):
        """Change the manifest and make the digests in the report and its rows agree."""
        manifest = json.loads(self.raw(self.names["plan"], "manifest.json"))
        change(manifest)
        self.publish_plan(self.names["plan"], manifest)
        digest = hashlib.sha256(encode(manifest)).hexdigest()

        def agree(report):
            report.update(manifest=digest, identity=manifest["identity"])
            for row in report["rows"]:
                row["manifest"] = digest

        self.forge_report(agree)


class FullRunTests(EvidenceCase):
    def setUp(self):
        super().setUp()
        self.complete(make_manifest())

    def test_success_returns_the_digest_of_the_raw_report(self):
        raw = self.raw(self.names["report"], "report.json")
        self.assertEqual(self.verify(), hashlib.sha256(raw).hexdigest())

    def test_run_and_refs_are_read_again_after_the_downloads(self):
        self.verify()
        last = max(i for i, path in enumerate(self.calls) if path.endswith("/zip"))
        refs = [f"{REPO}/git/ref/heads/{name}" for name in ("main", "deploy")]
        self.assertEqual(self.calls[last + 1 :], [f"{REPO}/actions/runs/7", REPO, *refs])

    def test_invalid_requests_reject_before_any_request(self):
        for field, values in {
            "repository": ("", "owner", "owner/repo/x", "owner/..", "owner/repo?x", None),
            "run_id": (0, -1, "7", True, None),
            "base": ("main", B[:12], B.upper(), f"{B}\n", None),
            "candidate": ("", C.upper()),
            "deploy": ("deploy", None),
            "hosts": ([], ["beta", "alpha"], ["alpha", "alpha"], [ALPHA], "alpha", None),
        }.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    self.rejects("^not a", **{field: value})
        self.assertEqual(self.calls, [])

    def test_checkout_must_be_at_base_and_name_commits(self):
        sides = self.hub["sides"]
        self.rejects("checkout", lambda: self.hub["sides"].update(HEAD=sides[C]))
        # An annotated tag resolves to another object ID.
        self.rejects("not a commit", lambda: self.hub["sides"].update({C: side(D, "26.11")}))

    def test_git_objects_must_match_the_report(self):
        for revision in (B, C):
            for key in ("tree", "release", "lock"):
                with self.subTest(revision=revision, key=key):
                    changed = {**self.hub["sides"][revision], key: "other"}
                    sides = {revision: changed}
                    if revision == B:
                        sides["HEAD"] = changed
                    self.rejects("identity", lambda: self.hub["sides"].update(sides))
        other = {D: side(D, "26.11")}
        self.rejects("identity", lambda: self.hub["sides"].update(other), candidate=D)
        self.rejects("identity", deploy=C)

    def test_only_a_completed_successful_dispatch_on_main_at_base_counts(self):
        for fields in (
            {"id": 6},
            {"head_sha": C},
            {"head_branch": "other"},
            {"event": "push"},
            {"path": ".github/workflows/other.yml"},
            {"repository": {"full_name": "fork/repo"}},
            {"status": "queued", "conclusion": None},
            {"status": "in_progress", "conclusion": None},
            {"conclusion": "failure"},
            {"conclusion": "cancelled"},
            {"conclusion": None},
        ):
            with self.subTest(fields=fields):
                self.rejects("run", lambda: self.record().update(fields))

    def test_a_later_attempt_makes_the_artifacts_missing(self):
        def rerun():
            self.record().update(run_attempt=3)
            for job in self.hub["runs"][7]["jobs"]:
                job.update(run_attempt=3)

        self.rejects("release-report-7-3|release-plan-7-3", rerun)

    def test_stale_or_future_runs_reject(self):
        for started in (STALE, "2026-01-02T12:06:00Z"):
            with self.subTest(started=started):
                self.rejects("24 hours", lambda: self.record().update(run_started_at=started))
        self.record().update(run_started_at="2026-01-01T12:00:00Z")
        self.verify()

    def test_supersession_during_the_downloads_rejects(self):
        for fields in (
            {"run_attempt": 3},
            {"run_attempt": 3, "status": "queued", "conclusion": None},
            {"status": "in_progress"},
            {"conclusion": "failure"},
        ):
            with self.subTest(fields=fields):
                self.after = {self.names["report"]: lambda: self.record().update(fields)}
                self.rejects("superseded")

    def test_moved_refs_reject_even_during_the_downloads(self):
        for ref, value in (("branch", "trunk"), ("main", C), ("deploy", C)):
            move = {ref: value, "trunk": B}
            with self.subTest(ref=ref):
                self.rejects("moved", lambda: self.hub["refs"].update(move))
                self.after = {self.names["report"]: lambda: self.hub["refs"].update(move)}
                self.rejects("moved")

    def test_job_records_must_all_be_successful(self):
        for name in ("plan", "aggregate", ALPHA, GAMMA):
            for fields in (
                {"conclusion": "failure"},
                {"conclusion": "skipped"},
                {"status": "queued", "conclusion": None},
                {"run_attempt": 1},
                {"run_id": 6},
                {"head_sha": C},
            ):
                with self.subTest(name=name, fields=fields):
                    self.rejects("job ", lambda: self.job(name).update(fields))
        self.rejects("labels", lambda: self.job(ALPHA).update(labels=["self-hosted"]))

    def test_missing_duplicate_and_unexpected_jobs_reject(self):
        for name in ("plan", "aggregate", ALPHA):
            with self.subTest(name=name):
                self.rejects(
                    "found 0", lambda: self.hub["runs"][7]["jobs"].remove(self.job(name))
                )
                self.rejects(
                    "found 2",
                    lambda: self.hub["runs"][7]["jobs"].append(dict(self.job(name))),
                )
        ghost = {**self.job(ALPHA), "name": "validate ghost"}
        self.rejects("unexpected job", lambda: self.hub["runs"][7]["jobs"].append(ghost))

    def test_artifact_records_must_be_exact(self):
        for kind, name in self.names.items():
            for fields in (
                {"id": "100"},
                {"id": True},
                {"id": 0},
                {"name": "other"},
                {"expired": True},
                {"expired": None},
                {"expires_at": "2026-01-02T11:59:59Z"},
                {"digest": None},
                {"digest": f"sha256:{'0' * 64}"},
                {"digest": "md5:0"},
                {"size_in_bytes": 0},
                {"size_in_bytes": evidence.MAX_BYTES + 1},
                {"workflow_run": {"id": 6, "head_sha": B}},
                {"workflow_run": {"id": 7, "head_sha": C}},
                {"workflow_run": None},
            ):
                with self.subTest(kind=kind, fields=fields):
                    self.rejects(name, lambda: self.artifact(name).update(fields))

    def test_missing_or_ambiguous_artifacts_reject(self):
        for name in self.names.values():
            with self.subTest(name=name):
                self.rejects("found 0", lambda: self.hub["artifacts"].pop(name))
                records = self.hub["artifacts"][name] * 2
                self.rejects(
                    "found 2", lambda: self.hub["artifacts"].update({name: records})
                )

    def test_archives_must_hold_exactly_the_expected_files(self):
        name = self.names["report"]
        good = ("report.json", self.raw(name, "report.json"))
        for files in (
            (),
            (good, good),
            (good, ("extra.json", b"{}")),
            (("../report.json", good[1]),),
            (("/report.json", good[1]),),
            (("x/report.json", good[1]),),
        ):
            with self.subTest(files=[f[0] for f in files]):
                self.rejects("unexpected files", lambda: self.publish(name, pack(*files)))
        manifest = ("manifest.json", self.raw(self.names["plan"], "manifest.json"))
        self.rejects(
            "unexpected files", lambda: self.publish(self.names["plan"], pack(manifest))
        )

    def test_malformed_and_oversized_archives_reject(self):
        name = self.names["report"]
        raw = self.raw(name, "report.json")
        self.rejects("invalid zip", lambda: self.publish(name, b"not a zip"))
        other = pack(("report.json", raw), method=zipfile.ZIP_BZIP2)
        self.rejects("compression", lambda: self.publish(name, other))
        # The declared size is a lie: far less than what the data inflates to.
        size = struct.pack("<I", len(raw))
        lying = pack(("report.json", raw)).replace(size, struct.pack("<I", 10))
        self.rejects("invalid zip", lambda: self.publish(name, lying))
        bomb = pack(("report.json", raw + b" " * 1_000_000))
        self.assertLess(len(bomb), 500_000)
        with mock.patch.object(evidence, "MAX_BYTES", 500_000):
            self.rejects("uncompressed", lambda: self.publish(name, bomb))

    def test_forged_reports_reject(self):
        def failed(report):
            report["rows"][0]["checks"]["build"].update(status="failed", error="x")

        for message, change in (
            ("status", lambda r: r.update(status="unverified")),
            ("status", lambda r: r.update(status="blocked")),
            ("schema", lambda r: r.update(schema=1)),
            ("scope", lambda r: r["scope"].update(advisory=[])),
            ("unknown row", lambda r: r["rows"][0].update(id=LAB)),
            ("scope does not", lambda r: r["rows"][0].update(scope="advisory")),
            ("reasons", lambda r: r.update(reasons=["x"])),
            ("authorization", lambda r: r.update(authorization="all")),
            ("onDevice", lambda r: r.update(onDevice=[])),
            ("identity", lambda r: r.update(identity=None)),
            ("jobs", lambda r: r["jobs"].pop("aggregate")),
            ("expected exactly", lambda r: r.pop("reasons")),
            ("expected exactly", lambda r: r.update(extra=1)),
            ("expected exactly", lambda r: r.update(retry={})),
            ("expected digest", lambda r: r.update(manifest="0" * 64)),
            ("24 hours", lambda r: r.update(finishedAt="2026-01-03T00:00:00+00:00")),
            ("0 evidence rows", lambda r: r["rows"].pop()),
            ("2 evidence rows", lambda r: r["rows"].append(r["rows"][0])),
            ("unknown row", lambda r: r["rows"][0].update(id="ghost")),
            ("runAttempt does not", lambda r: r["rows"][0].update(runAttempt=1)),
            ("build is 'failed'", failed),
        ):
            with self.subTest(message=message):
                self.rejects(message, lambda: self.forge_report(change))
        text = self.raw(self.names["report"], "report.json")
        twice = pack(("report.json", text.replace(b"{", b'{"schema": 1,', 1)))
        self.rejects("duplicate", lambda: self.publish(self.names["report"], twice))

    def test_consistently_forged_plans_reject(self):
        def update(**fields):
            return lambda manifest: manifest["identity"].update(fields)

        for change in (
            update(repository="fork/repo"),
            update(branch="other"),
            update(runId=6),
            update(runAttempt=1),
            update(deploy=C),
            update(base=side(D, "26.05")),
            update(candidate=side(D, "26.11")),
        ):
            self.rejects("identity", lambda: self.forge_plan(change))
        self.rejects("checks do not", lambda: self.forge_plan(lambda m: m.update(smoke=[])))
        self.rejects("unsupported schema", lambda: self.forge_plan(lambda m: m.update(schema=1)))

    def test_required_hosts_must_be_the_managed_ones(self):
        for hosts in (["alpha", "beta"], ["alpha", "beta", "gamma", "lab"], ["alpha", "beta", "lab"]):
            with self.subTest(hosts=hosts):
                self.rejects("managed hosts", hosts=hosts)

    def test_a_consistently_forged_scope_cannot_omit_a_managed_host(self):
        """Everything in the run agrees that GAMMA was advisory, so only the caller can tell."""

        def forge():
            scope = {"required": [ALPHA, BETA], "advisory": sorted([*ADVISORY, GAMMA])}
            self.forge_plan(lambda manifest: manifest.update(scope=scope))
            self.hub["runs"][7]["jobs"].remove(self.job(GAMMA))

            def agree(report):
                report["scope"] = scope
                report["rows"] = [row for row in report["rows"] if row["id"] != GAMMA]
                del report["jobs"][f"validate {GAMMA}"]

                pending = {"candidate": C, "status": "pending"}
                pending.update(id=GAMMA, command="nixos-rebuild build --flake .#gamma")
                report["onDevice"].insert(0, pending)

            self.forge_report(agree)

        self.rejects("managed hosts", forge)
        saved = copy.deepcopy(self.hub)
        forge()
        self.verify(hosts=["alpha", "beta"])  # It really is consistent otherwise.
        self.hub = saved

    def test_advisory_results_are_never_part_of_the_evidence(self):
        for row_id in (LAB, MAC):
            job = {**self.job(ALPHA), "name": f"validate {row_id}"}
            self.rejects("unexpected job", lambda: self.hub["runs"][7]["jobs"].append(job))
        path = ".github/workflows/advise-release.yml"
        self.rejects("run record", lambda: self.record().update(path=path))
        self.rejects("run record", lambda: self.record().update(event="workflow_run"))


class TargetedRetryTests(EvidenceCase):
    def setUp(self):
        super().setUp()
        self.manifest["retry"], _ = validate.reuse(self.manifest, self.folder, self.source)
        self.add_run(self.source, "failure", self.previous, self.report)
        self.complete(self.manifest, retry_run_id="7", previous=self.folder)
        self.source_report = "release-report-7-2"

    def test_success_covers_built_and_reused_hosts(self):
        raw = self.raw(self.names["report"], "report.json")
        self.assertEqual(self.verify(), hashlib.sha256(raw).hexdigest())
        retry = json.loads(raw)["retry"]
        self.assertEqual((retry["assigned"], retry["reused"]), ([GAMMA], [ALPHA, BETA]))
        last = max(i for i, path in enumerate(self.calls) if path.endswith("/zip"))
        for run_id in (7, 9):
            self.assertIn(f"{REPO}/actions/runs/{run_id}", self.calls[last + 1 :])

    def test_source_run_must_be_the_matching_latest_and_fresh_one(self):
        for message, fields in (
            ("not completed", {"status": "in_progress"}),
            ("run record", {"id": 6}),
            ("run record", {"event": "push"}),
            ("run record", {"head_sha": C}),
            ("run record", {"repository": {"full_name": "fork/repo"}}),
            ("24 hours", {"run_started_at": STALE}),
        ):
            with self.subTest(fields=fields):
                self.rejects(message, lambda: self.record(7).update(fields))

        def rerun():
            self.record(7).update(run_attempt=3)

        self.rejects("release-(plan|report)-7-3", rerun)
        self.after = {self.source_report: rerun}
        self.rejects("superseded", lambda: None)
        # The current run can also be superseded while the source is read.
        self.after = {self.source_report: lambda: self.record(9).update(run_attempt=2)}
        self.rejects("superseded", lambda: None)

    def test_source_jobs_must_still_support_the_same_partition(self):
        for name, fields in (
            (ALPHA, {"conclusion": "failure"}),
            (ALPHA, {"labels": ["self-hosted"]}),
            (ALPHA, {"run_attempt": 1}),
            ("plan", {"conclusion": "failure"}),
            ("aggregate", {"conclusion": "success"}),
        ):
            with self.subTest(name=name, fields=fields):
                self.rejects(
                    "retry record|previous", lambda: self.job(name, 7).update(fields)
                )

    def test_source_artifacts_must_be_the_recorded_ones(self):
        for name in ("release-plan-7-2", self.source_report):
            with self.subTest(name=name):
                self.rejects("found 0", lambda: self.hub["artifacts"].pop(name))
                self.rejects(name, lambda: self.artifact(name).update(expired=True))

        def finished(report):
            report["finishedAt"] = "2026-01-02T11:00:00+00:00"

        self.rejects(
            "retry record", lambda: self.forge_report(finished, self.source_report)
        )
        # A source that is itself a retry.
        self.rejects(
            "itself a retry",
            lambda: self.forge_report(lambda r: r.update(retry={}), self.source_report),
        )

    def test_reported_partition_and_source_rows_must_be_exact(self):
        for change in (
            lambda r: r["retry"]["rows"].pop(),
            lambda r: r["retry"]["rows"].append(r["retry"]["rows"][0]),
            lambda r: r["retry"]["rows"][0].update(runId=9),
            lambda r: r["retry"].update(assigned=[ALPHA, GAMMA]),
            lambda r: r["retry"].update(reused=[ALPHA]),
            lambda r: r["retry"]["jobs"].pop(ALPHA),
            lambda r: r["retry"].update(extra=1),
        ):
            self.rejects("retry does not match", lambda: self.forge_report(change))
        self.rejects("expected exactly", lambda: self.forge_report(lambda r: r.pop("retry")))
        reused = json.loads(self.raw(self.names["report"], "report.json"))["retry"]["rows"]
        self.rejects(
            "unknown row", lambda: self.forge_report(lambda r: r["rows"].append(reused[0]))
        )

    def test_forged_retry_records_reject(self):
        for message, fields in (
            ("not a run ID", {"runId": "7/../9"}),
            ("not a run ID", {"runId": True}),
            ("itself a retry", {"runId": 9}),
            ("retry record", {"runAttempt": 1}),
            ("retry record", {"report": "0" * 64}),
            ("retry record", {"manifest": "0" * 64}),
            ("retry record", {"reused": [ALPHA]}),
        ):
            with self.subTest(fields=fields):
                self.rejects(
                    message, lambda: self.forge_plan(lambda m: m["retry"].update(fields))
                )


class DownloadTests(RetryCase):
    PATH = f"{REPO}/actions/artifacts/5/zip"

    def download(self, body):
        """Download body from a fake opener; return the data, request and handlers."""
        seen = []

        def build_opener(*handlers):
            def open_(request, timeout):
                seen.extend((request, handlers))
                return contextlib.closing(io.BytesIO(body))

            return mock.Mock(open=open_)

        with mock.patch.object(urllib.request, "build_opener", build_opener):
            with mock.patch.dict(os.environ, GH_TOKEN="hunter2"):
                return (evidence.download(self.PATH), *seen)

    def test_token_goes_to_the_api_but_not_to_redirects(self):
        data, request, (handler,) = self.download(b"zip")
        self.assertEqual(data, b"zip")
        self.assertEqual(request.full_url, f"https://api.github.com/{self.PATH}")
        self.assertEqual(request.get_header("Authorization"), "Bearer hunter2")
        handler = handler() if isinstance(handler, type) else handler
        url = "https://storage.example/x?sig=secret"
        redirected = handler.redirect_request(request, None, 302, "Found", {}, url)
        self.assertEqual(redirected.full_url, url)
        self.assertFalse(redirected.has_header("Authorization"))
        self.assertNotIn("hunter2", str(redirected.header_items()))
        for url in ("http://storage.example/x?sig=secret", "ftp://x/?sig=secret"):
            with self.assertRaisesRegex(InventoryError, "redirect") as caught:
                handler.redirect_request(request, None, 302, "Found", {}, url)
            self.assertNotIn("secret", str(caught.exception))

    def test_download_is_bounded(self):
        with mock.patch.object(evidence, "MAX_BYTES", 3):
            self.assertEqual(self.download(b"zip")[0], b"zip")
            with self.assertRaisesRegex(InventoryError, "exceeds"):
                self.download(b"zips")
