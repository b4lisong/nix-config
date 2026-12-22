# Release validation (manual pilot)

`.github/workflows/validate-release.yml` builds a candidate commit for every host on native
GitHub-hosted runners. It is read-only: it does not publish, write a cache, repair, push or
activate, and a green run authorizes none of those, nor a rollout.

A result has two separate parts:

- **CI build validation** (`status`): `validated` means that every host built natively and the
  evidence is consistent. It says nothing about activation.
- **On-device checks** (`onDevice`): one `pending` entry per macOS host, with its ID, the
  candidate SHA and the command. CI never clears these, whatever its own result.

## Running it

Dispatch it from `main` with the full SHA of a commit on a branch of this repository. On any
other branch every job is skipped and there is no report, so a run without a report is not a
validation.

- **Baseline probe:** use the tip of `main`. Do this first to measure runner capacity.
- **Candidate:** the commit must descend from the tip of `main`. Refresh a sibling first.

If `main` or `deploy` moves during the run, the result is blocked. To retry a capacity
failure, use **Re-run all jobs** once, or a targeted retry. "Re-run failed jobs" always
blocks, because it mixes two attempts of one run.

## Targeted retry

When some hosts passed and others failed or were cancelled, build only the others: dispatch
the workflow again from `main` with the same `candidate` and set `retry_run_id` to the ID of
the blocked run, which is the number in its URL. Leave it empty for a full run. Nothing is
retried automatically.

`plan` repeats all of its own checks, then reuses a host only if its job succeeded and its
evidence row passed. Every other host is built. `aggregate` downloads the previous plan and
report again, queries GitHub again, and must reach the same selection. Reused rows keep the
run, attempt and manifest digest that produced them. They are under `retry` in the report,
and the summary lists the hosts of each run.

The retry is rejected if:

- `main`, `deploy`, the candidate, the inventories or the smoke tests changed. This includes
  any push to `main`, even one that fixes the workflow.
- The run is not completed, not blocked, or was itself a retry. If a retry fails, name the
  original full run again.
- The latest attempt has no plan or report, because it expired or the attempt was partial.
  Older attempts are never used, so do not re-run a run that you want to retry.
- The plan job failed, or the records contradict each other: duplicate rows or jobs, a wrong
  digest, or a successful job with failing evidence.
- No host passed, or every host did.

In all of these cases except a failed retry, dispatch a full run instead.

## What is checked

| Job | Checks |
|---|---|
| `plan` | Commit, ancestry and refs; equal host inventories; all-systems flake check |
| `validate <NixOS host>` | Platform, flake check, derivation, dry run, full build, smoke test |
| `validate <macOS host>` | Platform, flake check, derivation, full build, executable `activate` in the output |
| `aggregate` | One passing row per host, built or reused; GitHub's run and job records; unmoved refs |

Runners are chosen by platform in `scripts/release/validate.py`. The CLI smoke test runs for
each NixOS host with a Home Manager `hermes-agent` user service, and a candidate that drops
that service is blocked. Nix warnings are failures. A failed host check is repeated on the
base and the result is reported, but failing there too does not excuse the candidate.

The plan, rows and report are kept for 30 days as JSON artifacts of the run and attempt.
Expired evidence requires a new run. Raw logs can hold sensitive text, so they are not
uploaded and are lost with the runner. Errors name the failed command and its exit code or
number of warnings; to see the output, repeat the command locally (see below).

## Pending on-device checks

`darwin-rebuild check` requires root and executes the candidate's activation script in check
mode, which expects the host's real user. CI therefore never runs it. It only reads the file
metadata of the built `activate` script, without executing it.

For each host listed as pending, on that host and in a clean checkout of exactly the
candidate SHA in the report:

```bash
sudo darwin-rebuild check --flake .#<name>
```

The report is not updated afterwards. A passing check does not authorize activation or a
rollout either; that remains a separate decision by the owner.

## Limits

- The smoke test executes candidate programs as the runner user, who could tamper with that
  job's evidence. This assumes a reviewed candidate. A retry reuses such evidence as it is.
- The username for the smoke test comes from the base, so a candidate that renames it fails.
- The candidate's lock changes are recorded as a digest, not reviewed.

## Offline use

`plan`, `build` and `aggregate` run locally on two clean Git checkouts. Pass
`preflight --refs FILE` (`{"branch", "head", "deploy"}`) and `aggregate --github FILE`
(`{"run", "jobs", "refs"}`, as returned by the API) instead of using the network. An offline
report is at best `unverified`, with exit code 3.

```bash
python3 -B scripts/release/validate.py preflight --repository=OWNER/REPO \
  --ref=refs/heads/main --base=BASE_SHA --candidate=CANDIDATE_SHA \
  --run-id=0 --run-attempt=1 --git=. --refs=refs.json --output=identity.json
python3 -B scripts/release/validate.py plan --identity=identity.json \
  --base=BASE_CHECKOUT --candidate=CANDIDATE_CHECKOUT --output=NEW_DIR
```

For a retry, add `--retry-run-id=ID --previous=DIR` to `preflight`, `plan` and `aggregate`.
`DIR` holds the previous run's `plan/manifest.json` and `report/report.json`. The `--refs` and
`--github` files then also need `"source": {"run", "jobs"}`, the API records of that run and
its latest attempt; `preflight` copies them to `DIR/source.json`.

To test the selection on archived files without Nix, call
`validate.select(manifest, previous, report, source)` with the parsed JSON. It only compares
its arguments, so also load `previous` with `validate.load_manifest(path, report["manifest"])`
to check its digest. For a replay, `manifest` can be a copy of `previous`.
