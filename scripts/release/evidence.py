"""Verify the GitHub evidence of a successful validate-release run.

verify() fetches the plan and report that validate.py uploaded, checks them again with the
functions that produced them, and compares them with GitHub's own records and with Git. It
only reads: nothing from the candidate is evaluated, built or run, and nothing is published.

GH_TOKEN needs read access to actions and contents. The caller remains responsible for the
owner's approval, for ancestry and branch checks, and for classifying the release.
"""

import datetime
import hashlib
import io
import os
import re
import tempfile
import urllib.request
import zipfile
import zlib
from pathlib import Path

import deployment
import validate
from inventory import NAME, parse_json, require, require_fields
from prepare import MAX_BYTES

BRANCH = "main"
REPOSITORY = re.compile(r"[A-Za-z0-9-]+/(?!\.{1,2}$)[A-Za-z0-9._-]+")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
MAX_AGE = datetime.timedelta(hours=24)
CLOCK_SKEW = datetime.timedelta(minutes=5)
# Every file in each artifact, and the one that is used.
ARTIFACTS = {
    "plan": (("base.json", "candidate.json", "manifest.json"), "manifest.json"),
    "report": (("report.json",), "report.json"),
}
COMPRESSION = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)


class HttpsRedirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects to HTTPS only; the URL is signed, so errors must not quote it."""

    def redirect_request(self, request, response, code, message, headers, url):
        require(url.startswith("https://"), "artifact download: redirect without HTTPS")
        return super().redirect_request(request, response, code, message, headers, url)


def download(path):
    """Read a bounded body from the GitHub API, which redirects to its artifact storage."""
    request = urllib.request.Request(
        f"{validate.API}/{path}", headers={"User-Agent": "release-evidence"}
    )
    # Unredirected headers are not sent to the storage host.
    request.add_unredirected_header("Authorization", f"Bearer {os.environ['GH_TOKEN']}")
    opener = urllib.request.build_opener(HttpsRedirects)
    with opener.open(request, timeout=60) as response:
        data = response.read(MAX_BYTES + 1)
    require(len(data) <= MAX_BYTES, f"{path}: exceeds {MAX_BYTES} bytes")
    return data


def elapsed(timestamp):
    """Return the time since an ISO 8601 timestamp; negative if it is in the future."""
    now, then = map(datetime.datetime.fromisoformat, (validate.now(), timestamp))
    return now - then


def check_fresh(timestamp, label):
    fresh = -CLOCK_SKEW <= elapsed(timestamp) <= MAX_AGE
    require(fresh, f"{label}: {timestamp} is not within the last 24 hours")


def check_run_id(value):
    require(type(value) is int and value > 0, f"not a run ID: {value!r}")


def check_request(repository, run_id, commits, hosts):
    valid = isinstance(repository, str) and REPOSITORY.fullmatch(repository)
    require(valid, f"not a repository name: {repository!r}")
    check_run_id(run_id)
    for commit in commits:
        valid = isinstance(commit, str) and validate.SHA.fullmatch(commit)
        require(valid, f"not a full lowercase commit SHA: {commit!r}")
    valid = isinstance(hosts, list) and hosts and hosts == sorted(set(hosts))
    valid = valid and all(NAME.fullmatch(name) for name in hosts)
    require(valid, f"not a sorted list of host names: {hosts!r}")


def describe_sides(checkout, base, candidate):
    """Describe both commits from the trusted checkout, which must be at base."""
    sides = {
        "base": validate.describe(checkout, base),
        "candidate": validate.describe(checkout, candidate),
    }
    for side, commit in (("base", base), ("candidate", candidate)):
        require(sides[side]["commit"] == commit, f"{side}: not a commit: {commit}")
    head = validate.describe(checkout, "HEAD")["commit"]
    require(head == base, f"checkout: expected {base}, found {head}")
    return sides


def unpack(data, names, label):
    """Read the files of a zip archive in memory; it must hold exactly names."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members, files = archive.infolist(), {}
            exact = sorted(member.filename for member in members) == sorted(names)
            require(exact, f"{label}: unexpected files, not {', '.join(names)}")
            size = sum(member.file_size for member in members)
            require(size <= MAX_BYTES, f"{label}: {size} bytes uncompressed")
            for member in members:
                known = member.compress_type in COMPRESSION
                require(known, f"{label}: unsupported compression")
                with archive.open(member) as handle:
                    # A bounded read, because the declared size can be a lie. Reading past
                    # it reaches the end of the member, where zipfile checks the CRC.
                    files[member.filename] = handle.read(member.file_size + 1)
            return files
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as error:
        raise validate.InventoryError(f"{label}: invalid zip archive: {error}") from error


def fetch_artifact(repository, run_id, run, kind, contents=None):
    """Return the relevant file of one artifact that belongs to this attempt of a run.

    contents describes an artifact of another workflow, like an entry of ARTIFACTS.
    """
    name = f"release-{kind}-{run_id}-{run['run_attempt']}"
    label = f"artifact {name}"
    query = f"artifacts?name={name}&per_page=100"
    page = validate.api(f"repos/{repository}/actions/runs/{run_id}/{query}")
    found = page["artifacts"]
    single = page["total_count"] == len(found) == 1
    require(single, f"{label}: found {page['total_count']}")
    record = found[0]
    require(record["name"] == name, f"{label}: unexpected name {record['name']!r}")
    origin = record["workflow_run"] or {}
    same = (origin.get("id"), origin.get("head_sha")) == (run_id, run["head_sha"])
    require(same, f"{label}: belongs to another run")
    artifact_id, size, digest = record["id"], record["size_in_bytes"], record["digest"]
    valid = type(artifact_id) is int and artifact_id > 0
    require(valid, f"{label}: invalid ID {artifact_id!r}")
    left = -elapsed(record["expires_at"])
    available = record["expired"] is False and left > datetime.timedelta(0)
    require(available, f"{label}: expired")
    valid = type(size) is int and 0 < size <= MAX_BYTES
    require(valid, f"{label}: unacceptable size {size!r}")
    valid = isinstance(digest, str) and DIGEST.fullmatch(digest)
    require(valid, f"{label}: invalid digest {digest!r}")
    data = download(f"repos/{repository}/actions/artifacts/{artifact_id}/zip")
    actual = f"sha256:{hashlib.sha256(data).hexdigest()}"
    require(actual == digest, f"{label}: expected digest {digest}, found {actual}")
    names, wanted = contents or ARTIFACTS[kind]
    return unpack(data, names, label)[wanted]


def fetch_evidence(repository, run_id, run, directory):
    """Save a run's plan/manifest.json and report/report.json, as validate.reuse expects."""
    for kind, (_, wanted) in ARTIFACTS.items():
        data = fetch_artifact(repository, run_id, run, kind)
        (directory / kind).mkdir(parents=True)
        (directory / kind / wanted).write_bytes(data)


def verify_retry(repository, manifest, directory):
    """Select the reused rows again from their source run.

    Return GitHub's records of that run and what the report must say about the retry.
    """
    run_id = manifest["retry"]["runId"]
    check_run_id(run_id)
    source = validate.github_source(repository, run_id)
    attempt = source["run"]["run_attempt"]
    identity = {**manifest["identity"], "runId": run_id, "runAttempt": attempt}
    validate.check_source(identity, source)
    fetch_evidence(repository, run_id, source["run"], directory)
    record, selected = validate.reuse(manifest, directory, source)
    matches = record == manifest["retry"]
    require(matches, f"retry record: expected {record}, found {manifest['retry']}")
    urls = {job["name"]: job["html_url"] for job in source["jobs"]}
    return source, {
        **record,
        "assigned": sorted(validate.targets(manifest)),
        "rows": list(selected.values()),
        "jobs": {row_id: urls[f"validate {row_id}"] for row_id in selected},
    }


def check_latest(repository, run_id, run):
    """Require that a run is unchanged after the slower reads, and still fresh."""
    latest = validate.api(f"repos/{repository}/actions/runs/{run_id}")
    for key in ("status", "conclusion", "run_attempt"):
        same = latest[key] == run[key]
        require(same, f"run {run_id} was superseded: {key} is now {latest[key]!r}")
    check_fresh(latest["run_started_at"], f"run {run_id}")


def report_problems(report, manifest, jobs, retry):
    """Compare a report with what the aggregator writes for a validated run.

    rows are covered by validate.problems, and manifest by validate.load_manifest.
    """
    expected = {
        "schema": validate.SCHEMA,
        "status": "validated",
        "identity": manifest["identity"],
        "scope": manifest["scope"],
        "jobs": {job["name"]: job["html_url"] for job in jobs},
        "reasons": [],
        "authorization": "none",
        "onDevice": validate.on_device(manifest),
    }
    if retry:
        expected["retry"] = retry
    require_fields(report, (*expected, "manifest", "rows", "finishedAt"), "report")
    check_fresh(report["finishedAt"], "report")
    return [f"report: {k} does not match" for k, v in expected.items() if report[k] != v]


def verify(
    repository: str,
    run_id: int,
    base: str,
    candidate: str,
    deploy: str,
    checkout: Path,
    hosts: list[str],
) -> str:
    """Return the SHA-256 digest of the raw report of a run that validated candidate.

    checkout is a trusted, full Git checkout at base in which candidate was fetched. hosts are
    the sorted names of the managed hosts, which the run must have required exactly. Any
    missing, stale, ambiguous or contradictory evidence raises, as does a failed request:
    InventoryError or another of validate.FAILURES.
    """
    check_request(repository, run_id, (base, candidate, deploy), hosts)
    sides = describe_sides(checkout, base, candidate)
    current = validate.github_source(repository, run_id)
    run = current["run"]
    identity = {
        "repository": repository,
        "branch": BRANCH,
        "runId": run_id,
        "runAttempt": run["run_attempt"],
        "deploy": deploy,
        **sides,
    }
    found = validate.run_problems(identity, run)
    require(not found, "; ".join(found))
    conclusion = run["conclusion"]
    require(conclusion == "success", f"run {run_id}: conclusion is {conclusion!r}")

    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp, "current")
        fetch_evidence(repository, run_id, run, directory)
        data = (directory / "report/report.json").read_bytes()
        report = parse_json(data, "report")
        digest = report["manifest"]
        manifest = validate.load_manifest(directory / "plan/manifest.json", digest)
        matches = manifest["identity"] == identity
        require(matches, f"identity: expected {identity}, found {manifest['identity']}")
        required, expected = manifest["scope"]["required"], deployment.host_ids(hosts)
        matches = required == expected
        require(matches, f"managed hosts: expected {expected}, the run required {required}")
        source, retry = None, None
        if "retry" in manifest:
            source, retry = verify_retry(repository, manifest, Path(temp, "source"))

    # Everything slow is done, so notice whatever changed meanwhile. Refs come last.
    if source:
        check_latest(repository, retry["runId"], source["run"])
    check_latest(repository, run_id, run)
    github = {**current, "refs": validate.github_refs(repository)}

    found = report_problems(report, manifest, current["jobs"], retry)
    found += validate.problems(manifest, digest, report["rows"], github)
    for job in current["jobs"]:
        if job["name"] == "aggregate":  # Not covered above: it was running back then.
            found += validate.job_problems(identity, job)
    require(not found, "; ".join(found))
    return hashlib.sha256(data).hexdigest()
