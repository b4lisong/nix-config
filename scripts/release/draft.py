#!/usr/bin/env python3
"""Publish a rehearsed release update as a draft pull request and request its validation.

gate      tell the workflow whether the decision allows a draft at all
publish   check the proposal again, then write the reserved branch and its draft
dispatch  start validate-release.yml once for the live draft

Only .github/workflows/draft-release.yml runs these, from a trusted checkout of main. The
candidate is data: nothing here evaluates or runs it. Any state that is not recognized stops
the run, and no write is ever repeated. Exit 0 means success, 1 stopped, 2 a usage error. See
docs/release-draft.md, also for how to recover.
"""

import argparse
import collections
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import evidence
import prepare
import promote
import validate
from decision import MAX_FILE
from inventory import InventoryError, parse_json, require
from promote import HOLD, changed_paths, check_head, clean, network, output, read_refs, summarize
from validate import git

WORKFLOW = ".github/workflows/draft-release.yml"
PREFIX = "automated/release-"
VALIDATION = "actions/workflows/validate-release.yml"
PAGES = 10  # Of 100 validation runs each. More stop the workflow instead of being ignored.
# The run-name of that workflow, which is the only place where a run record names its candidate.
TITLE = "Validate release "
RECEIPT = (("receipt.json",), "receipt.json")
# Names the run that wrote a commit. Anyone can copy it, so it only says which receipt to read.
TRAILER = re.compile(r"^Release-Draft-Run: ([1-9][0-9]{0,19})/([1-9][0-9]{0,3})$", re.M)
BOT = ("github-actions[bot]", "41898282+github-actions[bot]@users.noreply.github.com")
FAILURES = (*promote.FAILURES, *prepare.FAILURES)

Draft = collections.namedtuple("Draft", "tip number id")


# GitHub


def post(path, payload):
    """Send one request that writes; the caller must never repeat it."""
    request = urllib.request.Request(
        f"{validate.API}/{path}",
        data=json.dumps(payload).encode(),
        headers={
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "release-draft",
        },
    )
    request.add_unredirected_header("Authorization", f"Bearer {os.environ['GH_TOKEN']}")
    with urllib.request.urlopen(request, timeout=30) as response:
        return parse_json(response.read(MAX_FILE), path)


def settle(read, label):
    """Repeat a read until it succeeds, because records can lag behind a write."""
    for wait in (0, 2, 5, 10, 15):
        time.sleep(wait)
        try:
            return read()
        except FAILURES as failure:
            error = failure
    raise InventoryError(f"{label}: {type(error).__name__}: {error}")


def validations(repository):
    """Return all validation runs, of any candidate; fail if the listing is not complete.

    Each page is read once and must be full, except the last. A run that starts or disappears
    meanwhile moves the others between pages, so the count must stay and no run may repeat.
    """
    runs, total = [], None
    for number in range(1, PAGES + 1):
        page = validate.api(f"repos/{repository}/{VALIDATION}/runs?per_page=100&page={number}")
        count = page["total_count"]
        require(type(count) is int, f"invalid count of validation runs: {count!r}")
        same = total in (None, count)
        require(same, f"the validation runs changed from {total} to {count} while being read")
        total, limit = count, PAGES * 100
        require(total <= limit, f"{total} validation runs exceed the limit of {limit}")
        runs += page["workflow_runs"]
        complete = len(runs) == min(total, number * 100)
        require(complete, f"{len(runs)} of {total} validation runs are listed on {number} pages")
        if len(runs) == total:
            break
    unique = len({run["id"] for run in runs}) == total
    require(unique, "duplicate validation runs are listed; they changed while being read")
    return runs


def check_idle(runs):
    active = [run["id"] for run in runs if run["status"] != "completed"]
    require(not active, f"validation runs {active} are active; start again when they finished")


def request_problems(repository, base, candidate, run_id, attempt, run):
    """Compare a run record with a validation of exactly candidate on base."""
    identity = {"repository": repository, "branch": "main", "base": {"commit": base}}
    identity.update(runId=run_id, runAttempt=attempt)
    found, title = validate.run_problems(identity, run), run["display_title"]
    if title != TITLE + candidate:
        found.append(f"run title: expected {TITLE + candidate!r}, found {title!r}")
    return found


def find_requested(repository, base, candidate, written, runs):
    """Return the IDs of the runs that validate candidate; fail if that is ambiguous.

    A run since the draft was written must name another commit to count as unrelated. An
    earlier run cannot have been of a commit that did not exist yet.
    """
    exact, ambiguous = [], []
    for run in runs:
        run_id, title = run["id"], str(run["display_title"])
        if not request_problems(repository, base, candidate, run_id, run["run_attempt"], run):
            exact.append(run_id)
        elif title == TITLE + candidate:
            ambiguous.append(run_id)
        elif not re.fullmatch(f"{TITLE}[0-9a-f]{{40}}", title):
            if datetime.datetime.fromisoformat(run["created_at"]) >= written:
                ambiguous.append(run_id)
    # An exact run already prevents another request, so the others no longer matter.
    message = f"ambiguous validation runs {ambiguous}: they may be of {candidate}"
    require(exact or not ambiguous, message)
    return exact


def context(args):
    """Require a run of this workflow on main; return the checkout, repository and commit."""
    directory, env = args.git.resolve(), os.environ
    repository, base = env["GITHUB_REPOSITORY"], env["GITHUB_SHA"]
    expected = {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_WORKFLOW_REF": f"{repository}/{WORKFLOW}@refs/heads/main",
        "GITHUB_WORKFLOW_SHA": base,
    }
    actual = {key: env[key] for key in expected}
    require(actual == expected, f"expected {expected}, found {actual}")
    require(evidence.REPOSITORY.fullmatch(repository), f"not a repository: {repository!r}")
    check_head(directory, base)
    return directory, repository, base


def observe(directory, repository, base, branch):
    """Return the live draft, or None if there is neither a branch nor a pull request.

    main and deploy must be at base without a hold, unless base is None.
    """
    refs = read_refs(directory, branch)
    tip = refs.pop(branch)
    expected = {"main": base, "deploy": base, HOLD: None}
    require(base is None or refs == expected, f"branches: expected {expected}, found {refs}")
    query = f"state=all&head={repository.split('/')[0]}:{branch}&per_page=100"
    found = validate.api(f"repos/{repository}/pulls?{query}")
    if tip is None and found == []:
        return None
    exact = tip and len(found) == 1
    require(exact, f"{branch} is {tip or 'absent'}, without exactly one pull request")
    number = found[0]["number"]
    record = validate.api(f"repos/{repository}/pulls/{number}")
    head, target = record["head"], record["base"]
    actual = {
        "number": record["number"],
        "state": record["state"],
        "draft": record["draft"],
        "auto_merge": record["auto_merge"],
        "base": (target["repo"]["full_name"], target["ref"]),
        "head": (head["repo"]["full_name"], head["ref"], head["sha"]),
    }
    expected = {"number": number, "state": "open", "draft": True, "auto_merge": None}
    expected.update(base=(repository, "main"), head=(repository, branch, tip))
    require(actual == expected, f"pull request: expected {expected}, found {actual}")
    return Draft(tip, number, record["id"])


def make_receipt(repository, run_id, attempt, base, branch, draft):
    return {
        "schema": 1,
        "repository": repository,
        "runId": run_id,
        "runAttempt": attempt,
        "base": base,
        "branch": branch,
        "candidate": draft.tip,
        "pull": draft.number,
        "pullId": draft.id,
    }


def check_owned(directory, repository, branch, draft):
    """Require that a successful run of this workflow wrote the tip; return its record.

    The authority is GitHub's record of the run, the publish job and the artifact, and the
    commit and pull request that the receipt names. Authors and editable text prove nothing.
    """
    tip = draft.tip
    network(directory, "fetch", "--no-tags", "origin", tip)
    found = TRAILER.findall(git(directory, "log", "-1", "--format=%B", tip).decode())
    require(len(found) == 1, f"{tip} does not name the run that wrote it")
    run_id, attempt = map(int, found[0])
    parents = git(directory, "rev-list", "--parents", "--max-count=1", tip).decode().split()
    require(len(parents) == 2, f"{tip} does not have exactly one parent")
    base = parents[1]
    # A run on a tag called main would look like one on the branch.
    git(directory, "merge-base", "--is-ancestor", base, "HEAD")

    path = f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}"
    record = validate.api(path)
    expected = {
        "id": run_id,
        "run_attempt": attempt,
        "head_sha": base,
        "head_branch": "main",
        "event": "workflow_dispatch",
    }
    actual = {key: record[key] for key in expected}
    actual["path"] = record["path"].split("@")[0]
    expected["path"] = WORKFLOW
    for key in ("repository", "head_repository"):
        actual[key], expected[key] = record[key]["full_name"], repository
    require(actual == expected, f"publisher run: expected {expected}, found {actual}")

    jobs = validate.github_jobs(path, running="dispatch")
    jobs = [job for job in jobs if job["name"] == "publish"]
    require(len(jobs) == 1, f"run {run_id} has {len(jobs)} publish jobs")
    identity = {"base": {"commit": base}, "runId": run_id, "runAttempt": attempt}
    problems = validate.job_problems(identity, jobs[0])
    require(not problems, "; ".join(problems))

    data = evidence.fetch_artifact(repository, run_id, record, "draft", RECEIPT)
    receipt = make_receipt(repository, run_id, attempt, base, branch, draft)
    found = parse_json(data, "receipt")
    require(found == receipt, f"receipt: expected {receipt}, found {found}")
    return record


# The proposal


def allows(manifest):
    """Tell whether this is the one decision that leads to a draft."""
    return (
        manifest["state"] == "waiting"
        and manifest["reasons"] == ["validation-required"]
        and manifest["preparation"] == "prepared"
    )


def check_decision(manifest, base):
    """Require the decision that leads to a draft, without any contradiction."""
    require(allows(manifest), "the decision does not allow a draft")
    refs = {"main": base, "deploy": base, HOLD: None}
    expected = {"schema": 1, "base": base, "refs": {"before": refs, "after": refs}}
    expected["authorization"] = "none"
    wrong = [key for key, value in expected.items() if manifest[key] != value]
    if not re.fullmatch(prepare.VERSION, str(manifest["target"])):
        wrong.append("target")
    if set(manifest["files"]) != set(prepare.CHANGED):
        wrong.append("files")
    require(not wrong, f"the decision has an unexpected {', '.join(wrong)}")


def load_rehearsal(directory, digest, base):
    """Return the checked decision and the bytes of the two proposed files."""
    names = {"decision.json", *prepare.CHANGED}
    paths = {path.name: path for path in directory.iterdir()}
    valid = set(paths) == names and all(
        path.is_file() and not path.is_symlink() and path.stat().st_size <= MAX_FILE
        for path in paths.values()
    )
    require(valid, f"the decision needs exactly the files {', '.join(sorted(names))}")
    files = {name: path.read_bytes() for name, path in paths.items()}
    data = files.pop("decision.json")
    found = hashlib.sha256(data).hexdigest()
    require(found == digest, f"decision: expected digest {digest!r}, found {found}")
    manifest = parse_json(data, "decision")
    check_decision(manifest, base)
    for name, data in files.items():
        same = hashlib.sha256(data).hexdigest() == manifest["files"][name]
        require(same, f"{name}: the digest differs from the decision")
    return manifest, files


def check_sources(manifest):
    """Read the announcement, the manual and the upstream branches again."""
    release = prepare.announced_release(prepare.fetch(prepare.FEED))
    documented = prepare.documented_release(prepare.fetch(prepare.MANUAL))
    same = documented == (release["version"], release["released"])
    same = same and release == manifest["release"] and release["version"] == manifest["target"]
    require(same, "the release sources changed since the rehearsal; start again")
    revs = {}
    for alias, (_, _, prefix) in prepare.INPUTS.items():
        revs[alias] = prepare.probe(alias, prefix + release["version"])
        same = revs[alias] == manifest["inputs"][alias]["rev"]
        require(same, f"{alias} moved upstream since the rehearsal; start again")
    return revs


def index_git(directory, index, *arguments, data=b""):
    """Run a Git command on another index than that of the checkout; return its output."""
    command = ["git", "-C", str(directory), *arguments]
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}
    result = subprocess.run(command, input=data, capture_output=True, env=env, check=False)
    message = result.stderr.decode(errors="replace").strip()
    require(result.returncode == 0, f"git {arguments[0]} failed: {message}")
    return result.stdout.decode().strip()


def build(directory, base, files, message):
    """Create a commit on base that has the proposed files, without any reference to it.

    This writes only Git objects and a temporary index. Nothing is checked out.
    """
    with tempfile.TemporaryDirectory() as temp:
        index = Path(temp, "index")
        index_git(directory, index, "read-tree", base)
        for name, data in files.items():
            entry = git(directory, "ls-tree", base, "--", name).decode()
            mode = re.match(r"(100644|100755) blob ", entry)
            require(mode, f"{name}: not a regular file in {base}")
            blob = index_git(directory, index, "hash-object", "-w", "--stdin", data=data)
            entry = f"{mode[1]},{blob},{name}"
            index_git(directory, index, "update-index", "--cacheinfo", entry)
        written = index_git(directory, index, "write-tree")
    user = ("-c", f"user.name={BOT[0]}", "-c", f"user.email={BOT[1]}")
    commit = git(directory, *user, "commit-tree", "-p", base, "-m", message, written)
    return commit.decode().strip()


def check_commit(directory, base, commit, target, revs=None):
    """Require one commit on base that moves only the three release pins to target."""
    _, new = promote.check_candidate(directory, base, commit)
    require(new.release == target, f"{commit}: expected release {target}, found {new.release}")
    changed = changed_paths(directory, base, commit)
    require(changed == prepare.CHANGED, f"{commit}: unexpected changed paths {changed}")
    listings = [git(directory, "ls-tree", side, "--", *changed) for side in (base, commit)]
    before, after = ([line.split()[0] for line in listing.splitlines()] for listing in listings)
    require(before == after, f"{commit}: a file mode changed")
    for alias, (_, _, prefix) in prepare.INPUTS.items():
        prepare.check_pin(new.tree, alias, prefix + target, revs and revs[alias])


# Commands


def report(status, draft, *lines):
    facts = (f"- pull request: #{draft.number}", f"- commit: `{draft.tip}`")
    summarize(f"## Release draft: {status}", "", *facts, *lines, "", "This authorizes nothing.")


def gate(args):
    data = (args.rehearsal / "decision.json").read_bytes()
    manifest = parse_json(data, "decision")
    if allows(manifest):
        check_decision(manifest, os.environ["GITHUB_SHA"])
        output(ready="true", digest=hashlib.sha256(data).hexdigest())
    else:
        output(ready="false")


def push(directory, branch, commit, expected):
    """Move the branch only if it is still at expected; None means that it must not exist."""
    lease = f"--force-with-lease=refs/heads/{branch}:{expected or ''}"
    try:
        network(directory, "push", lease, "origin", f"{commit}:refs/heads/{branch}")
    except FAILURES as error:
        message = f"the push may have been accepted; read {branch} before anything else"
        raise InventoryError(f"{message}: {error}") from error


def open_pull(repository, branch, target):
    payload = {
        "title": f"chore: move to NixOS {target}",
        "head": branch,
        "base": "main",
        "draft": True,
        "body": (
            f"Mechanical update of the release pins to NixOS {target}, by `{WORKFLOW}`.\n\n"
            "**Do not merge this.** It is untested unless a validation run of its exact "
            "commit says otherwise, and a release is published only as described in "
            "`docs/release-promotion.md`.\n\n"
            "To take over, push to the branch, mark this as ready or close it: the workflow "
            "then stops writing. See `docs/release-draft.md`."
        ),
    }
    try:
        post(f"repos/{repository}/pulls", payload)
    except FAILURES as error:
        message = f"{branch} was pushed, but the pull request may be missing; look for it first"
        raise InventoryError(f"{message}: {error}") from error


def publish(args):
    directory, repository, base = context(args)
    manifest, files = load_rehearsal(args.rehearsal, args.digest, base)
    target = manifest["target"]
    branch, revs = PREFIX + target, check_sources(manifest)
    run_id, attempt = (int(os.environ[f"GITHUB_RUN_{key}"]) for key in ("ID", "ATTEMPT"))
    message = f"chore: move to NixOS {target}\n\nOnly the release pins moved.\n\n"
    message += f"Release-Draft-Run: {run_id}/{attempt}\n"
    commit = build(directory, base, files, message)
    check_commit(directory, base, commit, target, revs)

    def look():
        return observe(directory, repository, base, branch)

    def content(revision):
        return git(directory, "log", "-1", "--format=%P %T", revision)

    draft = look()
    if draft:
        check_owned(directory, repository, branch, draft)
        if content(draft.tip) == content(commit):
            output(published="false", candidate=draft.tip, target=target)
            report("unchanged", draft)
            return
    check_idle(validations(repository))
    require(look() == draft, "the draft changed during the checks")

    push(directory, branch, commit, draft and draft.tip)
    if draft is None:
        open_pull(repository, branch, target)

    def written():
        # The draft is ours even if main moved meanwhile, and only a receipt can prove that.
        found = observe(directory, repository, None, branch)
        same = found and found.tip == commit and (draft is None or found[1:] == draft[1:])
        require(same, f"expected {commit} in the same pull request, found {found}")
        return found

    draft = settle(written, "the draft was written, but not confirmed")
    receipt = make_receipt(repository, run_id, attempt, base, branch, draft)
    validate.write_json(args.receipt, receipt)
    output(published="true", candidate=commit, target=target)
    report("written", draft)


def dispatch(args):
    """Request one validation run of the live draft, unless it was already requested.

    GitHub cannot make the request conditional, so a run that somebody else starts, or a
    branch that moves, after the last reads is not noticed. See docs/release-draft.md.
    """
    directory, repository, base = context(args)
    require(re.fullmatch(prepare.VERSION, args.target), f"not a release: {args.target!r}")
    branch, runs = PREFIX + args.target, f"https://github.com/{repository}/actions/runs"
    draft = observe(directory, repository, base, branch)
    require(draft and draft.tip == args.candidate, f"expected {args.candidate}, found {draft}")
    # The records of a job that has only just finished can still be incomplete.
    owner = settle(lambda: check_owned(directory, repository, branch, draft), "ownership")
    check_commit(directory, base, draft.tip, args.target)

    known = validations(repository)
    # created_at would be the time of the first attempt.
    written = datetime.datetime.fromisoformat(owner["run_started_at"])
    if requested := find_requested(repository, base, draft.tip, written, known):
        output(dispatched="false")
        lines = [f"- not requested again: {runs}/{run_id}" for run_id in requested]
        lines.append("- its result was not checked here; it may be unfinished or have failed")
        report("validation requested earlier", draft, *lines)
        return
    check_idle(known)
    require(observe(directory, repository, base, branch) == draft, "the draft changed")

    payload = {"ref": "main", "inputs": {"candidate": draft.tip}, "return_run_details": True}
    try:
        run_id = post(f"repos/{repository}/{VALIDATION}/dispatches", payload)["workflow_run_id"]
        evidence.check_run_id(run_id)
        require(run_id not in [run["id"] for run in known], f"run {run_id} is an older run")
    except FAILURES as error:
        message = "the validation request may have been accepted; look at its runs first"
        raise InventoryError(f"{message}: {type(error).__name__}: {error}") from error

    def confirm():
        run = validate.api(f"repos/{repository}/actions/runs/{run_id}")
        found = request_problems(repository, base, draft.tip, run_id, 1, run)
        require(not found, "; ".join(found))

    settle(confirm, f"requested run {run_id}, but could not confirm it")
    record = {"schema": 1, "repository": repository, "base": base, "target": args.target}
    record.update(candidate=draft.tip, pull=draft.number, validationRunId=run_id)
    validate.write_json(args.record, record)
    output(dispatched="true")
    lines = (f"- requested run: {runs}/{run_id}", "- not validated yet: wait for its report")
    report("validation requested", draft, *lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Publish a release draft.")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(action, strings="", paths=""):
        sub = commands.add_parser(action.__name__)
        sub.set_defaults(action=action)
        for name in strings.split():
            sub.add_argument(f"--{name}", required=True)
        for name in paths.split():
            sub.add_argument(f"--{name}", required=True, type=Path)

    command(gate, paths="rehearsal")
    command(publish, "digest", "git rehearsal receipt")
    command(dispatch, "candidate target", "git record")
    args = parser.parse_args(argv)
    try:
        args.action(args)
    except FAILURES as error:
        text = clean(f"{type(error).__name__}: {error}")
        print(f"error: {text}", file=sys.stderr)
        summarize(f"## Release draft: {args.command} stopped", "", f"`{text}`")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
