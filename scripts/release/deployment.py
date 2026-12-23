#!/usr/bin/env python3
"""Evaluate how every host upgrades, and which hosts track this repository's deploy branch.

deployment.py LOCAL_DIRECTORY RELEASE

This is the only definition of a managed host. promote.py builds and releases these hosts,
and validate.py requires their builds. The command prints evaluate() as JSON. Exit 0 means
success and 1 that a host is invalid or on another release.
"""

import argparse
import json
import sys

from inventory import FAMILIES, InventoryError, check_names, nix_eval
from inventory import require, require_fields

MARKER = "/var/lib/nixos-upgrade-hold"  # Also in modules/nixos/default.nix.
CONDITION = f"!{MARKER}"
# The settings that must exist. Nix reports all of them, and any others are compared too.
UPGRADE = ("enable", "flake", "flags", "operation", "upgrade", "allowReboot", "channel")
UPGRADE += ("dates", "fixedRandomDelay", "persistent", "randomizedDelaySec")
UPGRADE += ("rebootWindow", "runGarbageCollection", "held")
# Whether a Home Manager user declares the Hermes user service, which the smoke test needs.
HERMES = """builtins.any (user: (user.systemd.user.services or {}) ? hermes-agent)
    (builtins.attrValues (host.config.home-manager.users or {}))"""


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
        HERMES,
        """if cfg.system.autoUpgrade.enable then cfg.system.autoUpgrade // {
    held = held cfg.systemd.services.nixos-upgrade && held cfg.systemd.timers.nixos-upgrade;
  } else null""",
    ),
}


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


def managed(hosts, repository):
    """Return the hosts that upgrade from the deploy branch of repository: {name: host}.

    Any other upgrade source fails: such a host would silently drop out of the checks.
    """
    result = {}
    for label, host in hosts.items():
        if host["upgrade"] is not None:
            name = label.split(".", 1)[1]
            expected = f"github:{repository}/deploy#{name}"
            found = host["upgrade"]["flake"]
            require(found == expected, f"{label}: upgrades from {found!r}, not {expected}")
            result[name] = host
    require(result, "no host upgrades from deploy")
    return result


def host_ids(names):
    """Return the inventory IDs of managed hosts; only NixOS has system.autoUpgrade."""
    return sorted(f"nixosConfigurations.{name}" for name in names)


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


def check_unchanged(before, after):
    """Require that a candidate manages the same hosts in the same way as its base."""
    lost = sorted(set(before) - set(after))
    require(not lost, f"the candidate loses {lost}")
    changes = host_changes(before, after)
    require(not changes, f"the candidate changes deployment: {'; '.join(changes)}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Print how every host upgrades.")
    parser.add_argument("directory", metavar="LOCAL_DIRECTORY")
    parser.add_argument("release", metavar="RELEASE")
    args = parser.parse_args(argv)
    try:
        hosts = evaluate(args.directory, args.release)
    except InventoryError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(hosts, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
