#!/usr/bin/env python3
"""Plan and report the builds of the hosts that no release waits for.

prepare  verify a completed run of validate-release.yml; write its manifest and the matrix
report   reconcile the advisory rows with GitHub's job records; write a report

The builds in between use validate.py build --scope=advisory. Both commands only read: they
need a token for the GitHub API, and never run Nix or anything of the candidate. The result
is never release evidence: validate.py and evidence.py reject these rows, jobs and runs.

Exit 0 means that nothing failed, 1 that something failed or is missing, 2 a usage error.
"""

import argparse
import json
import sys
import tempfile
from pathlib import Path

import evidence
import validate
from inventory import require

WORKFLOW = ".github/workflows/advise-release.yml"
JOBS = ("prepare", "advise", "report")


def prepare(args):
    require(validate.RUN_ID.fullmatch(args.source), f"not a run ID: {args.source!r}")
    source = validate.github_source(args.repository, int(args.source))
    run = source["run"]
    # A blocked run counts as well: its plan is good, or full_run fails below.
    conclusion = run["conclusion"]
    valid = conclusion in ("success", "failure")
    require(valid, f"run {args.source}: conclusion is {conclusion!r}")
    expected = {
        "repository": args.repository,
        "branch": evidence.BRANCH,
        "runId": int(args.source),
        "runAttempt": run["run_attempt"],
        "base": {"commit": args.base},
    }
    validate.check_source(expected, source)

    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp, "source")
        evidence.fetch_evidence(args.repository, int(args.source), run, directory)
        report = validate.load_json(directory / "report/report.json")
        path = directory / "plan/manifest.json"
        manifest = validate.load_manifest(path, report["manifest"])
        data = path.read_bytes()
    identity = manifest["identity"]
    candidate = identity["candidate"]["commit"]
    expected.update(evidence.describe_sides(args.git, args.base, candidate))
    expected["deploy"] = identity["deploy"]
    require(identity == expected, f"identity: expected {expected}, found {identity}")
    validate.check_ancestry(args.git, args.base, candidate)

    selected = {}
    if "retry" not in manifest:  # The full run that it retries has its own advisory run.
        validate.full_run(manifest, report, source)
        selected = validate.scoped(manifest, "advisory")
    matrix = json.dumps(validate.make_matrix(selected))
    args.output.mkdir(parents=True)
    (args.output / "manifest.json").write_bytes(data)
    outputs = {"digest": report["manifest"], "candidate": candidate, "matrix": matrix}
    with open(args.github_output, "a") as handle:
        handle.writelines(f"{key}={value}\n" for key, value in outputs.items())
    return 0


def reconcile(args, result):
    """Fill in result; whatever is already there is kept if this fails."""
    require(args.digest, "the prepare job did not verify the source run; see its log")
    manifest = validate.load_manifest(args.manifest, args.digest)
    identity = manifest["identity"]
    actual = (identity["repository"], identity["runId"], identity["base"]["commit"])
    expected = (args.repository, args.source, args.base)
    require(actual == expected, f"source: expected {expected}, manifest has {actual}")
    result["candidate"] = identity["candidate"]["commit"]
    if "retry" in manifest:
        full = manifest["retry"]["runId"]
        result.update(status="skipped", note=f"A retry of run {full}, which is advised itself.")
        return
    selected = validate.scoped(manifest, "advisory")
    if not selected:
        result.update(status="none", note="Every host is required, so none is advisory.")
        return

    hosts = [{"id": row_id, "conclusion": "unknown", "url": None} for row_id in selected]
    result["hosts"] = hosts
    paths = sorted(args.evidence.rglob("row-*.json"))
    result["rows"] = [validate.load_json(path) for path in paths]
    attempt = f"repos/{args.repository}/actions/runs/{args.run_id}/attempts/{args.run_attempt}"
    jobs = validate.github_jobs(attempt, running="report")
    named = {job["name"]: job for job in jobs}
    for host in hosts:
        if job := named.get(f"advise {host['id']}"):
            host.update(conclusion=job["conclusion"] or "unknown", url=job["html_url"])
    # The rows name the source run, whose plan they follow; the jobs belong to this run.
    own = {"base": identity["base"], "runId": args.run_id, "runAttempt": args.run_attempt}
    found = validate.job_set_problems(own, jobs, selected, JOBS)
    found += validate.evidence_problems(manifest, args.digest, result["rows"], selected)
    result["reasons"] += found
    if not found:
        result["status"] = "passed"


def summarize(result):
    url = f"https://github.com/{result['repository']}/actions/runs/{result['source']}"
    lines = [f"## Advisory builds: {result['status']}", ""]
    lines += ["This delays or blocks no release, and authorizes no activation either.", ""]
    lines += [f"- required run: {url}", f"- candidate: `{result['candidate']}`"]
    lines += [f"- `{host['id']}`: {host['conclusion']}" for host in result["hosts"]]
    lines += ["", result["note"], ""]
    lines += [f"- {validate.quote(reason)}" for reason in result["reasons"]]
    return "\n".join(lines) + "\n"


def report(args):
    result = {
        "schema": validate.SCHEMA,
        "status": "failed",
        "repository": args.repository,
        "source": args.source,
        "runId": args.run_id,
        "runAttempt": args.run_attempt,
        "manifest": args.digest,
        "candidate": None,
        "hosts": [],
        "rows": [],
        "reasons": [],
        "authorization": "none",
        "note": "Each host still needs its on-device check before its own activation.",
    }
    try:
        reconcile(args, result)
    except validate.FAILURES as error:
        result["reasons"].append(f"{type(error).__name__}: {error}")
    result["finishedAt"] = validate.now()
    validate.write_json(args.output, result)
    with open(args.summary, "a") as handle:
        handle.write(summarize(result))
    print(json.dumps({"status": result["status"]}))
    return 1 if result["status"] == "failed" else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Plan and report advisory builds.")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(action, strings, paths, integers=""):
        sub = commands.add_parser(action.__name__)
        sub.set_defaults(action=action)
        for names, kind in ((strings, str), (paths, Path), (integers, int)):
            for name in names.split():
                sub.add_argument(f"--{name}", required=True, type=kind)

    command(prepare, "repository source base", "git output github-output")
    strings, numbers = "repository base digest", "source run-id run-attempt"
    command(report, strings, "manifest evidence output summary", numbers)
    args = parser.parse_args(argv)
    return validate.execute(args.action, args)


if __name__ == "__main__":
    sys.exit(main())
