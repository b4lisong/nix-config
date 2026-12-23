#!/usr/bin/env python3
"""Validate a release candidate on native runners and reconcile the evidence.

preflight  check the request against GitHub and Git; write identity.json
plan       evaluate and compare all hosts; write manifest.json and the build matrix
build      check and build one host natively; write row-ID.json
aggregate  reconcile the manifest, required rows and GitHub's run records; write a report

Every host must evaluate. Builds are required only for the hosts that upgrade from deploy;
see deployment.py. The others are advisory: advisory.py builds them in a separate workflow,
and nothing here waits for them or accepts their evidence.

Run it from a trusted checkout of the base commit. The candidate is only read, evaluated
and built, except for the smoke test described in docs/release-validation.md. Nothing here
publishes or activates anything, and "validated" covers the required CI builds only: every
advisory host needs an on-device check before its own activation, listed as pending.

With --retry-run-id, required hosts that passed in that earlier full run are reused and only the
others are built. --previous names the directory with that run's plan/manifest.json and
report/report.json; preflight adds source.json, GitHub's records of the run.

Exit 0 means success, 1 blocked or invalid, 2 a usage error. preflight --refs and
aggregate --github replace the GitHub API with a local file for offline use; an offline
report is never "validated" and exits 3 when it is otherwise consistent.
"""

import argparse
import collections
import datetime
import hashlib
import http.client
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import deployment
import inventory
from inventory import InventoryError, parse_json, require, require_fields
from prepare import read_pins

SCHEMA = 2  # 1 had no scopes: every host was required.
HERE = Path(__file__).resolve().parent
WORKFLOW = ".github/workflows/validate-release.yml"
API = "https://api.github.com"
# The only runner labels that can enter the matrix.
RUNNERS = {
    "aarch64-darwin": "macos-15",
    "aarch64-linux": "ubuntu-24.04-arm",
    "x86_64-linux": "ubuntu-24.04",
}
SHA = re.compile(r"[0-9a-f]{40}")
RUN_ID = re.compile(r"[1-9][0-9]{0,19}")
IDENTITY = ("repository", "branch", "runId", "runAttempt", "deploy", "base", "candidate")
SIDE = ("commit", "tree", "release", "lock")
RETRY = ("runId", "runAttempt", "manifest", "report", "reused")
SCOPES = ("required", "advisory")
JOBS = ("plan", "validate", "aggregate")  # The first job, the prefix of the builds, the last.
OBSERVED = ("platform", "drvPath", "outPath")
EVIDENCE = ("schema", "manifest", "runId", "runAttempt", "id", "scope", "runner", *OBSERVED)
EVIDENCE += ("checks", "base", "capacity")
# The evaluation cache would hide warnings when an attribute is evaluated twice.
NIX = ("nix", "--option", "eval-cache", "false")
# Fail on an incomplete lock file instead of resolving its inputs anew.
LOCKED = ("--no-write-lock-file", "--no-update-lock-file")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
# Build logs are prefixed with "name> ", so this matches only Nix's own warnings.
WARNING = re.compile(r"^(?:trace: )?(?:evaluation )?warning: .*", re.M)
# Expected from a native flake check; plan covers the other systems.
OMITTED = re.compile(
    r"warning: The check omitted these incompatible systems: [a-z0-9_, -]+"
)
FAILURES = (InventoryError, OSError, LookupError, TypeError, ValueError)
FAILURES += (http.client.HTTPException,)


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def load_json(path):
    return parse_json(Path(path).read_bytes(), path)


def write_json(path, value):
    """Write value and return the SHA-256 digest of the file."""
    data = (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()
    Path(path).write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def run(command, directory, log, allowed=None):
    """Run a command and return its stdout; a Nix warning is a failure.

    Output goes only to the log file, which stays on this machine: text from the candidate
    could be sensitive, or be interpreted as workflow commands on the job's own stdout.
    Errors therefore describe the failure without quoting the output.
    """
    private = ("ACTIONS_", "GH_", "GITHUB_", "RUNNER_")
    env = {k: v for k, v in os.environ.items() if not k.startswith(private)}
    label = f"{' '.join(command[:8])} in {directory}"
    with open(log, "a+b") as handle:
        handle.write(f"\n$ {label}\n".encode())
        handle.flush()
        start = handle.tell()
        try:
            result = subprocess.run(
                command,
                cwd=directory,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=handle,
                check=False,
            )
        except OSError as error:
            raise InventoryError(f"cannot run {label}: {error}") from error
        handle.seek(start)
        stderr = ANSI.sub("", handle.read().decode(errors="replace"))
        handle.write(result.stdout)
    require(result.returncode == 0, f"{label}: exit code {result.returncode}")
    warnings = WARNING.findall(stderr)
    if allowed:
        warnings = [line for line in warnings if not allowed.fullmatch(line)]
    require(not warnings, f"{label}: {len(warnings)} Nix warnings")
    return result.stdout


def git(directory, *arguments):
    command = ["git", "-C", str(directory), *arguments]
    result = subprocess.run(command, capture_output=True, check=False)
    message = result.stderr.decode(errors="replace").strip()
    require(result.returncode == 0, f"git {' '.join(arguments)} failed: {message}")
    return result.stdout


def describe(directory, revision):
    """Describe a commit from Git objects, without evaluating anything."""

    def resolve(spec):
        return git(directory, "rev-parse", "--verify", spec).decode().strip()

    commit = resolve(f"{revision}^{{commit}}")
    return {
        "commit": commit,
        "tree": resolve(f"{commit}^{{tree}}"),
        "release": read_pins(git(directory, "show", f"{commit}:flake.nix").decode())[0],
        "lock": hashlib.sha256(git(directory, "show", f"{commit}:flake.lock")).hexdigest(),
    }


def check_checkout(directory, expected):
    actual = describe(directory, "HEAD")
    require(actual == expected, f"{directory}: expected {expected}, found {actual}")
    changes = git(directory, "status", "--porcelain", "--untracked-files=all")
    require(not changes, f"{directory}: checkout is not clean")


def check_identity(identity):
    require_fields(identity, IDENTITY, "identity")
    commits = [identity["deploy"]]
    for side in ("base", "candidate"):
        require_fields(identity[side], SIDE, f"identity: {side}")
        commits += [identity[side]["commit"], identity[side]["tree"]]
    for commit in commits:
        valid = isinstance(commit, str) and SHA.fullmatch(commit)
        require(valid, f"identity: invalid commit or tree {commit!r}")


def api(path):
    request = urllib.request.Request(
        f"{API}/{path}",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "release-validate"},
    )
    request.add_unredirected_header("Authorization", f"Bearer {os.environ['GH_TOKEN']}")
    with urllib.request.urlopen(request, timeout=30) as response:
        return parse_json(response.read(), path)


def github_refs(repository):
    branch = api(f"repos/{repository}")["default_branch"]
    head, deploy = (
        api(f"repos/{repository}/git/ref/heads/{name}")["object"]["sha"]
        for name in (branch, "deploy")
    )
    return {"branch": branch, "head": head, "deploy": deploy}


def github_jobs(attempt, running="aggregate"):
    for _ in range(6):  # Records can lag briefly behind the jobs themselves.
        page = api(f"{attempt}/jobs?per_page=100")
        jobs = page["jobs"]
        if all(j["status"] == "completed" for j in jobs if j["name"] != running):
            break
        time.sleep(5)
    require(page["total_count"] == len(jobs), "job records do not fit in one page")
    return jobs


def github_source(repository, run_id):
    """Return the records of a previous run's latest attempt, never an older one.

    A rerun can start while the jobs are read, so the run is read again afterwards.
    """
    path = f"repos/{repository}/actions/runs/{run_id}"
    first = api(path)
    status, attempt = first["status"], first["run_attempt"]
    require(status == "completed", f"the previous run is {status!r}, not completed")
    jobs = github_jobs(f"{path}/attempts/{attempt}")
    latest = api(path)
    found = (latest["status"], latest["run_attempt"])
    same = found == ("completed", attempt)
    require(same, f"attempt {attempt} of the previous run was superseded: found {found}")
    return {"run": latest, "jobs": jobs}


def github_state(identity, retry=None):
    repository = identity["repository"]
    attempt = f"repos/{repository}/actions/runs/{identity['runId']}"
    attempt += f"/attempts/{identity['runAttempt']}"
    jobs = github_jobs(attempt)
    state = {"run": api(attempt), "jobs": jobs}
    if retry:
        state["source"] = github_source(repository, retry)
    # Last, so that a branch that moves during the slower reads above is noticed.
    state["refs"] = github_refs(repository)
    return state


def retry_id(args):
    """Return the run to retry, or None for the default full run."""
    value = args.retry_run_id
    require(not value or RUN_ID.fullmatch(value), f"not a run ID: {value!r}")
    return int(value) if value else None


def check_ancestry(directory, base, candidate):
    """Require that candidate is on a branch of this repository and contains base."""
    # GitHub also serves commits of forks by SHA, so require one of our own branches.
    branches = git(
        directory,
        "for-each-ref",
        f"--contains={candidate}",
        "refs/heads",
        "refs/remotes/origin",
    )
    require(branches, f"{candidate}: not on a branch of this repository")
    git(directory, "merge-base", "--is-ancestor", base, candidate)


def preflight(args):
    retry = retry_id(args)
    for commit in (args.base, args.candidate):
        require(SHA.fullmatch(commit), f"not a full lowercase commit SHA: {commit!r}")
    refs = load_json(args.refs) if args.refs else github_refs(args.repository)
    require(args.ref == f"refs/heads/{refs['branch']}", "not on the default branch")
    require(refs["head"] == args.base, f"{refs['branch']} moved to {refs['head']}")
    base, candidate = describe(args.git, args.base), describe(args.git, args.candidate)
    check_ancestry(args.git, args.base, args.candidate)
    identity = {
        "repository": args.repository,
        "branch": refs["branch"],
        "runId": args.run_id,
        "runAttempt": args.run_attempt,
        "deploy": refs["deploy"],
        "base": base,
        "candidate": candidate,
    }
    check_identity(identity)
    if retry:
        source = refs["source"] if args.refs else github_source(args.repository, retry)
        attempt = source["run"]["run_attempt"]
        require(type(attempt) is int, f"run {retry}: invalid attempt {attempt!r}")
        check_source({**identity, "runId": retry, "runAttempt": attempt}, source)
        args.previous.mkdir(parents=True, exist_ok=True)
        write_json(args.previous / "source.json", source)
        if args.github_output:
            with open(args.github_output, "a") as handle:
                handle.write(f"retry_run_id={retry}\nretry_attempt={attempt}\n")
    write_json(args.output, identity)
    return 0


def rows(manifest, side="candidate"):
    """Derive the rows of both scopes from a side's inventory: {id: row}."""
    result, required = {}, manifest["scope"]["required"]
    for host in manifest["inventories"][side]["hosts"]:
        row_id = f"{host['family']}.{host['name']}"
        checks = ["platform", "flake-check", "identity"]
        if host["family"] == "nixosConfigurations":
            checks += ["dry-run", "build"]
        else:
            checks += ["build", "activation-script"]
        if row_id in manifest["smoke"]:
            checks.append("smoke")
        runner = RUNNERS[host["platform"]]
        row = {**host, "id": row_id, "runner": runner, "checks": checks}
        result[row_id] = {**row, "scope": SCOPES[row_id not in required]}
    return result


def scoped(manifest, scope):
    return {i: row for i, row in rows(manifest).items() if row["scope"] == scope}


def targets(manifest):
    """Return the rows this run must build itself: the required ones a retry cannot reuse."""
    reused = manifest["retry"]["reused"] if "retry" in manifest else ()
    return {i: row for i, row in scoped(manifest, "required").items() if i not in reused}


def on_device(manifest):
    """List the checks that the manually managed hosts need before their own activation.

    CI cannot clear them: "darwin-rebuild check" needs the real machine, and an advisory
    build may be missing or have failed. They stay pending after any result.
    """
    commands = {
        "darwinConfigurations": "sudo darwin-rebuild check",
        "nixosConfigurations": "nixos-rebuild build",
    }
    return [
        {
            "id": row_id,
            "candidate": manifest["identity"]["candidate"]["commit"],
            "command": f"{commands[row['family']]} --flake .#{row['name']}",
            "status": "pending",
        }
        for row_id, row in scoped(manifest, "advisory").items()
    ]


def check_scope(manifest):
    """Require that the scopes split all hosts exactly and that something is required."""
    scope = manifest["scope"]
    require_fields(scope, SCOPES, "manifest: scope")
    for name in SCOPES:
        ids = scope[name]
        valid = isinstance(ids, list) and all(isinstance(row_id, str) for row_id in ids)
        valid = valid and ids == sorted(set(ids))
        require(valid, f"manifest: scope: invalid {name} hosts {ids!r}")
    known = rows(manifest)
    exact = sorted(scope["required"] + scope["advisory"]) == sorted(known)
    require(exact, "manifest: scope does not cover every host exactly once")
    families = {known[row_id]["family"] for row_id in scope["required"]}
    # Only NixOS has system.autoUpgrade, so nothing else can upgrade from deploy.
    valid = families == {"nixosConfigurations"}
    require(valid, f"manifest: scope: required hosts of {sorted(families)}")


def load_manifest(path, digest):
    data = Path(path).read_bytes()
    actual = hashlib.sha256(data).hexdigest()
    require(actual == digest, f"manifest: expected digest {digest!r}, found {actual}")
    manifest = parse_json(data, "manifest")
    schema = manifest.get("schema") if isinstance(manifest, dict) else None
    require(schema == SCHEMA, f"manifest: unsupported schema {schema!r}")
    fields = ("schema", "createdAt", "identity", "inventories", "smoke", "scope")
    if "retry" in manifest:  # Only the plan of a retry has this field.
        fields += ("retry",)
    require_fields(manifest, fields, "manifest")
    check_identity(manifest["identity"])
    inventories = manifest["inventories"]
    require_fields(inventories, ("base", "candidate"), "manifest: inventories")
    base, candidate = (
        inventory.validate(inventories[side], side) for side in ("base", "candidate")
    )
    require(base == candidate, "manifest: host inventories differ")
    check_scope(manifest)
    unknown = set(manifest["smoke"]) - set(rows(manifest))
    require(not unknown, f"manifest: smoke tests for unknown rows {sorted(unknown)}")
    if "retry" in manifest:
        require_fields(manifest["retry"], RETRY, "manifest: retry")
        reused = manifest["retry"]["reused"]
        required = set(manifest["scope"]["required"])
        valid = reused and reused == sorted(set(reused)) and set(reused) < required
        require(valid, f"manifest: invalid reused rows {reused!r}")
    return manifest


def outcome(action, *arguments):
    start, error = time.monotonic(), None
    try:
        action(*arguments)
    except FAILURES as failure:
        error = f"{type(failure).__name__}: {failure}"
    status = "passed" if error is None else "failed"
    return {"status": status, "seconds": round(time.monotonic() - start), "error": error}


def trusted(script, *arguments):
    """Return the command for a script next to this one, never the candidate's copy."""
    return [sys.executable, "-B", str(HERE / script), *map(str, arguments)]


def evaluate_hosts(directory, side, hosts, log):
    """Evaluate a side's deployment metadata; it must describe exactly the inventory."""
    command = trusted("deployment.py", directory, side["release"])
    # In a child process, so that Nix diagnostics reach only the log.
    found = parse_json(run(command, directory, log), "deployment metadata")
    expected = {f"{host['family']}.{host['name']}": host["platform"] for host in hosts}
    actual = {label: host["platform"] for label, host in found.items()}
    require(actual == expected, f"{directory}: evaluated hosts do not match the inventory")
    return found


def make_matrix(selected):
    return [{"id": row["id"], "runner": row["runner"]} for row in selected.values()]


def plan(args):
    retry = retry_id(args)
    identity = load_json(args.identity)
    check_identity(identity)
    output, log = args.output, args.output / "plan.log"
    output.mkdir(parents=True)
    sides = {"base": args.base.resolve(), "candidate": args.candidate.resolve()}
    inventories, managed, smoke = {}, {}, {}
    for side, directory in sides.items():
        check_checkout(directory, identity[side])
        command = trusted("inventory.py", "emit", directory)
        (output / f"{side}.json").write_bytes(run(command, directory, log))
        inventories[side] = load_json(output / f"{side}.json")
    delta = inventory.compare(output / "base.json", output / "candidate.json")
    require(delta["equal"], f"host inventories differ: {json.dumps(delta)}")
    for side, directory in sides.items():
        listed = inventories[side]["hosts"]
        hosts = evaluate_hosts(directory, identity[side], listed, log)
        managed[side] = deployment.managed(hosts, identity["repository"])
        smoke[side] = {label for label, host in hosts.items() if host["smoke"]}
    # The same comparison as in promote.py, which would refuse these changes anyway.
    deployment.check_unchanged(managed["base"], managed["candidate"])
    dropped = sorted(smoke["base"] - smoke["candidate"])
    require(not dropped, f"candidate dropped the smoke-tested service of {dropped}")
    required = deployment.host_ids(managed["candidate"])
    manifest = {
        "schema": SCHEMA,
        "createdAt": now(),
        "identity": identity,
        "inventories": inventories,
        "smoke": sorted(smoke["candidate"]),
        "scope": {"required": required, "advisory": sorted(set(hosts) - set(required))},
    }
    if retry:  # Before the slow check below, so that an unusable run fails early.
        source = load_json(args.previous / "source.json")
        manifest["retry"], _ = reuse(manifest, args.previous, source)
        found = manifest["retry"]["runId"]
        require(found == retry, f"expected the evidence of run {retry}, found {found}")

    command = [*NIX, "flake", "check", *LOCKED, "--all-systems", "--no-build"]
    result = outcome(run, command, sides["candidate"], log)
    if result["error"]:
        base = outcome(run, command, sides["base"], log)["status"]
        raise InventoryError(f"all-systems check: {result['error']} (base: {base})")

    digest = write_json(output / "manifest.json", manifest)
    matrix = make_matrix(targets(load_manifest(output / "manifest.json", digest)))
    print(json.dumps({"digest": digest, "matrix": matrix}, indent=2))
    if args.github_output:
        with open(args.github_output, "a") as handle:
            handle.write(f"digest={digest}\nmatrix={json.dumps(matrix)}\n")
    return 0


def is_executable(path):
    """Tell from metadata alone whether path is an executable regular file."""
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return False
    return stat.S_ISREG(mode) and mode & 0o111 != 0


def perform(check, row, directory, log, observed):
    """Run one check, recording what this machine observed rather than the plan."""
    target = f".#{row['selector']}"

    def nix(*arguments, allowed=None):
        return run([*NIX, *arguments], directory, log, allowed).decode().strip()

    def expect(key, value):
        observed[key] = value
        require(value == row[key], f"{key}: expected {row[key]!r}, found {value!r}")

    if check == "platform":
        system = nix("eval", "--raw", "--impure", "--expr", "builtins.currentSystem")
        expect("platform", system)
        machine = platform.machine().replace("arm64", "aarch64")
        require(machine == system.split("-")[0], f"unexpected machine {machine!r}")
    elif check == "flake-check":
        nix("flake", "check", *LOCKED, "--print-build-logs", allowed=OMITTED)
    elif check == "identity":
        expect("drvPath", nix("eval", *LOCKED, "--raw", f"{target}.drvPath"))
    elif check == "dry-run":
        nix("build", *LOCKED, "--no-link", "--dry-run", target)
    elif check == "build":
        arguments = (*LOCKED, "--no-link", "--print-build-logs")
        expect("outPath", nix("build", *arguments, "--print-out-paths", target))
    elif check == "activation-script":
        # Never run it, nor "darwin-rebuild check": that needs root and executes this
        # script, which expects the host's real user. See on_device().
        require(observed["outPath"] == row["outPath"], "no verified build to inspect")
        script = f"{row['outPath']}/activate"
        require(is_executable(script), f"{script}: not an executable file")
    elif check == "smoke":
        require(observed["outPath"] == row["outPath"], "no verified build to test")
        script = HERE.parent / "check-oci-tools.sh"
        run(["bash", str(script), row["outPath"]], HERE.parent.parent, log)
    else:
        raise InventoryError(f"unknown check {check!r}")


def free_space():
    return shutil.disk_usage("/nix" if os.path.isdir("/nix") else "/").free


def memory():
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (OSError, ValueError):
        return None


def build(args):
    manifest = load_manifest(args.manifest, args.digest)
    advisory = args.scope == "advisory"
    selected = scoped(manifest, "advisory") if advisory else targets(manifest)
    identity, row = manifest["identity"], selected.get(args.id)
    require(row, f"unknown row {args.id!r} among the {args.scope} hosts")
    require(args.runner == row["runner"], f"{args.id}: unexpected runner {args.runner!r}")
    sides = {"base": args.base.resolve(), "candidate": args.candidate.resolve()}
    for side, directory in sides.items():
        check_checkout(directory, identity[side])
    args.output.mkdir(parents=True, exist_ok=True)

    observed = dict.fromkeys(OBSERVED)
    free, start = free_space(), time.monotonic()
    capacity = {"cpus": os.cpu_count(), "memory": memory(), "freeBefore": free}
    capacity["freeLowest"] = free
    document = {
        "schema": SCHEMA,
        "manifest": args.digest,
        "runId": identity["runId"],
        "runAttempt": identity["runAttempt"],
        "id": row["id"],
        "scope": args.scope,
        "runner": args.runner,
        "checks": {},
        "base": {},
        "capacity": capacity,
    }

    def save():
        capacity["freeAfter"] = free_space()
        capacity["seconds"] = round(time.monotonic() - start)
        document.update(observed)
        write_json(args.output / f"row-{row['id']}.json", document)

    def watch():
        while not finished.wait(5):
            capacity["freeLowest"] = min(capacity["freeLowest"], free_space())

    finished = threading.Event()
    threading.Thread(target=watch, daemon=True).start()
    log = args.output / "candidate.log"
    # Saved after every check, so a timeout still leaves evidence of how far it got.
    save()
    for check in row["checks"]:
        result = outcome(perform, check, row, sides["candidate"], log, observed)
        document["checks"][check] = result
        print(f"{check}: {result['status']} in {result['seconds']}s", flush=True)
        save()
    finished.set()
    failed = {name for name, r in document["checks"].items() if r["status"] != "passed"}
    needs_build = failed & {"activation-script", "smoke"}
    replay = failed | ({"build"} if needs_build else set())
    if identity["base"]["commit"] == identity["candidate"]["commit"]:
        replay = set()
    base_row, base_observed = rows(manifest, "base")[row["id"]], dict.fromkeys(OBSERVED)
    for check in (name for name in row["checks"] if name in replay):
        arguments = (check, base_row, sides["base"], args.output / "base.log")
        result = outcome(perform, *arguments, base_observed)
        document["base"][check] = result["status"]
        print(f"{check} on the base: {result['status']}", flush=True)
        save()
    capacity["nix"] = run(["nix", "--version"], sides["base"], log).decode().strip()
    save()
    return 1 if failed else 0


def row_problems(document, manifest, digest):
    """Return the problems of one evidence row that belongs to the manifest."""
    row = rows(manifest)[document["id"]]
    expected = {"schema": SCHEMA, "manifest": digest}
    expected.update({key: manifest["identity"][key] for key in ("runId", "runAttempt")})
    expected.update({key: row[key] for key in ("scope", "runner", *OBSERVED)})
    found = [
        f"{key} does not match"
        for key, value in expected.items()
        if type(document[key]) is not type(value) or document[key] != value
    ]
    checks, base = document["checks"], document["base"]
    require(isinstance(checks, dict) and isinstance(base, dict), "malformed checks")
    if set(checks) != set(row["checks"]):
        found.append("checks do not match the required checks")
    for name, result in checks.items():
        require_fields(result, ("status", "seconds", "error"), name)
        if result["status"] != "passed":
            replayed = base.get(name, "not replayed")
            found.append(f"{name} is {result['status']!r} (base: {replayed!r})")
        elif result["error"] is not None:
            found.append(f"{name} passed with an error")
        if type(result["seconds"]) is not int or result["seconds"] < 0:
            found.append(f"{name} has an invalid duration")
    return found


def evidence_problems(manifest, digest, documents, selected):
    """Require exactly one passing document for each of the selected rows."""
    found, counts = [], collections.Counter()
    for document in documents:
        label = "evidence"
        try:
            require_fields(document, EVIDENCE, label)
            row_id = document["id"]
            known = isinstance(row_id, str) and row_id in selected
            require(known, f"unknown row {row_id!r}")
            label = row_id
            counts[row_id] += 1
            found += [f"{label}: {p}" for p in row_problems(document, manifest, digest)]
        except InventoryError as error:
            found.append(f"{label}: {error}")
    for row_id in selected:
        if counts[row_id] != 1:
            found.append(f"{row_id}: {counts[row_id]} evidence rows")
    return found


def run_problems(identity, run_record):
    expected = {
        "id": identity["runId"],
        "run_attempt": identity["runAttempt"],
        "head_sha": identity["base"]["commit"],
        "head_branch": identity["branch"],
        "event": "workflow_dispatch",
    }
    actual = {key: run_record[key] for key in expected}
    actual["path"] = run_record["path"].split("@")[0]
    actual["repository"] = run_record["repository"]["full_name"]
    expected.update(path=WORKFLOW, repository=identity["repository"])
    if actual != expected:
        return [f"run record: expected {expected}, found {actual}"]
    return []


def job_problems(identity, job, runner=None):
    """Compare a job record with a successful job of the run; plan has no set runner."""
    name = job["name"]
    required = {
        "status": "completed",
        "conclusion": "success",
        "head_sha": identity["base"]["commit"],
        "run_id": identity["runId"],
        "run_attempt": identity["runAttempt"],
    }
    wrong = {key: job[key] for key, value in required.items() if job[key] != value}
    found = [f"job {name}: {wrong}"] if wrong else []
    if runner and job["labels"] != [runner]:
        found.append(f"job {name}: unexpected runner labels {job['labels']!r}")
    return found


def job_set_problems(identity, jobs, selected, names=JOBS):
    """Require exactly the first and last job and one successful job per selected row."""
    found, (first, prefix, last) = [], names
    runners = {f"{prefix} {row_id}": row["runner"] for row_id, row in selected.items()}
    counts = collections.Counter(job["name"] for job in jobs)
    for name in (first, last, *runners):
        if counts[name] != 1:
            found.append(f"job {name}: found {counts[name]}")
    for name in sorted(set(counts) - {first, last, *runners}):
        found.append(f"unexpected job {name!r}")
    for job in jobs:
        name = job["name"]
        if name != first and name not in runners:
            continue  # The last job is still running; anything else was reported above.
        found += job_problems(identity, job, runners.get(name))
    return found


def github_problems(manifest, github):
    """Compare GitHub's own records with the manifest; these are the authority."""
    identity = manifest["identity"]
    commit, found = identity["base"]["commit"], run_problems(identity, github["run"])
    found += job_set_problems(identity, github["jobs"], targets(manifest))

    refs = {"branch": identity["branch"], "head": commit, "deploy": identity["deploy"]}
    for key, value in refs.items():
        if github["refs"][key] != value:
            found.append(f"{key} moved from {value} to {github['refs'][key]}")
    return found


def problems(manifest, digest, documents, github):
    found = evidence_problems(manifest, digest, documents, targets(manifest))
    return found + github_problems(manifest, github)


def check_source(identity, source):
    """Require the completed, latest attempt of the run that identity describes."""
    status = source["run"]["status"]
    require(status == "completed", f"the previous run is {status!r}, not completed")
    found = run_problems(identity, source["run"])
    require(not found, f"previous {'; '.join(found)}")


def full_run(previous, report, source):
    """Check the records of a completed full run with a good plan; return {name: job}."""
    full = "dispatch again without retry_run_id for a full run"
    chained = "retry" in previous or "retry" in report
    require(not chained, f"the previous run was itself a retry; name the full run or {full}")
    identity = previous["identity"]
    require(report["identity"] == identity, "the previous report does not match its plan")
    check_source(identity, source)
    jobs = {job["name"]: job for job in source["jobs"]}
    ends = {"plan", "aggregate"}
    known = {*ends, *(f"validate {row_id}" for row_id in scoped(previous, "required"))}
    valid = len(jobs) == len(source["jobs"]) and ends <= set(jobs) <= known
    require(valid, "the previous run has missing, duplicate or unexpected jobs")
    found = job_problems(identity, jobs["plan"])
    require(not found, f"previous {'; '.join(found)}; {full}")
    return jobs


def select(manifest, previous, report, source):
    """Return the evidence that a retry may reuse from one full run: {id: row}.

    This only compares its arguments. manifest is the new plan, previous the manifest that
    load_manifest matched to report["manifest"], and source GitHub's records of that run
    ({"run", "jobs"}). A host whose job or row is missing or did not pass is left out, so it
    is built again. Records that contradict each other reject the whole run.
    """
    full = "dispatch again without retry_run_id for a full run"
    jobs = full_run(previous, report, source)
    identity, digest = previous["identity"], report["manifest"]
    status = report["status"]
    require(status == "blocked", f"the previous run is {status!r}, not blocked; {full}")
    changed = [
        key
        for key in IDENTITY
        if key not in ("runId", "runAttempt") and identity[key] != manifest["identity"][key]
    ]
    # The required checks follow from these and from the base commit, which holds this file.
    fields = ("schema", "inventories", "smoke", "scope")
    changed += [key for key in fields if previous[key] != manifest[key]]
    require(not changed, f"changed since the previous run: {', '.join(changed)}; {full}")

    required = scoped(previous, "required")
    # A blocked report always fails this job.
    conclusion = jobs["aggregate"]["conclusion"]
    require(conclusion == "failure", f"previous job aggregate: {conclusion!r}")

    result, seen = {}, set()
    for document in report["rows"]:
        require_fields(document, EVIDENCE, "previous evidence")
        row_id = document["id"]
        valid = row_id in required and row_id not in seen
        require(valid, f"previous evidence: duplicate or unknown row {row_id!r}")
        seen.add(row_id)
        job = jobs.get(f"validate {row_id}")
        if job is None or job["conclusion"] != "success":
            continue
        found = job_problems(identity, job, required[row_id]["runner"])
        found += row_problems(document, previous, digest)
        require(not found, f"previous evidence of {row_id}: {'; '.join(found)}")
        result[row_id] = document
    require(result, f"no host passed in the previous run, so nothing to reuse; {full}")
    missing = len(result) < len(required)
    require(missing, f"every host passed in the previous run, so no host left; {full}")
    return result


def reuse(manifest, directory, source):
    """Select from downloaded files; return the manifest's retry record and the rows."""
    data = (directory / "report/report.json").read_bytes()
    report = parse_json(data, "previous report")
    previous = load_manifest(directory / "plan/manifest.json", report["manifest"])
    selected = select(manifest, previous, report, source)
    record = {
        "runId": previous["identity"]["runId"],
        "runAttempt": previous["identity"]["runAttempt"],
        "manifest": report["manifest"],
        "report": hashlib.sha256(data).hexdigest(),
        "reused": sorted(selected),
    }
    return record, selected


def quote(reason):
    """Keep text that can quote the candidate inside one piece of inline code."""
    return f"`{' '.join(reason.split()).replace('`', chr(39))}`"


def summarize(report):
    identity = (report["identity"] or {}).items()
    lines = [f"## CI build validation: {report['status']}", ""]
    lines += ["This authorizes no publication, activation or rollout.", ""]
    for key, value in identity:
        if isinstance(value, dict):
            value = f"{value['commit']} ({value['release']})"
        lines.append(f"- {key}: `{value}`")
    lines.append(f"- manifest: `{report['manifest']}`")
    if scope := report["scope"]:
        lines.append(f"- required, because they track deploy: `{', '.join(scope['required'])}`")
        listing = ", ".join(scope["advisory"]) or "none"
        lines.append(f"- advisory, evaluated but not built here: `{listing}`")
    lines.append("")
    if "retry" in report:
        retry = report["retry"]
        url = f"https://github.com/{report['identity']['repository']}/actions/runs/"
        url += f"{retry['runId']}/attempts/{retry['runAttempt']}"
        lines += ["### Targeted retry", ""]
        lines.append(f"- assigned to this run: `{', '.join(retry['assigned'])}`")
        lines.append(f"- reused from {url}: `{', '.join(retry['reused'])}`")
        lines.append("")
    lines += [f"- {quote(reason)}" for reason in report["reasons"]]
    pending = report["onDevice"]
    if pending is None:
        lines += ["", "### On-device checks: unknown", ""]
        lines.append("The manifest could not be verified, so no hosts can be listed.")
    elif pending:
        lines += ["", "### On-device checks: pending", ""]
        lines.append("CI cannot clear these. Each is needed only before activating that host, on")
        lines += ["the host itself. It holds back neither a release nor another host.", ""]
        for item in pending:
            line = f"- `{item['id']}`: `{item['command']}` at `{item['candidate']}`"
            lines.append(line)
    else:
        lines += ["", "### On-device checks: none required"]
    return "\n".join(lines) + "\n"


def aggregate(args):
    report = {"schema": SCHEMA, "status": "blocked", "manifest": args.digest}
    report.update(identity=None, rows=[], jobs={}, reasons=[])
    # The status covers the required CI builds only. The other two fields describe the
    # manifest, so they are null until it is verified.
    report.update(authorization="none", scope=None, onDevice=None)
    try:
        retry = retry_id(args)
        manifest = load_manifest(args.manifest, args.digest)
        identity = report["identity"] = manifest["identity"]
        if "retry" in manifest:  # Recorded even when blocked: a retry is never a source.
            report["retry"] = {**manifest["retry"], "assigned": sorted(targets(manifest))}
        expected = {
            "repository": args.repository,
            "runId": args.run_id,
            "runAttempt": args.run_attempt,
        }
        actual = {key: identity[key] for key in expected}
        expected["retryRunId"] = retry
        actual["retryRunId"] = manifest.get("retry", {}).get("runId")
        for side in ("base", "candidate"):
            expected[side] = getattr(args, side)
            actual[side] = identity[side]["commit"]
        require(actual == expected, f"expected run {expected}, manifest has {actual}")
        report.update(scope=manifest["scope"], onDevice=on_device(manifest))
        # Searched recursively because the artifact layout depends on their number.
        paths = sorted(args.evidence.rglob("row-*.json"))
        report["rows"] = [load_json(path) for path in paths]
        github = load_json(args.github) if args.github else github_state(identity, retry)
        report["jobs"] = {job["name"]: job["html_url"] for job in github["jobs"]}
        report["reasons"] = problems(manifest, args.digest, report["rows"], github)
        if retry:
            # Select again from fresh records and files instead of trusting the plan.
            source = github["source"]
            record, selected = reuse(manifest, args.previous, source)
            matches = record == manifest["retry"]
            require(matches, f"retry record: expected {record}, found {manifest['retry']}")
            urls = {job["name"]: job["html_url"] for job in source["jobs"]}
            # The rows keep the run, attempt and manifest digest that produced them.
            report["retry"]["rows"] = list(selected.values())
            report["retry"]["jobs"] = {i: urls[f"validate {i}"] for i in selected}
        if not report["reasons"]:
            report["status"] = "unverified" if args.github else "validated"
    except FAILURES as error:
        report["reasons"].append(f"{type(error).__name__}: {error}")
    report["finishedAt"] = now()
    digest = write_json(args.output, report)
    if args.summary:
        with open(args.summary, "a") as handle:
            handle.write(summarize(report))
    print(json.dumps({"status": report["status"], "reportDigest": digest}))
    print(f"{len(report['reasons'])} blocking reasons; see the report", file=sys.stderr)
    return {"validated": 0, "blocked": 1, "unverified": 3}[report["status"]]


def execute(action, args):
    """Run a command; report a failure without quoting text that could be a command."""
    try:
        return action(args)
    except FAILURES as error:
        # One line without "::" or "##[", so that it cannot form a workflow command.
        message = " ".join(f"{type(error).__name__}: {error}".split())
        message = re.sub(r":(?=:)", ": ", message).replace("##[", "## [")
        print(f"error: {message}", file=sys.stderr)
        return 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="Validate a release candidate.")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(action, strings="", paths="", optional="", integers=""):
        sub = commands.add_parser(action.__name__)
        sub.set_defaults(action=action)
        if "previous" in optional.split():
            sub.add_argument("--retry-run-id", default="")
        for names, options in (
            (strings, {"required": True}),
            (paths, {"required": True, "type": Path}),
            (integers, {"required": True, "type": int}),
            (optional, {"type": Path}),
        ):
            for name in names.split():
                sub.add_argument(f"--{name}", **options)
        return sub

    numbers = "run-id run-attempt"
    strings, optional = "repository ref base candidate", "refs github-output previous"
    command(preflight, strings, "git output", optional, numbers)
    command(plan, "", "identity base candidate output", "github-output previous")
    sub = command(build, "digest id runner", "manifest base candidate output")
    sub.add_argument("--scope", choices=SCOPES, default="required")
    strings, optional = "repository base candidate digest", "github summary previous"
    command(aggregate, strings, "manifest evidence output", optional, numbers)
    args = parser.parse_args(argv)
    return execute(args.action, args)


if __name__ == "__main__":
    sys.exit(main())
