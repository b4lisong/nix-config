#!/usr/bin/env bash
set -euo pipefail

system_path=${1:?Pass the built oci-nixos system path}
username=$(nix eval --raw --file variables/default.nix user.username)
user_bin="$system_path/etc/profiles/per-user/$username/bin"

smoke_home=$(mktemp -d)
trap 'rm -rf -- "$smoke_home"' EXIT

for cli in "$system_path/sw/bin/claude" "$user_bin/codex" "$user_bin/hermes" "$user_bin/agy"; do
    env -i HOME="$smoke_home" PATH="$system_path/sw/bin:$user_bin" "$cli" --version
done
