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
