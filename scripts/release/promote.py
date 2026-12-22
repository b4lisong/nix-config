#!/usr/bin/env python3
"""Guard every workflow that writes to main, deploy or the binary cache.

start         read the remote refs, choose the routine or release route, check the request
plan          routine: compare this checkout with deploy; write the build matrix
recheck       routine: require unchanged refs and no release hold
check-pull    routine: require that a pull request is exactly the validated update
publish       routine: fast-forward deploy
release-plan  release: compare the hosts and summarize the transition for the owner
release       release: after the owner's approval, move main and deploy to the candidate

The routine route never changes the NixOS release. Changes to this policy, to the package
wiring or to the way hosts upgrade pass it only when the owner dispatches the exact commit.
See docs/release-promotion.md, also for what this cannot prevent.

The request and the run come from environment variables that the workflow sets. Only plan and
release-plan evaluate Nix, and they need no token. Exit 0 means success, 1 blocked, 2 a
usage error. Nothing is ever retried or forced.
"""

import argparse
import base64
import collections
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import validate
from inventory import FAMILIES, NAME, InventoryError, check_names, nix_eval
from inventory import require, require_fields
from prepare import check_pin, load_lock, read_pins, without_pins
from validate import RUN_ID, RUNNERS, SHA, api, git

WORKFLOW = ".github/workflows/promote-deploy.yml"
ENVIRONMENT = "release-approval"
# While this branch exists, no routine writer runs. A release needs it at the base commit.
HOLD = "release-hold"
UPDATE_BRANCH = "automated/update-nixpkgs"
MARKER = "/var/lib/nixos-upgrade-hold"  # Also in modules/nixos/default.nix.
CONDITION = f"!{MARKER}"
ACKNOWLEDGED = "held+drained"
LIFETIME = datetime.timedelta(hours=24)
RELEASE_INPUTS = (
    "RELEASE_RUN_ID",
    "RELEASE_CANDIDATE",
    "RELEASE_BRANCH",
    "RELEASE_ACKNOWLEDGMENTS",
)
CONTROL = (".github/", "scripts/")  # Decides and runs these checks.
POLICY = (*CONTROL, "lib/", "outputs/")  # Also selects hosts and package sets.
TOOLS = ("claude-code", "codex-cli-nix", "hermes-agent")
HERMES_URL = re.compile(
    r'^[ \t]*hermes-agent\.url = "github:NousResearch/hermes-agent/(v\d+\.\d+\.\d+)";', re.M
)
BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*")
FAILURES = (*validate.FAILURES, ImportError, subprocess.SubprocessError)
# The settings that must exist. Nix reports all of them, and any others are compared too.
UPGRADE = ("enable", "flake", "flags", "operation", "upgrade", "allowReboot", "channel")
UPGRADE += ("dates", "fixedRandomDelay", "persistent", "randomizedDelaySec")
UPGRADE += ("rebootWindow", "runGarbageCollection", "held")

Source = collections.namedtuple("Source", "release text unpinned tree")
Request = collections.namedtuple("Request", "run_id candidate branch hosts")


def expression(system, smoke="false", upgrade="null"):
    return f"""builtins.mapAttrs (_: host: let
  cfg = host.config;
  users = builtins.attrValues (cfg.home-manager.users or {{}});
  held = unit: let
    found = unit.unitConfig.ConditionPathExists or [];
  in builtins.elem "{CONDITION}" (if builtins.isList found then found else [found]);
in {{
  platform = host.pkgs.stdenv.hostPlatform.system;
  releases = [host.pkgs.lib.trivial.release cfg.{system}]
    ++ map (user: user.home.version.release) users;
  smoke = {smoke};
  upgrade = {upgrade};
}})"""


EXPRESSIONS = {
    "darwinConfigurations": expression("system.darwinRelease"),
    "nixosConfigurations": expression(
        "system.nixos.release",
        f"(({validate.HERMES}) {{inherit host;}}).host",
        """if cfg.system.autoUpgrade.enable then cfg.system.autoUpgrade // {
    held = held cfg.systemd.services.nixos-upgrade && held cfg.systemd.timers.nixos-upgrade;
  } else null""",
    ),
}


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def clean(value):
    """Flatten text that may quote the repository, so it forms no workflow command."""
    text = re.sub(r":(?=:)", ": ", " ".join(str(value).split()))
    return text.replace("##[", "## [").replace("`", "'")


def summarize(*lines):
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as handle:
        handle.write("\n".join(lines) + "\n\n")


def output(**values):
    with open(os.environ["GITHUB_OUTPUT"], "a") as handle:
        handle.writelines(f"{key}={value}\n" for key, value in values.items())


# Git and refs


def network(directory, *arguments):
    """Run a Git command against origin, with the token only in its environment."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    if token := env.pop("GH_TOKEN", ""):
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        key = "http.https://github.com/.extraheader"
        # The empty value first drops any header that actions/checkout persisted.
        env.update(GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_0=key, GIT_CONFIG_VALUE_0="")
        env.update(GIT_CONFIG_KEY_1=key, GIT_CONFIG_VALUE_1=f"AUTHORIZATION: basic {basic}")
    command = ["git", "-C", str(directory), *arguments]
    result = subprocess.run(command, capture_output=True, env=env, timeout=300, check=False)
    message = result.stderr.decode(errors="replace").strip()
    require(result.returncode == 0, f"git {arguments[0]} failed: {message}")
    return result.stdout


def read_refs(directory, *branches):
    """Read branches from origin in one request: {name: commit, or None if absent}."""
    names = ("main", "deploy", HOLD, *branches)
    listing = network(directory, "ls-remote", "origin", *(f"refs/heads/{n}" for n in names))
    found = {}
    for line in listing.decode().splitlines():
        match = re.fullmatch(r"([0-9a-f]{40})\trefs/heads/(\S+)", line)
        require(match, f"git ls-remote: unexpected line {line!r}")
        found[match[2]] = match[1]
    return {name: found.get(name) for name in names}


def check_refs(directory, main, deploy, hold=None, **branches):
    expected = {"main": main, "deploy": deploy, HOLD: hold, **branches}
    actual = read_refs(directory, *branches)
    wrong = [
        f"{name}: expected {value or 'absent'}, found {actual[name] or 'absent'}"
        for name, value in expected.items()
        if actual[name] != value
    ]
    require(not wrong, f"remote branches do not match: {'; '.join(wrong)}")


def push(directory, commit, *branches):
    """Fast-forward all branches to commit, or none of them; then read them back."""
    error = None
    try:
        targets = [f"{commit}:refs/heads/{name}" for name in branches]
        network(directory, "push", "--atomic", "origin", *targets)
    except FAILURES as failure:
        error = failure
    try:
        refs = read_refs(directory)
        found = {name: refs[name] for name in branches}
    except FAILURES as failure:
        found = f"unknown ({failure})"
    # Never retried, even if the refs show that the server did accept the push.
    require(error is None, f"push failed: {error}; the branches are now {found}")
    expected = dict.fromkeys(branches, commit)
    require(found == expected, f"unexpected branches after the push: {found}")


def head(directory):
    return git(directory, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()


def check_head(directory, commit):
    found = head(directory)
    require(found == commit, f"{directory}: expected {commit}, found {found}")


def changed_paths(directory, *revisions):
    """List changed paths; with one revision, compare it with the working tree."""
    listing = git(directory, "diff", "--name-only", "--no-renames", "-z", *revisions, "--")
    return [name.decode(errors="replace") for name in listing.split(b"\0") if name]


def under(paths, prefixes):
    return [path for path in paths if path.startswith(prefixes)]


# Pinned sources


def check_source(alias, node):
    """Require a GitHub input whose lock agrees with what was requested."""
    label = f"flake.lock: {alias}"
    require(isinstance(node, dict), f"{label} is not a root input node")
    original, locked = node.get("original"), node.get("locked")
    valid = isinstance(original, dict) and isinstance(locked, dict)
    require(valid, f"{label} has no source")
    source = {key: original.get(key) for key in ("type", "owner", "repo")}
    valid = (
        source["type"] == "github"
        and set(original) <= {*source, "ref"}
        and set(locked) == {*source, "lastModified", "narHash", "rev"}
        and all(locked[key] == value for key, value in source.items())
        and SHA.fullmatch(str(locked["rev"]))
    )
    require(valid, f"{label} has an unexpected source")


def parse_source(flake, lock):
    """Parse flake.nix and flake.lock; fail unless they agree on one release."""
    text = flake.decode()
    release, pins = read_pins(text)
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp, "flake.lock")
        path.write_bytes(lock)
        tree = load_lock(path)
    inputs = tree["inputs"]
    for alias, node in inputs.items():
        check_source(alias, node)
    for alias, pin in pins.items():
        check_pin(tree, alias, pin["ref"])
    tags = [inputs[a]["original"].get("ref") for a in inputs if a == "hermes-agent"]
    require(HERMES_URL.findall(text) == tags, "flake.nix and flake.lock: Hermes tags differ")
    unpinned = text
    for start, end in sorted((pin["span"] for pin in pins.values()), reverse=True):
        unpinned = unpinned[:start] + unpinned[end:]
    return Source(release, text, unpinned, tree)


def source_at(directory, commit):
    files = (git(directory, "show", f"{commit}:flake.{kind}") for kind in ("nix", "lock"))
    return parse_source(*files)


def escapes(alias, node, path=()):
    """List the follows below a root input that lead outside of it."""
    found = []
    for name, child in node.get("inputs", {}).items():
        if isinstance(child, dict):
            found += escapes(alias, child, (*path, name))
        elif child[:1] != [alias]:
            found.append(((*path, name), child))
    return sorted(found)


def shape(tree):
    """Describe the root inputs without what a routine update may move."""
    result = {}
    for alias, node in tree["inputs"].items():
        kept = {key: value for key, value in node.items() if key != "locked"}
        if alias in TOOLS:
            # A tool brings its own dependencies, but must not reach for others of ours.
            kept["inputs"] = escapes(alias, node)
        if alias == "hermes-agent":  # Its release tag; parse_source checked the format.
            kept["original"] = {k: v for k, v in node["original"].items() if k != "ref"}
        result[alias] = kept
    return result


def source_changes(old, new):
    def fixed(source):
        return HERMES_URL.sub("", source.text)

    found = []
    if fixed(old) != fixed(new):
        found.append("flake.nix changed beyond the Hermes release tag")
    before, after = shape(old.tree), shape(new.tree)
    for alias in sorted({*before, *after}):
        if before.get(alias) != after.get(alias):
            found.append(f"flake.lock: the source or follows of {alias} changed")
    return found


def history_changes(directory, deploy, release):
    """Report commits since deploy that left its release, even if later reverted."""
    found = []
    for commit in git(directory, "rev-list", f"{deploy}..HEAD").decode().split():
        try:
            other = source_at(directory, commit).release
        except FAILURES as error:
            found.append(f"commit {commit} has unrecognized pins: {error}")
            continue
        if other != release:
            found.append(f"commit {commit} is on release {other}, not {release}")
    return found


# Evaluated hosts


def evaluate(directory, release):
    """Evaluate every host and require that its packages and modules are on release."""
    hosts = {}
    for family, (_, platforms) in FAMILIES.items():
        found = nix_eval(directory, family, EXPRESSIONS[family])
        require(isinstance(found, dict), f"{family}: expected an attribute set")
        check_names(list(found), family)
        for name, host in found.items():
            label = f"{family}.{name}"
            require_fields(host, ("platform", "releases", "smoke", "upgrade"), label)
            require(host["platform"] in platforms, f"{label}: unsupported platform")
            require(type(host["smoke"]) is bool, f"{label}: invalid smoke capability")
            if (upgrade := host["upgrade"]) is not None:
                require(isinstance(upgrade, dict), f"{label}: invalid autoUpgrade")
                missing = sorted(set(UPGRADE) - set(upgrade))
                require(not missing, f"{label}: autoUpgrade lacks {missing}")
                require(upgrade["enable"] is True, f"{label}: autoUpgrade is not enabled")
            releases = host["releases"]
            valid = len(releases) >= 2 and set(releases) == {release}
            require(valid, f"{label}: evaluated release {releases}, pinned {release}")
            hosts[label] = host
    return hosts


def managed(hosts):
    """Return the hosts that upgrade from this repository's deploy branch: {name: host}.

    Any other upgrade source fails: such a host would silently drop out of the checks.
    """
    result = {}
    for label, host in hosts.items():
        if host["upgrade"] is not None:
            name = label.split(".", 1)[1]
            expected = f"github:{os.environ['GITHUB_REPOSITORY']}/deploy#{name}"
            found = host["upgrade"]["flake"]
            require(found == expected, f"{label}: upgrades from {found!r}, not {expected}")
            result[name] = host
    require(result, "no host upgrades from deploy")
    return result


def settings(host):
    result = {key: value for key, value in host["upgrade"].items() if key != "held"}
    # Nixpkgs may group the same arguments differently.
    return {**result, "flags": " ".join(result["flags"]).split()}


def host_changes(old, new):
    found = [f"{name}: newly upgrades from deploy" for name in sorted(set(new) - set(old))]
    for name in sorted(set(old) & set(new)):
        before, after = old[name], new[name]
        if before["platform"] != after["platform"]:
            found.append(f"{name}: the platform changed")
        was, now = settings(before), settings(after)
        # Compare the names as well: null differs from a setting that does not exist.
        both = set(was) & set(now)
        changed = {*was} ^ {*now} | {key for key in both if was[key] != now[key]}
        if changed:
            listing = ", ".join(sorted(changed))
            found.append(f"{name}: the autoUpgrade settings changed: {listing}")
        if before["upgrade"]["held"] and not after["upgrade"]["held"]:
            found.append(f"{name}: no longer honours {MARKER}")
        if before["smoke"] and not after["smoke"]:
            found.append(f"{name}: dropped the smoke-tested service")
    return found


# Requests


def check_owner():
    """Require that the repository owner dispatched, and possibly re-ran, this run."""
    owner = os.environ["GITHUB_REPOSITORY_OWNER"]
    event = os.environ["GITHUB_EVENT_NAME"]
    actors = {os.environ["GITHUB_ACTOR"], os.environ["GITHUB_TRIGGERING_ACTOR"]}
    valid = event == "workflow_dispatch" and actors == {owner}
    require(valid, f"only a dispatch by {owner} may do this, not {event} by {actors}")


def release_request():
    """Return the requested release, or None if no release input is set."""
    values = [os.environ.get(name, "") for name in RELEASE_INPUTS]
    if not any(values):
        return None
    require(all(values), "a release needs all of the release inputs")
    run_id, candidate, branch, text = values
    require(RUN_ID.fullmatch(run_id), f"not a run ID: {run_id!r}")
    require(SHA.fullmatch(candidate), f"not a full lowercase commit SHA: {candidate!r}")
    valid = BRANCH.fullmatch(branch) and ".." not in branch
    valid = valid and branch not in ("main", "deploy", HOLD)
    require(valid, f"not a candidate branch: {branch!r}")
    hosts = []
    for word in text.split():
        name, _, state = word.partition("=")
        valid = NAME.fullmatch(name) and state == ACKNOWLEDGED
        require(valid, f"acknowledgments: expected HOST={ACKNOWLEDGED}, not {word!r}")
        hosts.append(name)
    require(len(set(hosts)) == len(hosts), "acknowledgments: duplicate host")
    for name in ("POLICY_COMMIT", "RETIRED_HOSTS"):
        require(not os.environ.get(name), f"{name} cannot be combined with a release")
    return Request(int(run_id), candidate, branch, sorted(hosts))


def required_request():
    request = release_request()
    require(request, "no release was requested")
    return request


def check_run(base):
    """Require the first attempt of the owner's recent dispatch; return its expiry."""
    check_owner()
    attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    require(attempt == "1", f"attempt {attempt}: a release needs a new dispatch")
    run_id = int(os.environ["GITHUB_RUN_ID"])
    record = api(f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run_id}")
    expected = {
        "id": run_id,
        "run_attempt": 1,
        "head_sha": base,
        "head_branch": "main",
        "event": "workflow_dispatch",
    }
    actual = {key: record[key] for key in expected}
    actual.update(path=record["path"].split("@")[0], actor=record["actor"]["login"])
    expected.update(path=WORKFLOW, actor=os.environ["GITHUB_REPOSITORY_OWNER"])
    require(actual == expected, f"run record: expected {expected}, found {actual}")
    expires = datetime.datetime.fromisoformat(record["created_at"]) + LIFETIME
    require(utcnow() < expires, f"this run expired at {expires}; dispatch a new one")
    return expires


def check_environment():
    """Fail early if the approval gate is missing or weaker than documented."""
    path = f"repos/{os.environ['GITHUB_REPOSITORY']}/environments/{ENVIRONMENT}"
    record = api(path)
    reviewers = [
        item["reviewer"]["login"]
        for rule in record["protection_rules"]
        if rule["type"] == "required_reviewers"
        for item in rule["reviewers"]
    ]
    policy = record["deployment_branch_policy"]
    branches = api(f"{path}/deployment-branch-policies")["branch_policies"]
    valid = (
        reviewers == [os.environ["GITHUB_REPOSITORY_OWNER"]]
        and record["can_admins_bypass"] is False
        and policy
        and policy["custom_branch_policies"] is True
        and [item["name"] for item in branches] == ["main"]
    )
    require(valid, f"environment {ENVIRONMENT} is not protected as documented")


def check_approval():
    """Require the owner's recorded review of this run.

    GitHub creates a missing environment without protection, and the job then starts at
    once. Such a run has no review, so it stops here.
    """
    repository, run_id = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_RUN_ID"]
    reviews = api(f"repos/{repository}/actions/runs/{run_id}/approvals")
    require(isinstance(reviews, list) and reviews, f"no approval of {ENVIRONMENT}")
    expected = ("approved", os.environ["GITHUB_REPOSITORY_OWNER"], [ENVIRONMENT])
    for review in reviews:
        environments = [item["name"] for item in review["environments"]]
        found = (review["state"], review["user"]["login"], environments)
        require(found == expected, f"approval: expected {expected}, found {found}")


def check_candidate(directory, base, candidate):
    """Require one commit on base that is one release newer; return both sources."""
    parents = git(directory, "rev-list", "--parents", "--max-count=1", candidate)
    found = parents.decode().split()
    require(found == [candidate, base], f"{candidate} is not a single commit on {base}")
    old, new = source_at(directory, base), source_at(directory, candidate)
    year, month = old.release.split(".")
    expected = f"{year}.11" if month == "05" else f"{int(year) + 1:02}.05"
    require(new.release == expected, f"expected release {expected}, found {new.release}")
    same = old.unpinned == new.unpinned and without_pins(old.tree) == without_pins(new.tree)
    require(same, "flake.nix or flake.lock changed beyond the release pins")
    control = under(changed_paths(directory, base, candidate), CONTROL)
    require(not control, f"a release cannot change {control}")
    return old, new


def verify_evidence(directory, request, base):
    """Return the digest of the validated report; see scripts/release/evidence.py."""
    import evidence  # Only a release needs it.

    repository = os.environ["GITHUB_REPOSITORY"]
    identity = (request.run_id, base, request.candidate, base)
    digest = evidence.verify(repository, *identity, directory)
    valid = isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
    require(valid, "the evidence verifier returned no digest")
    return digest


def check_release_refs(directory, request, base):
    branch = {request.branch: request.candidate}
    check_refs(directory, main=base, deploy=base, hold=base, **branch)


# Commands


def start(args):
    ref, event = os.environ["GITHUB_REF"], os.environ["GITHUB_EVENT_NAME"]
    valid = ref == "refs/heads/main" and event in ("push", "schedule", "workflow_dispatch")
    require(valid, f"only main may be promoted, not {ref} by {event}")
    directory, base = args.git.resolve(), head(args.git)
    request = release_request()
    if request is None:
        deploy = read_refs(directory)["deploy"]
        require(deploy, "the deploy branch is missing")
        check_refs(directory, main=base, deploy=deploy)
        output(mode="routine", main=base, deploy=deploy)
        return
    expires = check_run(base)
    check_release_refs(directory, request, base)
    check_candidate(directory, base, request.candidate)
    check_environment()
    digest = verify_evidence(directory, request, base)
    values = {"digest": digest, "expires": expires.isoformat()}
    output(mode="release", main=base, deploy=base, **values)


def accept(directory, reasons):
    """Accept reviewed changes only for the exact commit that the owner names."""
    listing = "; ".join(reasons)
    commit, approved = head(directory), os.environ.get("POLICY_COMMIT", "")
    require(approved, f"the owner must dispatch {commit} as policy_commit for: {listing}")
    require(approved == commit, f"policy_commit is {approved!r}, not {commit}: {listing}")
    require(not changed_paths(directory, "HEAD"), "policy_commit needs a clean checkout")
    check_owner()
    lines = [f"- `{clean(reason)}`" for reason in reasons]
    summarize("## Accepted by the owner's dispatch", "", f"Commit `{commit}`:", "", *lines)


def plan(args):
    directory, deployed = args.git.resolve(), args.deployed.resolve()
    check_head(deployed, args.deploy)
    git(directory, "merge-base", "--is-ancestor", args.deploy, "HEAD")
    old = source_at(directory, args.deploy)
    # The working tree: an updater plans its pins before anything is committed.
    files = [(directory / name).read_bytes() for name in ("flake.nix", "flake.lock")]
    new = parse_source(*files)
    crossing = f"deploy is on release {old.release} and this is {new.release}"
    require(new.release == old.release, f"{crossing}; use the release route")

    reasons = source_changes(old, new)
    reasons += history_changes(directory, args.deploy, old.release)
    paths = under(changed_paths(directory, args.deploy), POLICY)
    reasons += [f"{path} changed" for path in paths]
    before = managed(evaluate(deployed, old.release))
    after = managed(evaluate(directory, new.release))
    lost = sorted(set(before) - set(after))
    retired = sorted(os.environ.get("RETIRED_HOSTS", "").split())
    require(retired == lost, f"hosts lost from deploy: {lost}, declared retired: {retired}")
    reasons += [f"{name}: retired" for name in lost]
    reasons += host_changes(before, after)
    if reasons:
        accept(directory, reasons)

    matrix = [
        {"host": name, "runner": RUNNERS[host["platform"]], "smoke": host["smoke"]}
        for name, host in sorted(after.items())
    ]
    smoke = [row for row in matrix if row["smoke"]]
    output(matrix=json.dumps(matrix), smoke_matrix=json.dumps(smoke))


def recheck(args):
    check_refs(args.git, main=args.main, deploy=args.deploy)


def check_pull(args):
    repository = os.environ["GITHUB_REPOSITORY"]
    require(RUN_ID.fullmatch(args.pull), f"not a pull request number: {args.pull!r}")
    require(SHA.fullmatch(args.head), f"not a commit: {args.head!r}")
    record = api(f"repos/{repository}/pulls/{args.pull}")
    source = record["head"]
    actual = (record["state"], record["base"]["ref"], source["repo"]["full_name"])
    actual += (source["ref"], source["sha"])
    expected = ("open", "main", repository, UPDATE_BRANCH, args.head)
    require(actual == expected, f"pull request: expected {expected}, found {actual}")
    network(args.git, "fetch", "--no-tags", "origin", args.head)
    parents = git(args.git, "rev-list", "--parents", "--max-count=1", args.head)
    same = parents.decode().split() == [args.head, args.main]
    same = same and changed_paths(args.git, args.main, args.head) == ["flake.lock"]
    same = same and git(args.git, "show", f"{args.head}:flake.lock") == args.lock.read_bytes()
    require(same, "the pull request is not exactly the validated lockfile on its base")
    branch = {UPDATE_BRANCH: args.head}
    check_refs(args.git, main=args.main, deploy=args.deploy, **branch)


def publish(args):
    check_head(args.git, args.main)
    git(args.git, "merge-base", "--is-ancestor", args.deploy, args.main)
    recheck(args)
    push(args.git, args.main, "deploy")


def release_plan(args):
    directory, candidate = args.git.resolve(), args.candidate.resolve()
    request, base = required_request(), head(directory)
    check_head(candidate, request.candidate)
    old, new = check_candidate(directory, base, request.candidate)
    before = managed(evaluate(directory, old.release))
    after = managed(evaluate(candidate, new.release))
    lost = sorted(set(before) - set(after))
    require(not lost, f"the candidate loses {lost}")
    changes = host_changes(before, after)
    require(not changes, f"the candidate changes deployment: {'; '.join(changes)}")
    for side in (before, after):
        unheld = [name for name, host in side.items() if not host["upgrade"]["held"]]
        require(not unheld, f"{unheld}: upgrades do not honour {MARKER}")
    hosts = sorted(before)
    valid = request.hosts == hosts
    require(valid, f"expected acknowledgments of {hosts}, found {request.hosts}")

    runs = f"https://github.com/{os.environ['GITHUB_REPOSITORY']}/actions/runs"
    paths = changed_paths(directory, base, request.candidate)
    summarize(
        f"## Release transition {old.release} → {new.release}: approval required",
        "",
        "Approving moves `main` and `deploy` together. It activates no host.",
        "",
        f"- base, `main` and `deploy`: `{base}`",
        f"- candidate: `{request.candidate}` on `{request.branch}`",
        f"- evidence: {runs}/{request.run_id}",
        f"- evidence digest: `{os.environ['EVIDENCE_DIGEST']}`",
        f"- this run: {runs}/{os.environ['GITHUB_RUN_ID']}",
        f"- expires: `{os.environ['EXPIRES']}`, or earlier with the evidence",
        f"- you stated `{ACKNOWLEDGED}` for: `{', '.join(hosts)}`",
        f"- changed paths: {', '.join(f'`{clean(path)}`' for path in paths)}",
        "",
        "Reject it unless every host above is still held and drained.",
    )


def release(args):
    directory = args.git.resolve()
    request, base = required_request(), head(directory)
    check_run(base)
    check_approval()
    check_candidate(directory, base, request.candidate)
    # Before the slow verification, so that a moved branch fails with a clear message.
    check_release_refs(directory, request, base)
    digest, expected = verify_evidence(directory, request, base), os.environ["EVIDENCE_DIGEST"]
    require(digest == expected, f"evidence digest: approved {expected!r}, found {digest}")
    check_release_refs(directory, request, base)
    push(directory, request.candidate, "main", "deploy")
    summarize(
        "## Release published",
        "",
        f"`main` and `deploy` moved from `{base}` to `{request.candidate}`.",
        "No host was activated. Keep every hold and follow docs/release-promotion.md.",
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="Guard main and deploy.")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(action, strings="", paths="git"):
        sub = commands.add_parser(action.__name__.replace("_", "-"))
        sub.set_defaults(action=action)
        for name in strings.split():
            sub.add_argument(f"--{name}", required=True)
        for name in paths.split():
            sub.add_argument(f"--{name}", required=True, type=Path)

    command(start)
    command(plan, "deploy", "git deployed")
    command(recheck, "main deploy")
    command(check_pull, "main deploy pull head", "git lock")
    command(publish, "main deploy")
    command(release_plan, paths="git candidate")
    command(release)
    args = parser.parse_args(argv)
    try:
        args.action(args)
    except FAILURES as error:
        print(f"error: {clean(f'{type(error).__name__}: {error}')}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
