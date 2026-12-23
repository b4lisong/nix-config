# Release promotion

Every host with `system.autoUpgrade` activates the tip of `deploy` unattended.
`scripts/release/promote.py` guards the three workflows that can write to `main`, `deploy` or
the binary cache, so that a new NixOS release never gets there as a routine update.

| Route | Started by | Result |
|---|---|---|
| Routine | Push to `main`, or a dispatch without release inputs | `deploy` fast-forwards to `main` |
| Release | Owner's dispatch with all four `release_*` inputs, then the owner's approval | `main` and `deploy` move to the candidate together |

Both routes run only on `main`. Neither activates a host.

## Routine updates

Updates within one release stay automatic, including the weekly nixpkgs update and the tool
updates. The guard compares the commit with `deploy` and derives the build matrix from the
hosts: a host is managed if its enabled `system.autoUpgrade` tracks exactly
`github:<this repository>/deploy#<its name>`. Any other enabled source is an error.

These always block, and no input overrides them:

- The release differs from the one on `deploy`, in the pins or in the evaluated packages,
  system or Home Manager of any host. A later unrelated push does not change that.
- `flake.nix` or `flake.lock` cannot be parsed, disagree, or have an unrecognized source.
- `main` or `deploy` moved, or the `release-hold` branch exists. This is checked again before
  every cache push, merge and branch update.

These need the owner:

- Changes below `.github/`, `scripts/`, `lib/` or `outputs/`.
- Changes to `flake.nix` other than the Hermes tag, or to the source or `follows` of an input.
- A newly managed host, or changed `autoUpgrade` settings, smoke test or platform.
- A commit since `deploy` that left the release, even if it was reverted.
- A managed host that disappears. First stop its timer, then also name it in `retired_hosts`.

To accept them, review the commits and dispatch **Promote to deploy** from `main` with
`policy_commit` set to the full SHA of `main`. The normal checks and builds still run. Until
then the updaters are blocked too, because they use the same comparison.

The comparison covers every evaluated `system.autoUpgrade` setting, including the schedule,
reboot window and garbage collection, and any setting that nixpkgs adds or removes later. In
the release route the same differences always block, so change settings in a separate routine
update. A missing setting that the guard knows is an error on both routes until the guard is
updated.

The guard and all CI checks and builds run Nix with `--no-update-lock-file`: an incomplete
`flake.lock` fails instead of being resolved anew. Only the updaters' explicit
`nix flake update` changes it.

## First rollout

The commit that adds this guard changes workflows and scripts, so its own push is blocked.

1. Wait until no older run of the three workflows is queued or running.
2. Push the commit. The guard job fails and lists what needs the owner.
3. Dispatch with `policy_commit`. **The hosts activate the result on their next timer**, still
   on the old release. This adds only the hold condition to the upgrade units.
4. On each host, confirm that the condition is installed. This must print two lines:

   ```bash
   systemctl cat nixos-upgrade.service nixos-upgrade.timer | grep '!/var/lib/nixos-upgrade-hold'
   ```

A release is impossible before this, because `deploy` must already contain the condition.

## Approval environment

Create it manually, once, under **Settings → Environments** with the name `release-approval`:

- Required reviewers: only the owner.
- Prevent self-review: **off**. Otherwise a sole owner cannot approve their own dispatch.
- Allow administrators to bypass: **off**.
- Deployment branches: selected branches, with the single entry `main`.
- No secrets.

The guard checks these except self-review. GitHub creates a missing environment without
protection, so the release job also requires the owner's recorded approval of that run.

## Publishing a release

Below, B is the tip of both `main` and `deploy`, and C is the candidate: a single commit
directly on B that moves only the release pins, plus any reviewed compatibility fixes outside
`.github/` and `scripts/`.

1. **Hold the writers.** If `main` and `deploy` differ, finish routine promotion first. Then:

   ```bash
   git push origin B:refs/heads/release-hold
   ```

   Wait until no run of the three workflows is queued or running, then confirm that both
   branches are still at B. A run that passed its last check just before the hold can still
   write once.
2. **Validate C** with [`validate-release.yml`](release-validation.md), on a branch whose tip
   is C. It requires a native build of every managed host. Do not wait for the
   [advisory builds](release-validation.md#advisory-builds) of the other hosts: they never block
   a release, and their pending on-device checks matter only before activating those hosts.
3. **Hold and drain every managed host**, on the host itself:

   ```bash
   sudo touch /var/lib/nixos-upgrade-hold
   sudo systemctl stop nixos-upgrade.timer
   systemctl show -p ActiveState nixos-upgrade.service   # must be inactive or failed
   pgrep -af nixos-rebuild                               # must print nothing
   systemctl list-timers --all                           # no other upgrade scheduler
   ```

   Let a running upgrade finish instead of stopping it, then check again. The marker survives
   a reboot. It does not stop a running upgrade or a manual `nixos-rebuild`. An offline or
   unverified host blocks the release: do not acknowledge it.
4. **Dispatch** Promote to deploy from `main` with the validation run ID, the full SHA of C,
   its branch, and `HOST=held+drained` for every managed host, separated by spaces. The
   acknowledgment is your statement; CI cannot see the hosts.
5. **Approve** after comparing the run summary with your records: B, C, evidence digest, hosts
   and changed paths. Approve within 24 hours of the dispatch and of the evidence.

The guard evaluates the managed hosts of B and C itself. They must be exactly the hosts that
you acknowledged and that the validation run required. The release job compares the last two
again, without running Nix.

The release job then checks the run, the approval, C, the evidence and all four branches again
and pushes `main` and `deploy` with one atomic fast-forward. If anything differs, start over
with a new dispatch. A re-run is never accepted.

If the job fails during or after the push, read both branches before doing anything else:

```bash
git ls-remote origin refs/heads/main refs/heads/deploy refs/heads/release-hold
```

Both at C means that it was published. Both at B means that it was not. Anything else needs
the owner; keep all holds and do not dispatch again.

## After publishing

Keep the hold on every host. Upgrade one host at a time, under supervision and with working
console access, using exactly C. Verify it before the next one. A Mac or a manually managed
Linux host first needs its own
[on-device check](release-validation.md#pending-on-device-checks). Then:

1. Delete the writer hold: `git push origin :refs/heads/release-hold`.
2. Dispatch Promote to deploy without inputs. It revalidates C and fills the binary cache. No
   release closure is cached before this, so hosts upgraded earlier build more themselves.
3. On each verified host, and only when `deploy` is what it should run:

   ```bash
   sudo rm /var/lib/nixos-upgrade-hold
   sudo systemctl start nixos-upgrade.timer
   ```

   The timer catches up on missed runs, so an upgrade can start right away.

## Rollback

- **Before approval:** reject the run, delete `release-hold` and release the hosts.
- **A host fails:** stop, keep every hold, and boot its previous generation. `deploy` still
  points at C, so releasing the hold would upgrade it again.
- **C itself is wrong:** prefer a fix on top of C. It is a routine update of the new release.
- **Back to the old release:** both routes refuse this. Never reset the branches. Keep the
  holds and plan a reviewed forward revert, which the owner has to validate and push manually.
- **A release was merged into `main` by accident:** `deploy` is unaffected and the writers
  stop. Revert it on `main`, then dispatch with `policy_commit`.

## Concurrency

Promotion runs are serialized. A release that waits for approval therefore delays routine
runs, and GitHub keeps only the newest waiting run. If `main` moves during a routine run, that
run fails and the run of the newer commit takes over. Branches are read with one
`git ls-remote`. The atomic push rejects any competing update of `main` or `deploy`.

## Limits

- This is protection inside the workflows only. Anyone who can write to the repository can
  push to `main` or `deploy` directly or change the workflows. That risk is accepted.
- The hold is a branch that any writer can move or delete. Between the last check and a
  routine write there is a gap of seconds, in which a new hold is not noticed.
- The weekly update merges a pull request. If `main` moves in that gap, the squash commit lands
  on the newer `main`, and promotion validates the result again.
- Evaluation covers the attributes named above, not everything a configuration could do.
- Approval covers the branches. Every activation and reboot is a separate decision.
