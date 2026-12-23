# Release rehearsal (manual, read-only)

`scripts/release/decision.py` answers two questions: is there a new stable NixOS release, and
what does it need next? It runs `prepare.py` on a clean export of `main` and reads `main`,
`deploy` and `release-hold` before and after. `.github/workflows/rehearse-release.yml` runs
the same command in CI.

It proposes at most a new `flake.nix` and `flake.lock`. It evaluates and builds no host, writes
nothing to GitHub and notifies nobody. No result authorizes anything: testing remains the job of
[release validation](release-validation.md), publishing that of
[release promotion](release-promotion.md).

## Running it

In CI, dispatch **Rehearse release** from `main`. It has no inputs, and on any other branch the
job is skipped, which is not a result.

Locally, from the root of a checkout that has `decision.py` and whose `origin` is this
repository. Pick any commit; `git archive` needs only that it exists locally:

```bash
commit=$(git rev-parse origin/main)   # or the full SHA of a historical commit
work=$(mktemp -d)                     # must be outside every Git repository
mkdir "$work/base"
git archive --output="$work/base.tar" "$commit"
tar -xf "$work/base.tar" -C "$work/base"

python3 -B scripts/release/decision.py --git=. --commit="$commit" \
  --summary="$work/summary.md" "$work/base" "$work/rehearsal"
```

This needs network access and, for a new release, `nix`. The sources, the clock and the
branches are always the real ones. A historical commit that is not the tip of `main` is
therefore always `stale` with `refs-moved`, or `held`. The reasons, `preparation`, `target` and
the two files still show what would be prepared from it today.

## Result

`OUTPUT_DIR` holds `decision.json`, plus `flake.nix` and `flake.lock` if `preparation` is
`prepared`. Their SHA-256 digests are under `files`. Check `state` before using them: files can
also accompany a `stale` or `held` decision. CI uploads exactly these files for 30 days and
shows a summary.

| State | Meaning | Exit |
|---|---|---|
| `held` | `release-hold` exists | 0 |
| `stale` | A branch moved, the base is not `main`, or the validation evidence does not apply | 1 |
| `blocked` | Something needs a person; see `reasons` | 1 |
| `waiting` | Routine promotion is pending, or the prepared pins are untested | 0 |
| `validating` | A validation run is in progress | - |
| `ready-for-review` | The draft was tested; the owner still decides | - |
| `current` | The base pins the newest stable release, and it is supported | 0 |

The first state in this table that applies wins, and `reasons` lists all of them. Unavailable
or contradictory sources are `blocked`, never `current`. The command cannot report
`validating` or `ready-for-review`, because nothing gives it verified validation evidence yet;
only the function `decide()` knows these states. Exit code 2 is a usage error.

`deadline` is the end of support of the release line **pinned in the base**, not of the target.
No live host is inspected, so a host may still run another release:

- `reminder` is the tightest threshold reached: `14-days`, `7-days`, `2-days` or `expired`. The
  date itself is still supported. The command keeps no history, so it repeats the value.
- If the newest release cannot be confirmed, the pinned line's own announcement is used,
  provided that the manual confirms that release and the newest announcement does not state
  another cutoff.
- Otherwise `verified` is false and there is no date. This includes every run in which either
  source cannot be read, because no earlier result is stored.

Error details go to stderr. CI keeps them on the runner, because they can quote remote text; to
see them, repeat the command locally.

## Limits

- The branches are read without a token, which works only while the repository is public.
- Only `flake.nix` and `flake.lock` of the export are compared with the commit.
- The proposed files are not evaluated. New upstream commits do not make them stale.
- Nothing runs on a schedule. A day without a run looks the same as a day without news.
