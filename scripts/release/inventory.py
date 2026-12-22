#!/usr/bin/env python3
"""Emit and compare flake host inventories.

inventory.py emit LOCAL_DIRECTORY
inventory.py compare BASE_JSON CANDIDATE_JSON

JSON goes to stdout. Exit 0 means emit succeeded or compare found equal inventories;
exit 1 means evidence is missing or invalid; exit 2 is a usage error; exit 3 means
compare found differences between valid inventories (the JSON is still printed).
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

SCHEMA = 1
# family -> (system derivation attribute, allowed platforms)
FAMILIES = {
    "darwinConfigurations": ("system", ("aarch64-darwin",)),
    "nixosConfigurations": (
        "config.system.build.toplevel",
        ("aarch64-linux", "x86_64-linux"),
    ),
}
TRIPLE = ("family", "name", "platform")
NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
STORE_PATH = re.compile(r"/nix/store/[0-9a-df-np-sv-z]{32}-[0-9A-Za-z+._?=-]+")


class InventoryError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise InventoryError(message)


def require_fields(value, fields, label):
    require(
        isinstance(value, dict) and set(value) == set(fields),
        f"{label}: expected exactly the fields {', '.join(fields)}",
    )


def parse_json(text, label):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), f"{label}: duplicate JSON key")
        return result

    try:
        return json.loads(text, object_pairs_hook=unique)
    except (ValueError, RecursionError) as error:
        raise InventoryError(f"{label}: invalid JSON: {error}") from error


def check_names(names, label):
    require(isinstance(names, list), f"{label}: expected a list of names")
    for name in names:
        require(
            isinstance(name, str) and NAME.fullmatch(name),
            f"{label}: invalid name {name!r}",
        )
    require(len(set(names)) == len(names), f"{label}: duplicate name")


def selector(family, name):
    return f"{family}.{name}.{FAMILIES[family][0]}"


def check_host(host, label):
    require_fields(host, (*TRIPLE, "selector", "drvPath", "outPath"), label)
    family, name = host["family"], host["name"]
    require(
        isinstance(family, str) and family in FAMILIES,
        f"{label}: invalid family {family!r}",
    )
    check_names([name], label)
    label = f"{label}: {family}.{name}"
    require(
        host["platform"] in FAMILIES[family][1],
        f"{label}: unsupported or mismatched platform {host['platform']!r}",
    )
    require(host["selector"] == selector(family, name), f"{label}: invalid selector")
    for key, is_drv in (("drvPath", True), ("outPath", False)):
        path = host[key]
        require(
            isinstance(path, str)
            and STORE_PATH.fullmatch(path)
            and path.endswith(".drv") == is_drv,
            f"{label}: invalid {key} {path!r}",
        )


def validate(document, label):
    """Validate evidence and return its hosts as {(family, name): platform}."""
    require_fields(document, ("schema", "enumerated", "hosts"), label)
    require(
        type(document["schema"]) is int and document["schema"] == SCHEMA,
        f"{label}: unsupported schema",
    )
    enumerated, hosts = document["enumerated"], document["hosts"]
    require_fields(enumerated, FAMILIES, f"{label}: enumerated")
    for family, names in enumerated.items():
        check_names(names, f"{label}: {family}")
    require(isinstance(hosts, list), f"{label}: hosts must be a list")
    platforms = {}
    for host in hosts:
        check_host(host, label)
        key = host["family"], host["name"]
        require(key not in platforms, f"{label}: duplicate host {'.'.join(key)}")
        platforms[key] = host["platform"]
    expected = {(family, name) for family in FAMILIES for name in enumerated[family]}
    require(
        set(platforms) == expected, f"{label}: host set does not match enumerated names"
    )
    require(platforms, f"{label}: no hosts")
    return platforms


def nix_eval(directory, family, function):
    command = ["nix", "eval", "--no-write-lock-file", "--no-update-lock-file", "--json"]
    command += [f".#{family}", "--apply", function]
    try:
        # stderr is inherited so Nix diagnostics reach the caller.
        result = subprocess.run(
            command, cwd=directory, stdout=subprocess.PIPE, check=False
        )
    except OSError as error:
        raise InventoryError(f"cannot run nix: {error}") from error
    require(
        result.returncode == 0,
        f"{family}: nix eval failed with exit code {result.returncode}",
    )
    return parse_json(result.stdout, family)


def emit(directory):
    directory = Path(directory).resolve()
    require((directory / "flake.nix").is_file(), f"{directory}: no local flake.nix")
    enumerated = {}
    for family in FAMILIES:
        names = nix_eval(directory, family, "builtins.attrNames")
        check_names(names, family)
        enumerated[family] = sorted(names)
    hosts = []
    for family, (attribute, _) in FAMILIES.items():
        # Not named outPath: Nix serialises an attrset with outPath as a string.
        metadata = nix_eval(
            directory,
            family,
            "builtins.mapAttrs (_: host: {"
            " platform = host.pkgs.stdenv.hostPlatform.system;"
            f" drv = host.{attribute}.drvPath;"
            f" out = host.{attribute}.outPath; }})",
        )
        require(
            isinstance(metadata, dict) and set(metadata) == set(enumerated[family]),
            f"{family}: metadata does not match enumerated names",
        )
        for name in enumerated[family]:
            item = metadata[name]
            require_fields(
                item, ("platform", "drv", "out"), f"{family}.{name}: metadata"
            )
            hosts.append(
                {
                    "family": family,
                    "name": name,
                    "platform": item["platform"],
                    "selector": selector(family, name),
                    "drvPath": item["drv"],
                    "outPath": item["out"],
                }
            )
    document = {"schema": SCHEMA, "enumerated": enumerated, "hosts": hosts}
    validate(document, str(directory))
    return document


def load_triples(path):
    try:
        text = Path(path).read_bytes()
    except OSError as error:
        raise InventoryError(f"cannot read {path}: {error}") from error
    platforms = validate(parse_json(text, path), path)
    return {(*key, platform) for key, platform in platforms.items()}


def compare(base_path, candidate_path):
    base, candidate = load_triples(base_path), load_triples(candidate_path)

    def rows(triples):
        return [dict(zip(TRIPLE, item)) for item in sorted(triples)]

    return {
        "equal": base == candidate,
        "added": rows(candidate - base),
        "retired": rows(base - candidate),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Emit and compare host inventories.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("emit").add_argument("directory", metavar="LOCAL_DIRECTORY")
    comparison = commands.add_parser("compare")
    comparison.add_argument("base", metavar="BASE_JSON")
    comparison.add_argument("candidate", metavar="CANDIDATE_JSON")
    args = parser.parse_args(argv)
    try:
        if args.command == "emit":
            result = emit(args.directory)
        else:
            result = compare(args.base, args.candidate)
    except InventoryError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 3 if args.command == "compare" and not result["equal"] else 0


if __name__ == "__main__":
    sys.exit(main())
