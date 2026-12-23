#!/usr/bin/env python3
"""Decide what a new stable NixOS release needs next, without changing anything.

decision.py --git CHECKOUT --commit SHA [--summary FILE] BASE_EXPORT OUTPUT_DIR

BASE_EXPORT is a clean `git archive` of SHA, and origin of CHECKOUT has the live branches.
OUTPUT_DIR must not exist. It receives decision.json, which also goes to stdout, and the
proposed flake.nix and flake.lock if prepare.py verified them. Diagnostics go to stderr only.

This command has no evidence of a validation run, so it never reports validating or
ready-for-review. Exit 0 means that nothing is wrong, 1 blocked or stale, 2 a usage error.
See docs/release-rehearsal.md.
"""

import argparse
import datetime
import hashlib
import json
import sys
import tempfile
from pathlib import Path

import prepare
import promote
from evidence import CLOCK_SKEW, MAX_AGE
from inventory import InventoryError, require
from promote import HOLD, read_refs, utcnow
from validate import SHA, git

# From the most to the least pressing; the first state with a reason is the decision.
STATES = (
    "held",
    "stale",
    "blocked",
    "waiting",
    "validating",
    "ready-for-review",  # Tested, never authorized.
    "current",
)
REASONS = {
    "release-hold": "The release-hold branch exists; only the supervised release may continue.",
    "refs-moved": "main, deploy or release-hold moved, or the base is not main; start again.",
    "refs-unknown": "The branches could not be read; check access to the repository.",
    "promotion-pending": "deploy is not at main; finish the routine promotion first.",
    "base-unusable": "The base is not a clean export of its commit with supported pins.",
    "sources-unavailable": "nixos.org could not be read; whether a release exists is unknown.",
    "sources-disagree": "The announcement and the manual disagree; compare them by hand.",
    "sources-unclear": "The release evidence is missing or not understood; read it by hand.",
    "unsupported-step": "The base's pinned line is not one release behind; plan this by hand.",
    "refs-unverified": "A new release branch is missing or could not be read.",
    "update-failed": "Updating the release pins failed; repeat it locally to see the output.",
    "candidate-rejected": "The update changed more than the release pins; it was discarded.",
    "preparation-unclear": "The preparation ended in an unknown state.",
    "deadline-unverified": "The end of support of the base's pinned line is not verified.",
    "support-ended": "The base's pinned line is unsupported, but no newer one was announced.",
    "validation-required": "The pins are prepared but untested.",
    "validation-running": "The validation run has not finished.",
    "validation-failed": "The validation run did not pass.",
    "evidence-mismatch": "The validation run belongs to another base, draft or release.",
    "evidence-expired": "The validation run did not start within the last 24 hours.",
    "validated": "The draft passed validation; publishing it still needs the owner.",
    "newest-release": "The base pins the newest stable release.",
}
THRESHOLDS = (2, 7, 14)  # Days left at which one reminder is due.
MAX_FILE = 1024 * 1024
# Failed stage of prepare.py -> reason; explain() tells the release failures apart.
FAILED = {
    "input": "base-unusable",
    "fetch": "sources-unavailable",
    "refs": "refs-unverified",
    "update": "update-failed",
    "verify": "candidate-rejected",
}


def reminder(days):
    """Name the tightest threshold reached; whoever reports sends each name only once."""
    if days is None:
        return None
    if days < 0:
        return "expired"
    return next((f"{limit}-days" for limit in THRESHOLDS if days <= limit), None)


def review(facts, now):
    """Return the (state, reason) of a prepared release from its validation run."""
    validation = facts.get("validation")
    if not validation:
        return "waiting", "validation-required"
    expected = {
        "base": facts["base"],
        "deploy": facts["after"]["deploy"],
        "candidate": facts.get("candidate"),
        "target": facts["target"],
    }
    if not all(value and validation[key] == value for key, value in expected.items()):
        return "stale", "evidence-mismatch"
    age = now - datetime.datetime.fromisoformat(validation["startedAt"])
    if not -CLOCK_SKEW <= age <= MAX_AGE:
        return "stale", "evidence-expired"
    known = {
        "running": ("validating", "validation-running"),
        "validated": ("ready-for-review", "validated"),
    }
    return known.get(validation["status"], ("blocked", "validation-failed"))


def decide(facts, now):
    """Derive the decision from facts alone; now is an aware UTC datetime.

    before and after are the branches as read around the preparation, or None. validation
    describes a run that the caller verified, and candidate the live draft commit.
    """
    found = []
    before, after = facts["before"], facts["after"]
    readable = all(side and side["main"] and side["deploy"] for side in (before, after))
    # A confirmed hold counts even if the other branches are unknown.
    if after and after[HOLD]:
        found.append(("held", "release-hold"))
    if not readable:
        found.append(("blocked", "refs-unknown"))
    else:
        if before != after or after["main"] != facts["base"]:
            found.append(("stale", "refs-moved"))
        if after["main"] != after["deploy"]:
            found.append(("waiting", "promotion-pending"))

    until, days = facts["supportedUntil"], None
    if until:
        days = (datetime.date.fromisoformat(until) - now.date()).days
    preparation = facts["preparation"]
    if preparation["status"] == "prepared":
        # Without the branches there is nothing to compare a validation run with.
        found += [review(facts, now)] if readable else []
    elif preparation["status"] == "failed":
        found.append(("blocked", preparation["reason"]))
    elif preparation["status"] != "current":
        found.append(("blocked", "preparation-unclear"))
    elif days is None:
        found.append(("blocked", "deadline-unverified"))
    elif days < 0:
        found.append(("blocked", "support-ended"))
    else:
        found.append(("current", "newest-release"))

    found.sort(key=lambda item: STATES.index(item[0]))
    return {
        "state": found[0][0],
        "reasons": [reason for _, reason in found],
        "deadline": {
            "release": facts["installed"],
            "supportedUntil": until,
            "verified": until is not None,
            "daysLeft": days,
            "reminder": reminder(days),
        },
        "authorization": "none",
    }


def parse(function, *arguments):
    try:
        return function(*arguments)
    except prepare.FAILURES:
        return None


def explain(code, facts):
    """Return the reason for an exit code of prepare.py."""
    name = {code: name for name, code in prepare.EXIT_CODES.items()}[code]
    if name != "release":
        return FAILED[name]
    if "release" in facts:
        return "unsupported-step"
    announced = parse(prepare.announced_release, facts["feed"])
    documented = parse(prepare.documented_release, facts["manual"])
    return "sources-disagree" if announced and documented else "sources-unclear"


def support_end(facts):
    """Return the last supported day of the installed line, or None if it is unverified.

    Without a confirmed newest release, the line's own announcement counts if the manual
    confirms that release and the newest announcement does not contradict its cutoff.
    """
    installed, release = facts.get("current"), facts.get("release")
    for line in (release, release["previous"]) if release else ():
        if line["version"] == installed:
            return line["supportedUntil"]
    if "manual" not in facts:
        return None
    own = parse(prepare.announced_release, facts["feed"], installed)
    documented = parse(prepare.documented_release, facts["manual"], installed)
    if not own or documented != (installed, own["released"]):
        return None
    newest = parse(prepare.announced_release, facts["feed"])
    old = newest["previous"] if newest else {}
    if old.get("version") == installed and old["supportedUntil"] != own["supportedUntil"]:
        return None
    return own["supportedUntil"]


def branches(directory):
    try:
        return read_refs(directory)
    except promote.FAILURES as error:
        print(f"error[branches]: {type(error).__name__}: {error}", file=sys.stderr)
        return None


def propose(args, candidate, facts):
    """Run prepare.py; return its result and the bytes of the verified files."""
    files = {}
    try:
        with prepare.stage("input"):
            for name in prepare.CHANGED:
                same = git(args.git, "show", f"{args.commit}:{name}")
                same = same == (args.base / name).read_bytes()
                require(same, f"{name}: differs from commit {args.commit}")
        result = prepare.prepare(args.base, candidate, facts)
        if result["status"] == "prepared":
            with prepare.stage("verify"):
                for name in prepare.CHANGED:
                    files[name] = (candidate / name).read_bytes()
                    require(len(files[name]) <= MAX_FILE, f"{name}: too large")
    except SystemExit as error:
        return {"status": "failed", "reason": explain(error.code, facts)}, {}
    return result, files


def rehearse(args):
    """Return the manifest and the proposed files."""
    facts = {}
    before = branches(args.git)
    with tempfile.TemporaryDirectory(dir=args.output.parent) as temp:
        result, files = propose(args, Path(temp, "candidate"), facts)
    after, now = branches(args.git), utcnow()
    installed, release = facts.get("current"), facts.get("release")
    next_line = release and release["previous"]["version"] == installed
    target = release["version"] if next_line else None
    observed = {
        "base": args.commit,
        "before": before,
        "after": after,
        "preparation": result,
        "installed": installed,
        "target": target,
        "supportedUntil": support_end(facts),
    }
    scripts = sorted(Path(__file__).parent.glob("*.py"))
    # Fields are selected one by one: the result also names a local path.
    manifest = {
        "schema": 1,
        "checkedAt": now.isoformat(timespec="seconds"),
        "base": args.commit,
        "refs": {"before": before, "after": after},
        "preparation": result["status"],
        "target": target,
        "release": release,
        "tools": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in scripts},
        **decide(observed, now),
    }
    if files:
        digests = {n: hashlib.sha256(data).hexdigest() for n, data in files.items()}
        manifest["files"] = digests
        manifest.update({key: result[key] for key in ("inputs", "previousInputs")})
    return manifest, files


def summarize(manifest):
    """Describe the manifest in Markdown; every value in it has a checked format."""
    deadline = manifest["deadline"]
    until = "end of support not verified"
    if deadline["verified"]:
        left = deadline["daysLeft"]
        until = f"supported until {deadline['supportedUntil']} ({left} days left)"
    lines = [
        f"## Release rehearsal: {manifest['state']}",
        "",
        *(f"- `{reason}`: {REASONS[reason]}" for reason in manifest["reasons"]),
        f"- pinned in the base: {deadline['release'] or 'unknown'}, {until}",
        f"- reminder due: {deadline['reminder'] or 'none'}",
        f"- target: {manifest['target'] or 'none'}",
        f"- base: `{manifest['base']}`",
    ]
    for side, found in manifest["refs"].items():
        text = "unknown"
        if found:
            text = ", ".join(f"{name} `{sha or 'absent'}`" for name, sha in found.items())
        lines.append(f"- branches {side}: {text}")
    for name, digest in manifest.get("files", {}).items():
        lines.append(f"- proposed {name}: `sha256:{digest}`")
    lines += ["", "Nothing was built, published or activated. This authorizes nothing."]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Rehearse the next release decision.")
    parser.add_argument("--git", required=True, type=Path, metavar="CHECKOUT")
    parser.add_argument("--commit", required=True, metavar="SHA")
    parser.add_argument("--summary", type=Path, metavar="FILE")
    parser.add_argument("base", metavar="BASE_EXPORT", type=Path)
    parser.add_argument("output", metavar="OUTPUT_DIR", type=Path)
    args = parser.parse_args(argv)
    args.git, args.base = args.git.absolute(), args.base.absolute()
    try:
        require(SHA.fullmatch(args.commit), f"not a full commit SHA: {args.commit!r}")
        args.output = prepare.check_destination(args.base, args.output.absolute())
    except (InventoryError, OSError) as error:
        parser.error(str(error))

    manifest, files = rehearse(args)
    text = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    args.output.mkdir()
    for name, data in {**files, "decision.json": text.encode()}.items():
        (args.output / name).write_bytes(data)
    if args.summary:
        with args.summary.open("a") as handle:
            handle.write(summarize(manifest))
    sys.stdout.write(text)
    return 1 if manifest["state"] in ("blocked", "stale") else 0


if __name__ == "__main__":
    sys.exit(main())
