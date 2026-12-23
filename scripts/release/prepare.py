#!/usr/bin/env python3
"""Detect a new stable NixOS release and prepare an updated copy of this flake.

prepare.py BASE_EXPORT NEW_DIR

BASE_EXPORT is a trusted, clean `git archive` directory. NEW_DIR must not exist; it is
created only once the candidate has been verified. Only the three release pins may differ
from BASE_EXPORT. The candidate is not evaluated or built here.

JSON goes to stdout with status "prepared" or "current" (no newer release, NEW_DIR not
created); both exit 0. Exit 2 is a usage error and EXIT_CODES lists the failures.
"""

import argparse
import contextlib
import datetime
import email.utils
import hashlib
import http.client
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path

from inventory import InventoryError, parse_json, require

EXIT_CODES = {
    "input": 3,  # unusable paths, flake.nix or flake.lock
    "fetch": 4,  # nixos.org could not be read
    "release": 5,  # release evidence is missing, ambiguous or contradictory
    "refs": 6,  # a release branch is missing or could not be probed
    "update": 7,  # copying the base or nix flake update failed
    "verify": 8,  # the candidate differs in an unexpected way
}
FEED = "https://nixos.org/blog/announcements-rss.xml"
MANUAL = "https://nixos.org/manual/nixos/stable/release-notes"
MAX_BYTES = 32 * 1024 * 1024
# root input alias -> (owner, repo, release branch prefix)
INPUTS = {
    "nixpkgs": ("NixOS", "nixpkgs", "nixpkgs-"),
    "nix-darwin": ("nix-darwin", "nix-darwin", "nix-darwin-"),
    "home-manager": ("nix-community", "home-manager", "release-"),
}
CHANGED = ["flake.lock", "flake.nix"]
VERSION = r"\d\d\.(?:05|11)"
DATE = r"\d{4}-\d\d-\d\d"
HEADING = rf"Release ({VERSION}) \(“[^”]+”, (\d{{4}})\.(\d\d)/(\d\d|\?\?)\)"
FAILURES = (InventoryError, OSError, ValueError, ET.ParseError)
FAILURES += (http.client.HTTPException, subprocess.SubprocessError)


@contextlib.contextmanager
def stage(name):
    """Report any expected failure and exit with the code of this stage."""
    try:
        yield
    except FAILURES as error:
        print(f"error[{name}]: {type(error).__name__}: {error}", file=sys.stderr)
        raise SystemExit(EXIT_CODES[name]) from error


def today():
    return datetime.datetime.now(datetime.timezone.utc).date()


def snapshot(root):
    """Map every path below root to (executable, digest); directories have no digest."""

    def fail(error):
        raise error

    require(root.is_dir() and not root.is_symlink(), f"{root}: not a directory")
    entries = {}
    for parent, directories, files in os.walk(root, onerror=fail):
        for path in (Path(parent, name) for name in directories + files):
            mode = path.lstat().st_mode
            regular = stat.S_ISREG(mode)
            require(regular or stat.S_ISDIR(mode), f"{path}: not a file or directory")
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if regular else None
            name = path.relative_to(root).as_posix()
            entries[name] = (regular and bool(mode & 0o111), digest)
    return entries


def check_destination(base, destination):
    require(not os.path.lexists(destination), f"{destination}: already exists")
    parent = destination.parent.resolve()
    require(parent.is_dir(), f"{parent}: parent is not a directory")
    for ancestor in (parent, *parent.parents):
        require(not ancestor.samefile(base), f"{destination}: inside {base}")
        # Nix would evaluate the enclosing repository instead of the candidate.
        in_git = os.path.lexists(ancestor / ".git")
        require(not in_git, f"{destination}: inside the Git repository {ancestor}")
    return parent / destination.name


def read_pins(text):
    """Return the release and {alias: {url, ref, span}} assigned in flake.nix."""
    pins, versions = {}, set()
    for alias, (owner, repo, prefix) in INPUTS.items():
        found = list(re.finditer(rf'^[ \t]*{alias}\.url = "([^"\n]*)";', text, re.M))
        require(len(found) == 1, f"flake.nix: expected exactly one {alias}.url")
        suffix = "(?:-darwin)?" if alias == "nixpkgs" else ""
        pattern = rf"github:{owner}/{repo}/({prefix}({VERSION}){suffix})"
        match = re.fullmatch(pattern, found[0][1])
        require(match, f"flake.nix: unsupported {alias}.url {found[0][1]!r}")
        pins[alias] = {"url": match[0], "ref": match[1], "span": found[0].span(1)}
        versions.add(match[2])
    require(len(versions) == 1, "flake.nix: the release pins do not match")
    return versions.pop(), pins


def load_lock(path):
    """Expand the lock graph from its root, so that node names do not matter."""
    lock = parse_json(path.read_bytes(), "flake.lock")
    valid = isinstance(lock, dict) and set(lock) == {"nodes", "root", "version"}
    valid = valid and lock["version"] == 7 and isinstance(lock["nodes"], dict)
    require(valid and isinstance(lock["root"], str), "flake.lock: unsupported structure")
    nodes, reached = lock["nodes"], set()

    def expand(reference, parents):
        if isinstance(reference, list):  # A follows path of input names, not nodes.
            return reference
        valid = isinstance(reference, str) and isinstance(nodes.get(reference), dict)
        require(valid, f"flake.lock: invalid node reference {reference!r}")
        require(reference not in parents, f"flake.lock: cycle at {reference!r}")
        reached.add(reference)
        node, parents = nodes[reference], (*parents, reference)
        inputs = node.get("inputs", {})
        require(isinstance(inputs, dict), f"flake.lock: invalid inputs of {reference!r}")
        expanded = {name: expand(child, parents) for name, child in inputs.items()}
        return {**node, "inputs": expanded}

    tree = expand(lock["root"], ())
    require(reached == set(nodes), "flake.lock: unreachable nodes")
    return tree


def check_pin(tree, alias, ref, rev=None):
    """Check a root input against its expected GitHub source; return its revision."""
    owner, repo, _ = INPUTS[alias]
    source = {"type": "github", "owner": owner, "repo": repo}
    node = tree["inputs"].get(alias)
    require(isinstance(node, dict), f"flake.lock: {alias} is not a root input node")
    original, locked = node.get("original"), node.get("locked")
    label = f"flake.lock: {alias}"
    require(original == {**source, "ref": ref}, f"{label} is not {ref}: {original!r}")
    valid = (
        isinstance(locked, dict)
        and set(locked) == {*source, "lastModified", "narHash", "rev"}
        and all(locked[key] == value for key, value in source.items())
        and type(locked["lastModified"]) is int
        and re.fullmatch(r"sha256-[A-Za-z0-9+/]{43}=", str(locked["narHash"]))
        and re.fullmatch(r"[0-9a-f]{40}", str(locked["rev"]))
    )
    require(valid, f"{label} has an unexpected source: {locked!r}")
    require(rev in (None, locked["rev"]), f"{label} is {locked['rev']}, probed {rev}")
    return locked["rev"]


def without_pins(tree):
    def strip(node):
        return {k: v for k, v in node.items() if k not in ("locked", "original")}

    inputs = tree["inputs"].items()
    return {**tree, "inputs": {k: strip(v) if k in INPUTS else v for k, v in inputs}}


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "release-prepare"})
    with urllib.request.urlopen(request, timeout=30) as response:
        valid = response.status == 200 and response.url.startswith("https://nixos.org/")
        require(valid, f"{url}: unexpected response {response.status} {response.url}")
        body = response.read(MAX_BYTES + 1)
    require(len(body) <= MAX_BYTES, f"{url}: exceeds {MAX_BYTES} bytes")
    return body


class Page(HTMLParser):
    """Collect the text chunks of a page and the [href, text] of its links."""

    def __init__(self, html):
        super().__init__()
        self.chunks, self.links, self.in_link = [], [], False
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.links.append([dict(attrs).get("href") or "", ""])
            self.in_link = True

    def handle_endtag(self, tag):
        self.in_link = self.in_link and tag != "a"

    def handle_data(self, data):
        self.chunks.append(data)
        if self.in_link:
            self.links[-1][1] += data


def announced_release(body, only=None):
    """Read the newest stable release, or only the given one, from the announcement feed."""
    found = {}
    for item in ET.fromstring(body).iter("item"):
        # Prerelease titles such as "NixOS 26.11beta released" do not match.
        title = (item.findtext("title") or "").strip()
        match = re.fullmatch(rf"NixOS ({VERSION}) released", title)
        if match and only in (None, match[1]):
            require(match[1] not in found, f"{title!r} is announced more than once")
            found[match[1]] = item
    require(found, f"{FEED}: no stable release")
    version = max(found)
    year, month = version.split(".")
    previous = f"{year}.05" if month == "11" else f"{int(year) - 1:02}.11"
    published = email.utils.parsedate_to_datetime(found[version].findtext("pubDate") or "")
    require(published.tzinfo, f"NixOS {version}: pubDate has no timezone")
    released = published.astimezone(datetime.timezone.utc).date()
    require(released <= today(), f"NixOS {version}: released in the future")

    content = "{http://purl.org/rss/1.0/modules/content/}encoded"
    text = "".join(Page(found[version].findtext(content) or "").chunks)
    text = " ".join(text.split())
    support = re.findall(rf"\bup until ({DATE})", text)
    require(len(support) == 1, f"NixOS {version}: unclear support date")
    old = re.findall(rf"\bThe old release ({VERSION})\b.{{0,400}}?\bafter ({DATE})", text)
    valid = len(old) == 1 and old[0][0] == previous
    require(valid, f"NixOS {version}: unclear end of support for old release {previous}")
    until, old_until = map(datetime.date.fromisoformat, (support[0], old[0][1]))
    require(released <= old_until < until, f"NixOS {version}: dates are out of order")
    return {
        "version": version,
        "released": str(released),
        "supportedUntil": str(until),
        "previous": {"version": previous, "supportedUntil": str(old_until)},
        "sources": [FEED, MANUAL],
    }


def documented_release(body, only=None):
    """Read the first released version, or only the given one, and its date from the manual."""
    for href, text in Page(body.decode()).links:
        anchor = re.fullmatch(rf"[^#]*#sec-release-({VERSION})", href)
        if anchor and only in (None, anchor[1]):
            label = " ".join(text.split())
            heading = re.fullmatch(HEADING, label)
            valid = heading and heading[1] == anchor[1]
            require(valid, f"{MANUAL}: unexpected heading {label!r} for {anchor[1]}")
            if heading[4] != "??":  # An unreleased version has no day yet.
                return heading[1], "-".join(heading.group(2, 3, 4))
    raise InventoryError(f"{MANUAL}: no stable release")


def run(command, **options):
    # stderr is inherited so diagnostics reach the caller.
    result = subprocess.run(command, stdout=subprocess.PIPE, check=False, **options)
    require(result.returncode == 0, f"{command}: exit code {result.returncode}")
    return result.stdout


def probe(alias, ref):
    owner, repo, _ = INPUTS[alias]
    url, head = f"https://github.com/{owner}/{repo}.git", f"refs/heads/{ref}"
    # Ignore user, system and repository configuration, which could rewrite the URL.
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    env.update(GIT_ALLOW_PROTOCOL="https", GIT_TERMINAL_PROMPT="0")
    command = ["git", "ls-remote", "--exit-code", url, head]
    output = run(command, cwd="/", env=env, timeout=60)
    match = re.fullmatch(rf"([0-9a-f]{{40}})\t{re.escape(head)}\n".encode(), output)
    require(match, f"{url}: unexpected answer for {head}")
    return match[1].decode()


def verify(candidate, before, flake, base_tree, refs, revs):
    after = snapshot(candidate)
    changed = sorted(p for p in {*before, *after} if before.get(p) != after.get(p))
    require(changed == CHANGED, f"unexpected changed paths: {changed}")
    for path in CHANGED:
        # Directories have no digest.
        regular = path in after and after[path][1] is not None
        require(regular, f"{path}: missing or not a regular file")
        require(before[path][0] == after[path][0], f"{path}: mode changed")
    require((candidate / "flake.nix").read_bytes() == flake, "flake.nix: unexpected edit")
    tree = load_lock(candidate / "flake.lock")
    for alias, ref in refs.items():
        check_pin(tree, alias, ref, revs[alias])
    same = without_pins(tree) == without_pins(base_tree)
    require(same, "flake.lock: changed beyond the release pins")


def prepare(base, destination, facts=None):
    """Prepare a candidate; facts, if given, collects what was known before a failure."""
    facts = {} if facts is None else facts
    with stage("input"):
        before = snapshot(base)
        require(".git" not in before, f"{base}: contains .git, not a clean export")
        destination = check_destination(base, destination)
        text = (base / "flake.nix").read_bytes().decode()
        current, pins = read_pins(text)
        facts["current"] = current
        base_tree = load_lock(base / "flake.lock")
        old_revs = {a: check_pin(base_tree, a, pin["ref"]) for a, pin in pins.items()}
    with stage("fetch"):
        feed, manual = fetch(FEED), fetch(MANUAL)
        facts.update(feed=feed, manual=manual)
    with stage("release"):
        release = announced_release(feed)
        version = release["version"]
        announced, documented = (version, release["released"]), documented_release(manual)
        require(announced == documented, f"sources disagree: {announced}, {documented}")
        facts["release"] = release  # Only what both sources confirm.
        result = {"schema": 1, "status": "current", "current": current, "release": release}
        if current == version:
            return result
        one_step = current == release["previous"]["version"]
        require(one_step, f"{current} is not one step behind {version}")
    with stage("refs"):
        refs = {alias: prefix + version for alias, (_, _, prefix) in INPUTS.items()}
        revs = {alias: probe(alias, ref) for alias, ref in refs.items()}

    urls = {a: f"github:{o}/{r}/{refs[a]}" for a, (o, r, _) in INPUTS.items()}
    for alias in sorted(pins, key=lambda alias: pins[alias]["span"], reverse=True):
        start, end = pins[alias]["span"]
        text = text[:start] + urls[alias] + text[end:]
    with stage("update"), tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        candidate = Path(temp, "candidate")
        shutil.copytree(base, candidate, symlinks=True)
        (candidate / "flake.nix").write_bytes(text.encode())
        run(["nix", "flake", "update", *INPUTS], cwd=candidate, timeout=1800)
        with stage("verify"):
            require(snapshot(base) == before, f"{base}: base was modified")
            verify(candidate, before, text.encode(), base_tree, refs, revs)
            candidate.rename(destination)
    result["inputs"] = {a: {"url": urls[a], "rev": revs[a]} for a in INPUTS}
    result["previousInputs"] = {
        a: {"url": pins[a]["url"], "rev": old_revs[a]} for a in INPUTS
    }
    result.update(status="prepared", candidate=str(destination), changedPaths=CHANGED)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="Prepare a NixOS release candidate.")
    parser.add_argument("base", metavar="BASE_EXPORT", type=Path)
    parser.add_argument("destination", metavar="NEW_DIR", type=Path)
    args = parser.parse_args(argv)
    result = prepare(args.base.absolute(), args.destination.absolute())
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
