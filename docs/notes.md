# Machine Setup Instructions

## Setting Up a Machine That Already Has a Host Configuration

Use `scripts/bootstrap.sh <host>`. It detects whether the machine is macOS
or NixOS and its architecture, refuses to continue if `<host>` is defined
for a different architecture in `outputs/<arch>/src/`, and runs the first
activation. Each step is skipped if already done, so re-run it after fixing
a failure.

On a fresh machine with no checkout, pipe it from GitHub. It clones the repo
to `~/dev/nix-config` over HTTPS and continues from there:

```bash
curl -fsSL https://raw.githubusercontent.com/b4lisong/nix-config/main/scripts/bootstrap.sh | bash -s -- <host>
```

From an existing checkout:

```bash
scripts/bootstrap.sh <host>            # run it
scripts/bootstrap.sh --dry-run <host>  # print what would change
scripts/bootstrap.sh --help            # options and the list of hosts
```

### What it does

**macOS (nix-darwin)**

1. Installs upstream Nix with the Determinate Systems installer
   (`--prefer-upstream-nix`) if `nix` is missing.
2. Installs Homebrew if the host enables `homebrew` (nix-darwin manages
   Homebrew packages but does not install Homebrew).
3. Sets `HostName` and `LocalHostName` to `<host>`, since `just` targets
   `.#$(hostname -s)`.
4. Moves `/etc/bashrc`, `/etc/zshrc` and `/etc/zshenv` to
   `*.before-nix-darwin` (restored if activation fails), then runs
   `darwin-rebuild switch` using the nix-darwin version pinned in
   `flake.lock`.

**NixOS, already installed**

1. If the host has a `hardware-configuration.nix`, compares it with
   `nixos-generate-config --show-hardware-config` and offers to replace it
   (default: keep).
2. Runs `nixos-rebuild switch --flake .#<host>`.

**NixOS, fresh install from the installer ISO (`--install`)**

Requires `hosts/linux-<host>/disks.nix`. Boot the NixOS ISO, then:

```bash
curl -fsSL https://raw.githubusercontent.com/b4lisong/nix-config/main/scripts/bootstrap.sh | bash -s -- --install <host>
```

1. Lists the disks named in `disks.nix` and asks you to type the host name
   to confirm. **Everything on those disks is erased.** `--yes` does not skip
   this.
2. Partitions, formats and mounts them with disko.
3. Regenerates `hardware-configuration.nix` from `/mnt` and offers to replace
   it (default: replace). Filesystems are mounted by UUID, and formatting
   creates new UUIDs, so keeping the old file produces a system that does
   not boot.
4. Runs `nixos-install --flake .#<host>`, which asks for a root password.
5. Copies the repo to `~/dev/nix-config` in the new system.

Remove the installer media and reboot.

### Afterwards

- If `hardware-configuration.nix` changed, review and commit it.
- The clone uses HTTPS. To push, switch to SSH:
  `git remote set-url origin git@github.com:b4lisong/nix-config.git`
- Day-to-day rebuilds: `just check`, `just rebuild`.

## Adding a New Host to the Configuration

Follow [hosts/README.md](../hosts/README.md) to create
`hosts/<platform>-<name>/`, `outputs/<arch>/src/<name>.nix`, and an entry in
`variables/default.nix`. Hosts are discovered automatically, so `flake.nix`
does not change. `git add` the new files, run `nix flake check`, then
bootstrap the machine as above.
