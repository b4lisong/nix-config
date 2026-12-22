# Retired Hosts

The archive keeps host files at their original relative paths. See the
[retirement procedure](../hosts/README.md#retiring-a-host) for how to add a host.

## a2251

- Host configuration at [hosts/darwin-a2251](hosts/darwin-a2251).
- Flake registration at [outputs/x86_64-darwin/src/a2251.nix](outputs/x86_64-darwin/src/a2251.nix).
- Last active revision `e29bb39f63714eed467d1b9ff7c523516f0c7156`. Its system
  derivation evaluated before retirement. A full Intel build and activation
  remain unverified for this revision.

To inspect that exact configuration in a separate checkout, run the following
from the repository root.

```sh
git worktree add --detach ../nix-config-a2251 e29bb39f63714eed467d1b9ff7c523516f0c7156
```

## sksm3

- Host configuration at [hosts/darwin-sksm3](hosts/darwin-sksm3).
- Flake registration at [outputs/aarch64-darwin/src/sksm3.nix](outputs/aarch64-darwin/src/sksm3.nix).
- Last active revision `968bce7ba56bf101f13777f58c354fdcf8220a15`. Its system
  derivation evaluated before retirement. A full build and activation remain
  unverified for this revision.

## NixOS hosts retired together

These seven hosts share the last active revision
`12a2b42f780d44b94709259aada96cb9465a2df7`. All seven system derivations and
the SD image derivations for `rpi4b` and `rpiz2w` evaluated before retirement.
Full builds and activation remain unverified for this revision.

| Host | Host configuration | Flake registration |
|------|--------------------|--------------------|
| docker | [hosts/linux-docker](hosts/linux-docker) | [outputs/x86_64-linux/src/docker.nix](outputs/x86_64-linux/src/docker.nix) |
| game-server | [hosts/linux-game-server](hosts/linux-game-server) | [outputs/x86_64-linux/src/game-server.nix](outputs/x86_64-linux/src/game-server.nix) |
| k3s-c-vm | [hosts/linux-k3s-c-vm](hosts/linux-k3s-c-vm) | [outputs/x86_64-linux/src/k3s-c-vm.nix](outputs/x86_64-linux/src/k3s-c-vm.nix) |
| nixvm | [hosts/linux-nixvm](hosts/linux-nixvm) | [outputs/aarch64-linux/src/nixvm.nix](outputs/aarch64-linux/src/nixvm.nix) |
| rpi4b | [hosts/linux-rpi4b](hosts/linux-rpi4b) | [outputs/aarch64-linux/src/rpi4b.nix](outputs/aarch64-linux/src/rpi4b.nix) |
| rpiz2w | [hosts/linux-rpiz2w](hosts/linux-rpiz2w) | [outputs/aarch64-linux/src/rpiz2w.nix](outputs/aarch64-linux/src/rpiz2w.nix) |
| x1c4g | [hosts/linux-x1c4g](hosts/linux-x1c4g) | [outputs/x86_64-linux/src/x1c4g.nix](outputs/x86_64-linux/src/x1c4g.nix) |

The former Raspberry Pi 4B setup guide is at [docs/notes.md](docs/notes.md).

The shared files below were archived with these hosts. The same revision
contains them at their original paths.

- Raspberry Pi hardware module at [modules/nixos/raspberry-pi.nix](modules/nixos/raspberry-pi.nix).
- Embedded development role at [home/roles/embedded](home/roles/embedded).
