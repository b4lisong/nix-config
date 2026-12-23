"""Run: python3 -B -m unittest discover -s tests/release"""

import contextlib
import copy
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/release"))
import validate
from inventory import InventoryError
from test_inventory import DARWIN, NIXOS, evidence, host

B, C, D, TREE = "b" * 40, "c" * 40, "d" * 40, "e" * 40
# These track deploy, so they are required. LAB is a Linux host that is managed manually.
ALPHA, BETA, GAMMA = (f"{NIXOS}.{name}" for name in ("alpha", "beta", "gamma"))
LAB, MAC = f"{NIXOS}.lab", f"{DARWIN}.mac"
REQUIRED, ADVISORY = [ALPHA, BETA, GAMMA], [MAC, LAB]


def fleet(char="a"):
    return evidence(
        host("alpha", char=char),
        host("beta", "aarch64-linux", char=char),
        host("gamma", char=char),
        host("lab", char=char),
        host("mac", "aarch64-darwin", DARWIN, char),
    )


def upgrade(name, **changes):
    flake = f"github:owner/repo/deploy#{name}"
    result = {
        "enable": True,
        "flake": flake,
        "flags": ["--refresh", f"--flake {flake}"],
        "operation": "switch",
        "upgrade": False,
        "allowReboot": False,
        "channel": None,
        "dates": "daily",
        "fixedRandomDelay": True,
        "persistent": True,
        "randomizedDelaySec": "45min",
        "rebootWindow": None,
        "runGarbageCollection": False,
        "held": True,
    }
    return {**result, **changes}


def deployment_hosts(release="26.05"):
    """What deployment.py prints for fleet()."""
    result = {}
    for item in fleet()["hosts"]:
        label = f"{item['family']}.{item['name']}"
        result[label] = {
            "platform": item["platform"],
            "releases": [release] * 3,
            "smoke": label == BETA,
            "upgrade": upgrade(item["name"]) if label in REQUIRED else None,
        }
    return result


def side(commit, release):
    return {"commit": commit, "tree": TREE, "release": release, "lock": "f" * 64}


def make_manifest(candidate=C):
    return {
        "schema": 2,
        "createdAt": "2026-01-01T00:00:00+00:00",
        "identity": {
            "repository": "owner/repo",
            "branch": "main",
            "runId": 7,
            "runAttempt": 2,
            "deploy": D,
            "base": side(B, "26.05"),
            "candidate": side(candidate, "26.11"),
        },
        "inventories": {"base": fleet("a"), "candidate": fleet("c")},
        "smoke": [BETA],
        "scope": {"required": list(REQUIRED), "advisory": list(ADVISORY)},
    }


def make_evidence(manifest, digest, scope="required"):
    return [
        {
            "schema": 2,
            "manifest": digest,
            "runId": 7,
            "runAttempt": 2,
            "id": row["id"],
            "scope": scope,
            "runner": row["runner"],
            "platform": row["platform"],
            "drvPath": row["drvPath"],
            "outPath": row["outPath"],
            "checks": {
                name: {"status": "passed", "seconds": 1, "error": None}
                for name in row["checks"]
            },
            "base": {},
            "capacity": {},
        }
        for row in validate.scoped(manifest, scope).values()
    ]


def make_github(manifest):
    names = {"plan": "ubuntu-24.04-arm", "aggregate": "ubuntu-24.04"}
    required = validate.scoped(manifest, "required")
    names.update({f"validate {i}": row["runner"] for i, row in required.items()})
    jobs = [
        {
            "name": name,
            "status": "completed",
            "conclusion": "success",
            "head_sha": B,
            "run_id": 7,
            "run_attempt": 2,
            "labels": [runner],
            "html_url": f"https://github.com/owner/repo/{index}",
        }
        for index, (name, runner) in enumerate(names.items())
    ]
    jobs[1].update(status="in_progress", conclusion=None)
    run = {
        "id": 7,
        "run_attempt": 2,
        "head_sha": B,
        "head_branch": "main",
        "event": "workflow_dispatch",
        "path": validate.WORKFLOW,
        "repository": {"full_name": "owner/repo"},
    }
    return {"run": run, "jobs": jobs, "refs": {"branch": "main", "head": B, "deploy": D}}


class TempCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name).resolve()

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = validate.main([str(arg) for arg in args])
        return code, out.getvalue(), err.getvalue()


class ProblemTests(unittest.TestCase):
    def setUp(self):
        self.manifest = make_manifest()
        self.documents = make_evidence(self.manifest, "digest")
        self.github = make_github(self.manifest)

    def problems(self):
        return validate.problems(self.manifest, "digest", self.documents, self.github)

    def assert_blocked(self, message):
        self.assertIn(message, "\n".join(self.problems()))

    def job(self, name):
        return next(job for job in self.github["jobs"] if job["name"] == name)

    def test_complete_evidence_has_no_problems(self):
        self.assertEqual(self.problems(), [])

    def test_missing_duplicate_and_unknown_rows_block(self):
        removed = self.documents.pop()
        self.assert_blocked(f"{removed['id']}: 0 evidence rows")
        self.documents += [removed, copy.deepcopy(removed)]
        self.assert_blocked(f"{removed['id']}: 2 evidence rows")
        self.documents.pop()
        self.documents.append({**removed, "id": f"{NIXOS}.ghost"})
        self.assert_blocked("unknown row")

    def test_advisory_evidence_and_jobs_never_count(self):
        self.documents += make_evidence(self.manifest, "digest", "advisory")
        for row_id in ADVISORY:
            self.assert_blocked(f"unknown row '{row_id}'")
        self.documents = self.documents[:3]
        job = {**self.job(f"validate {ALPHA}"), "name": f"validate {LAB}"}
        self.github["jobs"].append(job)
        self.assert_blocked(f"unexpected job 'validate {LAB}'")

    def test_mismatched_or_stale_rows_block(self):
        other = fleet("d")["hosts"][0]
        for field, value in {
            "schema": 1,
            "scope": "advisory",
            "manifest": "other",
            "runId": 6,
            "runAttempt": 1,
            "runner": "self-hosted",
            "platform": "riscv64-linux",
            "drvPath": other["drvPath"],
            "outPath": None,
        }.items():
            with self.subTest(field=field):
                original = self.documents[0][field]
                self.documents[0][field] = value
                self.assert_blocked(f"{field} does not match")
                self.documents[0][field] = original

    def test_failed_missing_and_extra_checks_block(self):
        checks = self.documents[1]["checks"]
        checks["build"]["status"] = "failed"
        self.documents[1]["base"] = {"build": "failed"}
        # Failing on the base too is reported but never excuses the candidate.
        self.assert_blocked("build is 'failed' (base: 'failed')")
        checks["build"]["status"] = "skipped"
        self.assert_blocked("build is 'skipped'")
        checks["build"]["status"] = "passed"
        smoke = checks.pop("smoke")
        self.assert_blocked("checks do not match")
        checks.update(smoke=smoke, extra=smoke)
        self.assert_blocked("checks do not match")

    def test_contradictory_or_invalid_results_block(self):
        result = self.documents[0]["checks"]["build"]
        cases = [("error", value, "passed with an error") for value in ("boom", "", False)]
        cases += [
            ("seconds", value, "has an invalid duration")
            for value in (-1, True, None, 1.5, "1")
        ]
        for field, value, message in cases:
            with self.subTest(field=field, value=value):
                original, result[field] = result[field], value
                self.assert_blocked(f"{ALPHA}: build {message}")
                result[field] = original
        self.assertEqual(self.problems(), [])

    def test_malformed_rows_block(self):
        good = self.documents[0]
        for bad in (None, [], {}, {**good, "ready": True}, {**good, "id": []}):
            with self.subTest(bad=bad):
                self.documents[0] = bad
                self.assertTrue(self.problems())
        for bad in (None, dict.fromkeys(good["checks"])):
            with self.subTest(checks=bad):
                self.documents[0] = {**good, "checks": bad}
                self.assertTrue(self.problems())

    def test_job_records_override_passing_evidence(self):
        for name in ("plan", f"validate {ALPHA}"):
            for field, value in {
                "conclusion": "failure",
                "status": "in_progress",
                "head_sha": C,
                "run_attempt": 1,
                "run_id": 6,
            }.items():
                with self.subTest(name=name, field=field):
                    job = self.job(name)
                    original, job[field] = job[field], value
                    self.assert_blocked(f"job {name}: ")
                    job[field] = original
        for conclusion in ("cancelled", "skipped", "timed_out", None):
            self.job(f"validate {GAMMA}")["conclusion"] = conclusion
            self.assert_blocked(f"job validate {GAMMA}: ")

    def test_job_set_and_runner_label_must_match(self):
        job = self.job(f"validate {ALPHA}")
        job["labels"] = ["self-hosted"]
        self.assert_blocked("runner labels")
        job["labels"] = ["ubuntu-24.04"]
        self.github["jobs"].append(copy.deepcopy(job))
        self.assert_blocked(f"job validate {ALPHA}: found 2")
        self.github["jobs"] = [j for j in self.github["jobs"] if j != job]
        self.assert_blocked(f"job validate {ALPHA}: found 0")
        self.github["jobs"].append({**job, "name": "validate ghost"})
        self.assert_blocked("unexpected job")

    def test_run_identity_must_match(self):
        for field, value in {
            "id": 6,
            "run_attempt": 1,
            "head_sha": C,
            "head_branch": "other",
            "event": "push",
            "path": ".github/workflows/other.yml",
            "repository": {"full_name": "fork/repo"},
        }.items():
            with self.subTest(field=field):
                original = self.github["run"][field]
                self.github["run"][field] = value
                self.assert_blocked("run record")
                self.github["run"][field] = original
        self.github["run"]["path"] += "@refs/heads/main"
        self.assertEqual(self.problems(), [])

    def test_ref_drift_blocks(self):
        for field in ("branch", "head", "deploy"):
            with self.subTest(field=field):
                original = self.github["refs"][field]
                self.github["refs"][field] = C
                self.assert_blocked(f"{field} moved")
                self.github["refs"][field] = original


class GithubStateTests(unittest.TestCase):
    def setUp(self):
        self.manifest = make_manifest()
        self.expected = make_github(self.manifest)
        self.pages = [self.expected["jobs"]]
        self.extra = 0

    def api(self, path):
        attempt = "repos/owner/repo/actions/runs/7/attempts/2"
        if path == f"{attempt}/jobs?per_page=100":
            jobs = self.pages.pop(0) if len(self.pages) > 1 else self.pages[0]
            return {"total_count": len(jobs) + self.extra, "jobs": jobs}
        return {
            attempt: self.expected["run"],
            "repos/owner/repo": {"default_branch": "main"},
            "repos/owner/repo/git/ref/heads/main": {"object": {"sha": B}},
            "repos/owner/repo/git/ref/heads/deploy": {"object": {"sha": D}},
        }[path]

    def state(self):
        with mock.patch.object(validate, "api", side_effect=self.api):
            with mock.patch.object(validate.time, "sleep") as sleep:
                state = validate.github_state(self.manifest["identity"])
        return state, sleep.call_count

    def test_collects_run_jobs_and_current_refs(self):
        self.assertEqual(self.state(), (self.expected, 0))

    def test_waits_a_bounded_time_for_late_job_records(self):
        late = copy.deepcopy(self.expected["jobs"])
        late[0].update(status="in_progress", conclusion=None)
        self.pages.insert(0, late)
        self.assertEqual(self.state(), (self.expected, 1))
        self.pages = [late]
        state, sleeps = self.state()
        self.assertEqual(sleeps, 6)
        self.assertTrue(validate.github_problems(self.manifest, state))

    def test_truncated_job_list_blocks(self):
        self.extra = 1
        with self.assertRaisesRegex(InventoryError, "one page"):
            self.state()


class AggregateCliTests(TempCase):
    def setUp(self):
        super().setUp()
        self.manifest = make_manifest()
        self.digest = validate.write_json(self.dir / "manifest.json", self.manifest)
        rows = self.dir / "rows"
        for document in make_evidence(self.manifest, self.digest):
            directory = rows / document["id"]
            directory.mkdir(parents=True)
            validate.write_json(directory / f"row-{document['id']}.json", document)
        self.options = {
            "manifest": self.dir / "manifest.json",
            "digest": self.digest,
            "evidence": rows,
            "repository": "owner/repo",
            "base": B,
            "candidate": C,
            "run-id": 7,
            "run-attempt": 2,
            "output": self.dir / "report.json",
        }

    def aggregate(self, **changes):
        options = {**self.options, **{k.replace("_", "-"): v for k, v in changes.items()}}
        result = self.cli("aggregate", *(f"--{k}={v}" for k, v in options.items()))
        return result[0], json.loads((self.dir / "report.json").read_text())

    def live(self, **changes):
        state = make_github(self.manifest)
        with mock.patch.object(validate, "github_state", return_value=state):
            return self.aggregate(**changes)

    def test_live_success(self):
        code, report = self.live(summary=self.dir / "summary.md")
        self.assertEqual((code, report["status"], report["reasons"]), (0, "validated", []))
        self.assertEqual(report["manifest"], self.digest)
        self.assertEqual([row["id"] for row in report["rows"]], REQUIRED)
        self.assertEqual(report["scope"], self.manifest["scope"])
        text = (self.dir / "summary.md").read_text()
        self.assertIn(C, text)
        required, advisory = re.findall(r"^- (?:required|advisory).*", text, re.M)
        for row_id in validate.rows(self.manifest):
            self.assertEqual(row_id in required, row_id in REQUIRED)
            self.assertEqual(row_id in advisory, row_id in ADVISORY)

    def test_missing_required_or_added_advisory_evidence_blocks(self):
        path = self.dir / f"rows/{GAMMA}/row-{GAMMA}.json"
        original = path.read_text()
        path.unlink()
        code, report = self.live()
        self.assertEqual((code, report["reasons"]), (1, [f"{GAMMA}: 0 evidence rows"]))
        path.write_text(original)
        document = make_evidence(self.manifest, self.digest, "advisory")[0]
        validate.write_json(self.dir / f"rows/row-{document['id']}.json", document)
        code, report = self.live()
        self.assertEqual(code, 1)
        self.assertIn("unknown row", report["reasons"][0])

    def test_on_device_checks_stay_pending_whatever_the_ci_result(self):
        commands = {
            LAB: "nixos-rebuild build --flake .#lab",
            MAC: "sudo darwin-rebuild check --flake .#mac",
        }
        pending = [
            {"id": row_id, "candidate": C, "command": command, "status": "pending"}
            for row_id, command in commands.items()
        ]
        for missing, status in ((False, "validated"), (True, "blocked")):
            with self.subTest(status=status):
                summary = self.dir / f"{status}.md"
                changes = {"evidence": self.dir / "absent"} if missing else {}
                _, report = self.live(summary=summary, **changes)
                self.assertEqual(report["status"], status)
                self.assertEqual(report["onDevice"], pending)
                self.assertEqual(report["authorization"], "none")
                text = summary.read_text()
                self.assertIn(f"CI build validation: {status}", text)
                self.assertIn("authorizes no publication, activation or rollout", text)
                section = text.split("### On-device checks: pending\n")[1]
                for value in (C, *commands, *commands.values(), "only before activating"):
                    self.assertIn(value, section)
                self.assertNotIn(ALPHA, section)

    def test_on_device_checks_are_unknown_without_a_matching_manifest(self):
        for change in ({"digest": "0" * 64}, {"candidate": D}):
            with self.subTest(change=change):
                summary = self.dir / "unknown.md"
                _, report = self.live(summary=summary, **change)
                self.assertIsNone(report["onDevice"])
                self.assertIsNone(report["scope"])
                self.assertIn("### On-device checks: unknown", summary.read_text())
                summary.unlink()

    def test_offline_is_never_validated(self):
        state = self.dir / "github.json"
        validate.write_json(state, make_github(self.manifest))
        code, report = self.aggregate(github=state)
        self.assertEqual((code, report["status"]), (3, "unverified"))

    def test_api_failure_blocks_with_report(self):
        with mock.patch.object(validate, "api", side_effect=OSError("down")):
            code, report = self.aggregate()
        self.assertEqual((code, report["status"]), (1, "blocked"))
        self.assertIn("down", report["reasons"][0])

    def test_other_run_or_tampered_manifest_blocks(self):
        for change in (
            {"digest": ""},
            {"digest": "0" * 64},
            {"run_id": 8},
            {"run_attempt": 1},
            {"base": D},
            {"candidate": D},
            {"repository": "fork/repo"},
            {"manifest": self.dir / "absent.json"},
            {"evidence": self.dir / "absent"},
        ):
            with self.subTest(change=change):
                code, report = self.live(**change)
                self.assertEqual((code, report["status"]), (1, "blocked"))
                self.assertTrue(report["reasons"])

    def test_inconsistent_manifest_blocks_despite_matching_digest(self):
        def drop(manifest):
            manifest["inventories"]["candidate"] = evidence(host("alpha"))

        def smoke(manifest):
            manifest["smoke"] = [f"{NIXOS}.ghost"]

        def commit(manifest):
            manifest["identity"]["base"]["commit"] = "main"

        for change in (drop, smoke, commit):
            with self.subTest(change=change.__name__):
                manifest = make_manifest()
                change(manifest)
                digest = validate.write_json(self.dir / "bad.json", manifest)
                code, _ = self.live(manifest=self.dir / "bad.json", digest=digest)
                self.assertEqual(code, 1)

    def test_scope_must_be_an_exact_partition_of_all_hosts(self):
        for name, required, advisory in (
            ("nothing required", [], sorted([*REQUIRED, *ADVISORY])),
            ("omitted required", [ALPHA, BETA], ADVISORY),
            ("omitted advisory", REQUIRED, [MAC]),
            ("in both", REQUIRED, sorted([*ADVISORY, ALPHA])),
            ("duplicate", [ALPHA, *REQUIRED], ADVISORY),
            ("unsorted", REQUIRED[::-1], ADVISORY),
            ("unknown", REQUIRED, [MAC, f"{NIXOS}.ghost", LAB]),
            ("required Mac", sorted([MAC, *REQUIRED]), [LAB]),
            ("not a list", REQUIRED, None),
        ):
            with self.subTest(name=name):
                manifest = make_manifest()
                manifest["scope"] = {"required": required, "advisory": advisory}
                self.assert_unloadable(manifest, "scope")
        for scope in (None, {"required": REQUIRED}, {**make_manifest()["scope"], "x": []}):
            with self.subTest(scope=scope):
                self.assert_unloadable({**make_manifest(), "scope": scope}, "scope")

    def test_everything_can_be_required(self):
        manifest = make_manifest()
        manifest["inventories"] = {s: evidence(host("alpha")) for s in ("base", "candidate")}
        manifest.update(smoke=[], scope={"required": [ALPHA], "advisory": []})
        digest = validate.write_json(self.dir / "small.json", manifest)
        loaded = validate.load_manifest(self.dir / "small.json", digest)
        self.assertEqual(validate.scoped(loaded, "advisory"), {})
        self.assertEqual(validate.on_device(loaded), [])

    def test_manifests_from_before_the_scopes_are_rejected(self):
        manifest = make_manifest()
        self.assert_unloadable({**manifest, "schema": 1}, "unsupported schema")
        del manifest["scope"]
        self.assert_unloadable({**manifest, "schema": 1}, "unsupported schema")
        self.assert_unloadable(manifest, "expected exactly")

    def assert_unloadable(self, manifest, message):
        digest = validate.write_json(self.dir / "bad.json", manifest)
        with self.assertRaisesRegex(InventoryError, message):
            validate.load_manifest(self.dir / "bad.json", digest)


class PlanTests(TempCase):
    def setUp(self):
        super().setUp()
        self.inventories = {"base": fleet("a"), "candidate": fleet("c")}
        self.hosts = {"base": deployment_hosts(), "candidate": deployment_hosts("26.11")}
        self.failing = set()
        self.commands = []
        validate.write_json(self.dir / "identity.json", make_manifest()["identity"])

    def run_command(self, command, directory, log, allowed=None):
        self.commands.append((command, directory.name))
        if "check" in command:
            if directory.name in self.failing:
                raise InventoryError("exit code 1")
            return b""
        source = self.inventories if "emit" in command else self.hosts
        return json.dumps(source[directory.name]).encode()

    def plan(self):
        output = self.dir / "github-output"
        with mock.patch.object(validate, "run", side_effect=self.run_command):
            with mock.patch.object(validate, "check_checkout"):
                code, _, err = self.cli(
                    "plan",
                    f"--identity={self.dir / 'identity.json'}",
                    f"--base={self.dir / 'base'}",
                    f"--candidate={self.dir / 'candidate'}",
                    f"--output={self.dir / 'plan'}",
                    f"--github-output={output}",
                )
        lines = output.read_text().splitlines() if output.exists() else []
        return code, err, dict(line.split("=", 1) for line in lines)

    def assert_plan_blocked(self, message):
        """Expect a rejection without a matrix, then make room for another plan."""
        code, err, outputs = self.plan()
        self.assertEqual((code, outputs), (1, {}))
        self.assertIn(message, err)
        self.assertFalse((self.dir / "plan/manifest.json").exists())
        for path in (self.dir / "plan").iterdir():
            path.unlink()
        (self.dir / "plan").rmdir()

    def test_only_hosts_that_track_deploy_are_required(self):
        _, _, outputs = self.plan()
        manifest = validate.load_manifest(self.dir / "plan/manifest.json", outputs["digest"])
        self.assertEqual(manifest["scope"], {"required": REQUIRED, "advisory": ADVISORY})

    def test_the_managed_set_must_be_the_same_and_not_empty(self):
        def change(label, **fields):
            self.hosts["candidate"][label].update(fields)

        lost = "the candidate loses ['gamma']"
        for message, action in (
            (lost, lambda: change(GAMMA, upgrade=None)),
            ("lab: newly upgrades", lambda: change(LAB, upgrade=upgrade("lab"))),
            # The same number of hosts, but not the same ones.
            (lost, lambda: [change(GAMMA, upgrade=None), change(LAB, upgrade=upgrade("lab"))]),
            ("no host upgrades", lambda: [change(i, upgrade=None) for i in REQUIRED]),
            ("not github", lambda: change(ALPHA, upgrade=upgrade("alpha", flake="path:/x"))),
            ("no longer honours", lambda: change(ALPHA, upgrade=upgrade("alpha", held=False))),
            ("settings changed", lambda: change(ALPHA, upgrade=upgrade("alpha", dates="x"))),
        ):
            with self.subTest(message=message):
                self.hosts = {"base": deployment_hosts(), "candidate": deployment_hosts()}
                action()
                self.assert_plan_blocked(message)

    def test_evaluated_hosts_must_match_the_inventory(self):
        for side in ("base", "candidate"):
            for change in (
                lambda hosts: hosts.pop(LAB),
                lambda hosts: hosts.update({f"{NIXOS}.ghost": hosts[LAB]}),
                lambda hosts: hosts[MAC].update(platform="x86_64-linux"),
            ):
                self.hosts = {"base": deployment_hosts(), "candidate": deployment_hosts()}
                change(self.hosts[side])
                self.assert_plan_blocked("do not match the inventory")

    def test_matrix_comes_from_validated_platforms(self):
        code, err, outputs = self.plan()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(
            {row["id"]: row["runner"] for row in json.loads(outputs["matrix"])},
            {ALPHA: "ubuntu-24.04", BETA: "ubuntu-24.04-arm", GAMMA: "ubuntu-24.04"},
        )
        path = self.dir / "plan/manifest.json"
        manifest = validate.load_manifest(path, outputs["digest"])
        rows = validate.rows(manifest)
        self.assertEqual([i for i, r in rows.items() if "smoke" in r["checks"]], [BETA])
        check = next(c for c, _ in self.commands if "check" in c)
        self.assertIn("--all-systems", check)
        nix = [c for c, _ in self.commands if c[0] == "nix"]
        self.assertEqual(nix, [check])
        self.assertTrue({"--no-write-lock-file", "--no-update-lock-file"} <= set(check))
        # Both sides are evaluated by the trusted scripts, not the candidate's copies.
        for script, releases in (("inventory.py", None), ("deployment.py", ["26.05", "26.11"])):
            path = str(ROOT / "scripts/release" / script)
            found = [c for c, _ in self.commands if path in c]
            self.assertEqual(len(found), 2)
            if releases:
                self.assertEqual([c[-1] for c in found], releases)

    def test_inventory_changes_block(self):
        for hosts in (fleet()["hosts"][:2], [*fleet()["hosts"], host("extra")]):
            with self.subTest(count=len(hosts)):
                self.inventories["candidate"] = evidence(*hosts)
                self.assert_plan_blocked("inventories differ")

    def test_dropped_smoke_capability_blocks(self):
        for label in (BETA, LAB):  # An advisory host cannot lose it either.
            with self.subTest(label=label):
                self.hosts["base"][label]["smoke"] = True
                self.hosts["candidate"][label]["smoke"] = False
                self.assert_plan_blocked("dropped")
                self.hosts["candidate"][label]["smoke"] = True

    def test_failed_check_reports_the_base_result(self):
        self.failing = {"candidate"}
        code, err, _ = self.plan()
        self.assertEqual(code, 1)
        self.assertIn("base: passed", err)


class BuildTests(TempCase):
    def setUp(self):
        super().setUp()
        self.commands = []
        self.failing = set()  # (side, word in command)
        self.replies = {}
        self.executable, self.inspected = True, []
        self.use(make_manifest())

    def use(self, manifest):
        self.manifest = manifest
        self.digest = validate.write_json(self.dir / "manifest.json", manifest)

    def build(self, row_id, runner=None, scope=None):
        rows = {s: validate.rows(self.manifest, s)[row_id] for s in ("base", "candidate")}

        def run(command, directory, log, allowed=None):
            words = " ".join(command)
            self.commands.append((words, directory))
            name = directory.name if directory.name in rows else "base"
            if any(s == name and word in words for s, word in self.failing):
                raise InventoryError("exit code 1")
            for word, reply in self.replies.items():
                if word in words:
                    return reply
            row = rows[name]
            for word, reply in (
                ("currentSystem", row["platform"]),
                (".drvPath", row["drvPath"]),
                ("--print-out-paths", row["outPath"] + "\n"),
            ):
                if word in words:
                    return reply.encode()
            return b""

        def is_executable(path):
            self.inspected.append(str(path))
            return self.executable

        machine = "x86_64" if rows["base"]["platform"].startswith("x86") else "arm64"
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(validate, "run", side_effect=run))
            stack.enter_context(
                mock.patch.object(validate, "is_executable", side_effect=is_executable)
            )
            stack.enter_context(mock.patch.object(validate, "check_checkout"))
            stack.enter_context(
                mock.patch.object(validate.platform, "machine", return_value=machine)
            )
            code, _, err = self.cli(
                "build",
                f"--manifest={self.dir / 'manifest.json'}",
                f"--digest={self.digest}",
                f"--id={row_id}",
                f"--runner={runner or rows['base']['runner']}",
                f"--scope={scope or rows['base']['scope']}",
                f"--base={self.dir / 'base'}",
                f"--candidate={self.dir / 'candidate'}",
                f"--output={self.dir / 'row'}",
            )
        path = self.dir / f"row/row-{row_id}.json"
        return code, err, json.loads(path.read_text()) if path.exists() else None

    def words(self):
        return [words for words, _ in self.commands]

    def test_every_platform_produces_acceptable_evidence(self):
        documents = {}
        for row_id in (*REQUIRED, *ADVISORY):
            code, err, documents[row_id] = self.build(row_id)
            self.assertEqual((code, err), (0, ""))
        github = make_github(self.manifest)
        required = [documents[row_id] for row_id in REQUIRED]
        self.assertEqual(
            validate.problems(self.manifest, self.digest, required, github), []
        )
        for row_id in ADVISORY:
            found = validate.row_problems(documents[row_id], self.manifest, self.digest)
            self.assertEqual(found, [])

    def test_a_host_is_built_only_in_its_own_scope(self):
        for row_id, scope in ((LAB, "required"), (MAC, "required"), (ALPHA, "advisory")):
            with self.subTest(row_id=row_id):
                code, err, document = self.build(row_id, scope=scope)
                self.assertEqual((code, document, self.commands), (1, None, []))
                self.assertIn("unknown row", err)

    def test_linux_commands_and_trusted_smoke(self):
        self.build(BETA)
        self.assertTrue(any("--dry-run" in words for words in self.words()))
        smoke = [(w, d) for w, d in self.commands if "check-oci-tools.sh" in w]
        script = ROOT / "scripts/check-oci-tools.sh"
        out = validate.rows(self.manifest)[BETA]["outPath"]
        self.assertEqual(smoke, [(f"bash {script} {out}", ROOT)])
        self.commands.clear()
        self.build(ALPHA)
        self.assertFalse(any("check-oci-tools" in words for words in self.words()))

    def test_no_flake_command_may_change_the_lock_file(self):
        for row_id, count in ((ALPHA, 4), (MAC, 3)):
            with self.subTest(row_id=row_id):
                self.commands.clear()
                self.build(row_id)
                # currentSystem reads no flake, and "nix --version" no lock file.
                skipped = ("currentSystem", "--version")
                nix = [w.split() for w in self.words() if w.startswith("nix ")]
                nix = [w for w in nix if not any(word in " ".join(w) for word in skipped)]
                self.assertEqual(len(nix), count)
                for words in nix:
                    flags = {"--no-write-lock-file", "--no-update-lock-file"}
                    self.assertTrue(flags <= set(words), words)

    def test_darwin_builds_and_inspects_but_never_runs_activation(self):
        self.build(MAC)
        row = validate.rows(self.manifest)[MAC]
        builds = [w for w in self.words() if "--print-out-paths" in w]
        self.assertEqual(len(builds), 1)
        self.assertTrue(builds[0].endswith(f" .#{row['selector']}"))
        self.assertNotIn("--dry-run", builds[0])
        self.assertEqual(self.inspected, [f"{row['outPath']}/activate"])
        joined = "\n".join(self.words())
        for word in ("sudo", "darwin-rebuild", "switch", "activate"):
            self.assertNotIn(word, joined)

    def test_darwin_output_without_executable_activation_fails(self):
        self.executable = False
        code, _, document = self.build(MAC)
        self.assertEqual(code, 1)
        self.assertEqual(document["checks"]["build"]["status"], "passed")
        self.assertEqual(document["checks"]["activation-script"]["status"], "failed")
        # The base has to be built again before its output can be inspected.
        expected = {"build": "passed", "activation-script": "failed"}
        self.assertEqual(document["base"], expected)

    def test_activation_is_not_inspected_without_a_verified_build(self):
        self.replies = {"--print-out-paths": b"other"}
        _, _, document = self.build(MAC)
        self.assertEqual(document["checks"]["activation-script"]["status"], "failed")
        self.assertEqual(self.inspected, [])

    def test_is_executable_reads_only_file_metadata(self):
        path = self.dir / "activate"
        self.assertFalse(validate.is_executable(path))
        path.write_text("#!/bin/sh\ntouch ran\n")
        for mode, expected in ((0o444, False), (0o555, True)):
            path.chmod(mode)
            self.assertIs(validate.is_executable(path), expected)
        self.assertFalse(validate.is_executable(self.dir))
        self.assertFalse((self.dir / "ran").exists())

    def test_candidate_only_failure_is_compared_with_base(self):
        self.failing = {("candidate", "--print-out-paths")}
        code, _, document = self.build(BETA)
        self.assertEqual(code, 1)
        self.assertEqual(document["checks"]["build"]["status"], "failed")
        # Smoke needs a build, so its failure replays both on the base.
        self.assertEqual(document["checks"]["smoke"]["status"], "failed")
        self.assertEqual(document["base"], {"build": "passed", "smoke": "passed"})

    def test_failure_shared_with_base_stays_failed(self):
        self.failing = {("candidate", "flake check"), ("base", "flake check")}
        code, _, document = self.build(ALPHA)
        self.assertEqual(code, 1)
        self.assertEqual(document["checks"]["flake-check"]["status"], "failed")
        self.assertEqual(document["base"], {"flake-check": "failed"})

    def test_baseline_probe_does_not_replay_itself(self):
        self.use(make_manifest(candidate=B))
        self.failing = {("candidate", "flake check")}
        code, _, document = self.build(ALPHA)
        self.assertEqual((code, document["base"]), (1, {}))

    def test_unexpected_observations_fail(self):
        for word, check in (
            ("currentSystem", "platform"),
            (".drvPath", "identity"),
            ("--print-out-paths", "build"),
        ):
            with self.subTest(check=check):
                self.replies = {word: b"other"}
                code, _, document = self.build(ALPHA)
                self.assertEqual(code, 1)
                self.assertEqual(document["checks"][check]["status"], "failed")

    def test_unknown_row_runner_or_digest_blocks_before_running(self):
        code, _, document = self.build(ALPHA, runner="macos-15")
        self.assertEqual((code, document, self.commands), (1, None, []))
        self.digest = "0" * 64
        code, _, document = self.build(ALPHA)
        self.assertEqual((code, document, self.commands), (1, None, []))


class RunTests(TempCase):
    def python(self, code, **options):
        command = [sys.executable, "-c", code]
        return validate.run(command, self.dir, self.dir / "log", **options)

    def stderr(self, text, **options):
        return self.python(f"import sys; sys.stderr.write({text!r})", **options)

    def test_returns_stdout_and_logs_both_streams(self):
        code = "import sys; print('out'); print('err', file=sys.stderr)"
        self.assertEqual(self.python(code), b"out\n")
        log = (self.dir / "log").read_text()
        self.assertIn("err", log)
        self.assertIn("out", log)

    def test_failure_and_missing_program_block(self):
        with self.assertRaisesRegex(InventoryError, "exit code 4"):
            self.python("raise SystemExit(4)")
        with self.assertRaisesRegex(InventoryError, "cannot run"):
            validate.run(["/nonexistent"], self.dir, self.dir / "log")

    def test_nix_warnings_block_but_build_logs_do_not(self):
        for text in (
            "warning: x\n",
            "evaluation warning: x\n",
            "trace: warning: x\n",
            "ok\n\x1b[35;1mwarning:\x1b[0m x\n",
        ):
            with self.subTest(text=text), self.assertRaisesRegex(InventoryError, "warning"):
                self.stderr(text)
        self.stderr("gcc> foo.c:1: warning: unused\ngcc> warning: x\n")

    def test_errors_never_quote_the_output(self):
        for code in ("", "; raise SystemExit(1)"):
            text = "warning: hunter2 ::error::x\n"
            with self.subTest(code=code), self.assertRaises(InventoryError) as caught:
                self.python(f"import sys; sys.stderr.write('warning: ' + {text!r}){code}")
            # The label quotes the command, so compare only what follows it.
            message = str(caught.exception).split(f"in {self.dir}: ")[1]
            self.assertNotIn("hunter2", message)
            self.assertRegex(message, "warnings|exit code 1")

    def test_printed_errors_cannot_form_workflow_commands(self):
        error = InventoryError("x\n::error::y\r##[warning]z")
        with mock.patch.object(validate, "load_json", side_effect=error):
            code, out, err = self.cli(
                "plan", "--identity=i", "--base=b", "--candidate=c", "--output=o"
            )
        self.assertEqual((code, out, len(err.splitlines())), (1, "", 1))
        self.assertNotIn("::", err)
        self.assertNotIn("##[", err)

    def test_only_the_omitted_systems_warning_can_be_allowed(self):
        omitted = (
            "warning: The check omitted these incompatible systems: aarch64-darwin, "
            "x86_64-linux\nUse '--all-systems' to check all.\n"
        )
        with self.assertRaises(InventoryError):
            self.stderr(omitted)
        self.stderr(omitted, allowed=validate.OMITTED)
        with self.assertRaises(InventoryError):
            self.stderr(omitted + "warning: x\n", allowed=validate.OMITTED)

    def test_children_do_not_inherit_actions_variables(self):
        names = ("GH_TOKEN", "GITHUB_TOKEN", "GITHUB_ENV", "ACTIONS_RUNTIME_TOKEN")
        with mock.patch.dict(os.environ, dict.fromkeys(names, "x")):
            out = self.python("import os; print(*os.environ)").decode().split()
        self.assertEqual(set(names) & set(out), set())
        self.assertIn("PATH", out)


class PreflightTests(TempCase):
    FLAKE = "\n".join(
        (
            'nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-26.05-darwin";',
            'nix-darwin.url = "github:nix-darwin/nix-darwin/nix-darwin-26.05";',
            'home-manager.url = "github:nix-community/home-manager/release-26.05";',
        )
    )

    def setUp(self):
        super().setUp()
        self.repo = self.dir / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        (self.repo / "flake.nix").write_text(self.FLAKE)
        (self.repo / "flake.lock").write_text("{}")
        self.git("add", ".")
        self.old = self.commit()
        self.base = self.commit()
        self.refs = {"branch": "main", "head": self.base, "deploy": self.old}

    def git(self, *args):
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        command = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        result = subprocess.run(
            [*command, *args], cwd=self.repo, env=env, check=True, stdout=subprocess.PIPE
        )
        return result.stdout.decode().strip()

    def commit(self):
        # A unique message: equal commits made in the same second share one SHA.
        self.count = getattr(self, "count", 0) + 1
        self.git("commit", "-q", "--allow-empty", "-m", f"commit {self.count}")
        return self.git("rev-parse", "HEAD")

    def branch(self, start, name="candidate"):
        self.git("checkout", "-q", "-b", name, start)
        commit = self.commit()
        self.git("checkout", "-q", "main")
        return commit

    def preflight(self, candidate, ref="refs/heads/main", retry=""):
        validate.write_json(self.dir / "refs.json", self.refs)
        output = self.dir / "identity.json"
        output.unlink(missing_ok=True)
        code, _, err = self.cli(
            "preflight",
            "--repository=owner/repo",
            f"--ref={ref}",
            f"--base={self.base}",
            f"--candidate={candidate}",
            "--run-id=7",
            "--run-attempt=1",
            f"--git={self.repo}",
            f"--output={output}",
            f"--refs={self.dir / 'refs.json'}",
            f"--retry-run-id={retry}",
            f"--previous={self.dir / 'previous'}",
            f"--github-output={self.dir / 'github-output'}",
        )
        return code, err, json.loads(output.read_text()) if output.exists() else None

    def test_retry_names_the_latest_attempt_of_a_matching_run(self):
        run = {**make_github(make_manifest())["run"], "id": 5, "head_sha": self.base}
        self.refs["source"] = {"run": {**run, "status": "completed"}, "jobs": []}
        self.assertEqual(self.preflight(self.base, retry="5")[:2], (0, ""))
        outputs = (self.dir / "github-output").read_text()
        self.assertEqual(outputs, "retry_run_id=5\nretry_attempt=2\n")
        saved = json.loads((self.dir / "previous/source.json").read_text())
        self.assertEqual(saved, self.refs["source"])
        for change in ({"head_sha": self.old}, {"status": "queued"}, {"id": 6}):
            with self.subTest(change=change):
                self.refs["source"]["run"] = {**run, "status": "completed", **change}
                self.assertEqual(self.preflight(self.base, retry="5")[0], 1)

    def test_malformed_retry_run_id_is_rejected(self):
        for value in ("x", "-5", "0", "5 ", "5\n", "5;id", "٥", "1" * 21):
            with self.subTest(value=value):
                code, err, identity = self.preflight(self.base, retry=value)
                self.assertEqual((code, identity), (1, None))
                self.assertIn("not a run ID", err)
        self.assertFalse((self.dir / "github-output").exists())

    def test_base_itself_and_descendants_are_accepted(self):
        for candidate in (self.base, self.branch(self.base)):
            code, err, identity = self.preflight(candidate)
            self.assertEqual((code, err), (0, ""))
            validate.check_identity(identity)
            self.assertEqual(identity["candidate"]["commit"], candidate)
            self.assertEqual(identity["base"]["release"], "26.05")
            self.assertEqual(identity["deploy"], self.old)

    def test_siblings_and_ancestors_block(self):
        for candidate in (self.branch(self.old), self.old):
            code, err, identity = self.preflight(candidate)
            self.assertEqual((code, identity), (1, None))
            self.assertIn("merge-base", err)

    def test_commit_outside_every_branch_blocks(self):
        candidate = self.branch(self.base)
        self.git("branch", "-q", "-D", "candidate")
        code, err, _ = self.preflight(candidate)
        self.assertEqual(code, 1)
        self.assertIn("not on a branch", err)

    def test_only_full_commit_ids_are_accepted(self):
        tree = self.git("rev-parse", "HEAD^{tree}")
        for value in ("", "main", self.base[:12], self.base.upper(), f"{self.base}\n", tree):
            with self.subTest(value=value):
                self.assertEqual(self.preflight(value)[0], 1)

    def test_other_branch_or_moved_main_blocks(self):
        self.assertEqual(self.preflight(self.base, ref="refs/heads/other")[0], 1)
        self.refs["head"] = self.old
        code, err, _ = self.preflight(self.base)
        self.assertEqual(code, 1)
        self.assertIn("moved", err)

    def test_checkout_must_be_exact_and_clean(self):
        expected = validate.describe(self.repo, self.base)
        validate.check_checkout(self.repo, expected)
        with self.assertRaises(InventoryError):
            validate.check_checkout(self.repo, {**expected, "commit": self.old})
        (self.repo / "flake.lock").write_text("{ }")
        with self.assertRaises(InventoryError):
            validate.check_checkout(self.repo, expected)


class WorkflowTests(unittest.TestCase):
    INSTALLER = "DeterminateSystems/nix-installer-action@"

    def setUp(self):
        self.path = ROOT / validate.WORKFLOW
        self.text = self.path.read_text()

    def test_read_only_manual_and_credential_free(self):
        triggers = re.search(r"^on:\n(.*?)^\S", self.text, re.M | re.S)[1]
        self.assertEqual(re.findall(r"^  (\w+):", triggers, re.M), ["workflow_dispatch"])
        self.assertIsNone(re.search(r":\s*write", self.text))
        for word in ("secrets.", "sudo", "cachix-action", "git push"):
            self.assertNotIn(word, self.text)
        checkouts = self.text.count("uses: actions/checkout@")
        self.assertGreater(checkouts, 0)
        self.assertEqual(self.text.count("persist-credentials: false"), checkouts)

    def test_actions_reuse_pins_from_existing_workflows(self):
        pattern = r"uses: (\S+@[0-9a-f]{40})\b"
        existing = set()
        for path in self.path.parent.glob("*.yml"):
            if path != self.path:
                existing |= set(re.findall(pattern, path.read_text()))
        pins = re.findall(pattern, self.text)
        self.assertEqual(len(pins), self.text.count("uses:"))
        # The installer has its own pin; see the next test.
        others = {pin for pin in pins if not pin.startswith(self.INSTALLER)}
        self.assertLessEqual(others, existing)

    def test_nix_is_installed_without_settings_that_warn(self):
        pin = f"{self.INSTALLER}c5a866b6ab867e88becbed4467b93592bce69f8a # v21"
        installers = re.findall(rf"uses: ({re.escape(self.INSTALLER)}.*)", self.text)
        self.assertEqual(installers, [pin, pin])
        for setting in ("determinate: false", 'github-token: ""'):
            self.assertEqual(self.text.count(setting), 2)
        for word in ("extra-conf", "substituters", "nix-community"):
            self.assertNotIn(word, self.text)

    def test_shell_never_interpolates_expressions(self):
        for block in re.findall(r"^( +)run: (.*(?:\n\1  .*)*)", self.text, re.M):
            self.assertNotIn("${{", block[1])

    def test_matrix_is_selected_only_by_the_plan(self):
        matrix = re.findall(r"^      matrix:\n((?:        .*\n)+)", self.text, re.M)
        expected = "include: ${{ fromJSON(needs.plan.outputs.matrix) }}"
        self.assertEqual([block.strip() for block in matrix], [expected])
        # No job or step singles out a host, and runners depend only on the platform.
        self.assertNotRegex(self.text, r"if:.*matrix\.")
        families = validate.inventory.FAMILIES.values()
        platforms = {name for _, allowed in families for name in allowed}
        self.assertEqual(set(validate.RUNNERS), platforms)

    def test_plan_and_aggregate_require_the_default_branch_before_checkout(self):
        ref = "format('refs/heads/{0}', github.event.repository.default_branch)"
        guard = f"github.ref == {ref}"
        for job, condition in (("plan", guard), ("aggregate", f"always() && {guard}")):
            with self.subTest(job=job):
                block = re.search(rf"^  {job}:\n((?:    .*\n|\n)+)", self.text, re.M)[1]
                settings = block.split("    steps:\n")[0]
                self.assertIn(f"    if: {condition}\n", settings)
        self.assertIn("validate.py preflight", self.text)

    def test_only_json_is_uploaded(self):
        pattern = r"uses: actions/upload-artifact@.*\n(?: {8,}.*\n)*? +path: (.*)"
        paths = re.findall(pattern, self.text)
        self.assertEqual(len(paths), self.text.count("actions/upload-artifact@"))
        names = ("plan/*.json", "row/row-*.json", "report.json")
        self.assertEqual(paths, [f"${{{{ runner.temp }}}}/{name}" for name in names])


if __name__ == "__main__":
    unittest.main()
