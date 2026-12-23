# Release draft (manual)

`.github/workflows/draft-release.yml` turns a [rehearsal](release-rehearsal.md) into one draft
pull request and requests its [validation](release-validation.md). It never merges, promotes,
caches or activates anything, and nothing starts it but a person. Publishing a release remains
[release promotion](release-promotion.md); **the pull request itself is never merged**.

| Job | Can write | Does |
|---|---|---|
| `rehearse` | Nothing | Runs `decision.py` on a clean export of `main`, as in the rehearsal |
| `publish` | Branches, pull requests | Checks the proposal again; writes `automated/release-YY.MM` and its draft |
| `dispatch` | Workflow runs | Starts `validate-release.yml` on `main` for exactly that commit |

The last two run only if the decision is `waiting`, its only reason is `validation-required`
and the pins are `prepared`. They use only the scripts of the dispatched commit of `main`. The
candidate is data to them; only `rehearse` runs Nix, and that step has no token.

## Running it

1. Check that `main` and `deploy` are equal, that `release-hold` does not exist and that no run
   of **Validate release candidate** is active.
2. Dispatch **Draft release** from `main`. It has no inputs.
3. Read the summaries:

   | Result | Meaning |
   |---|---|
   | Only `rehearse` ran, green | No draft is due: current, held, or promotion is pending |
   | `rehearse` failed | Blocked or stale; the summary has the reason |
   | `written` | The draft is new or replaced |
   | `unchanged` | The live draft already has exactly these pins on this base |
   | `validation requested` | A validation run of this commit was started; the summary links it. Nothing is validated yet |
   | `validation requested earlier` | A run of exactly this commit exists, so none was requested. It may be unfinished or have failed: read its result |
   | `publish stopped`, `dispatch stopped` | See [Recovery](#recovery) |

4. Follow the validation run. Its result does not appear on the pull request. A failed,
   cancelled or expired validation is not repeated: dispatch **Validate release candidate**
   yourself, with the commit of the draft.

Dispatching again is safe. Identical pins on the same base write nothing. If upstream or `main`
moved, the commit is replaced in the same pull request, and an earlier validation no longer
applies. A draft is not replaced while any validation is active.

## What is checked

`publish` requires, again and without the results of `rehearse`:

- This workflow, on `main`, at the dispatched commit; `main` and `deploy` at that commit; no
  `release-hold`.
- The same announcement, manual and three upstream revisions as in the rehearsal.
- A single commit directly on `main` that moves only the three release pins, by one release,
  in `flake.nix` and `flake.lock`, with unchanged file modes.
- Either neither a branch nor a pull request, or both: exactly one, ever, from this branch. It
  must be open, a draft, without auto-merge, onto `main` and at the tip of the branch.
- Proof that the tip is its own, as described below.

The branches and the pull request are read once more just before the write. The push states the
exact commit that it replaces, or that the branch must not exist, so a push in between wins.
`dispatch` repeats the checks of the branches, the draft and its ownership.

**Validation runs.** `validate-release.yml` titles each run `Validate release SHA`. `dispatch`
reads all of its runs and requests one only if none of them can be of this commit:

- A run with exactly this title, by a dispatch on `main` at the same base, counts as the
  request, whatever its result. No second one is made.
- Any other active run stops it, because a new request could displace a waiting one.
- A run with this title but another base, branch or event is ambiguous and stops it. So does a
  run since the draft was written whose title does not name a full commit.
- A completed run of another commit is ignored, even on the same base.

The run that GitHub returns for the request must have the same title, base, branch and event.

**Ownership.** The commit message names the run that wrote it, but only as a pointer. That run
must be a dispatch of this workflow on `main` of this repository, at the parent of the commit,
with a successful `publish` job. Its artifact `release-draft-RUN-ATTEMPT` must have the digest
that GitHub recorded and name exactly this run, base, branch, commit and pull request. Authors,
titles and descriptions are never used.

## Taking over

Push to the branch, mark the pull request as ready, or close it. Every later run then stops
without writing. Editing its title or description is safe too: they are written only once.

Continue by hand as described in [release promotion](release-promotion.md#publishing-a-release):
keep reviewed fixes in one commit directly on `main`, on a branch with another name, and
dispatch the validation yourself. Nothing hands a branch back to the workflow.

## Recovery

Nothing is retried or cleaned up automatically. Always look first:

```bash
git ls-remote origin refs/heads/main refs/heads/deploy refs/heads/release-hold \
  'refs/heads/automated/release-*'
gh pr list --state all --head automated/release-YY.MM
gh run list --workflow=validate-release.yml
```

| Situation | Next step |
|---|---|
| A branch or source moved, or a validation is active | Dispatch **Draft release** again later |
| The branch exists, but no pull request ever did | Check that the commit is the one of the failed run and that nobody else needs it. Then delete exactly that commit: `git push --force-with-lease=refs/heads/BRANCH:SHA origin :refs/heads/BRANCH`, and dispatch again |
| A pull request exists, but the receipt is missing, or expired after 90 days | The workflow cannot continue. Take over; the commit can still be validated by hand |
| The branch was deleted, or the pull request was closed | The same: take over under another branch name |
| `dispatch` stopped before its request | Use **Re-run failed jobs**, or dispatch again |
| Validation runs are ambiguous | Read the runs that the error names. If none is a good validation of the draft, dispatch **Validate release candidate** yourself with its commit |
| The list of validation runs is incomplete, has duplicates or changed while it was read | Dispatch **Draft release** again later. If it persists, take over |
| There are more than 1000 validation runs | Take over, or raise `PAGES` in `scripts/release/draft.py` in a reviewed change. Keep the old runs: they are evidence |
| The answer to the request was lost | Look for the run. If it exists, use it. If not, dispatch **Draft release** again: it checks the runs first |

A pull request cannot be deleted, so once one exists without a receipt, that release is
finished by hand. This is deliberate: guessing could overwrite somebody's work. Do not use
**Re-run failed jobs** after `publish` stopped, because that attempt has no rehearsal of its own.

## Limits

- Anyone who can write to the repository can also move the branch or change the workflows. The
  checks protect work from mistakes, not from a malicious writer.
- `release-hold`, `main`, `deploy` and the pull request can change in the moment between the
  last read and the write. Only the draft branch itself is protected against that.
- GitHub cannot make a validation request conditional. A run that a person starts between the
  last read and the request, or that is not listed yet, is not noticed: the same commit can then
  be validated twice, or the new request can displace a waiting run. `main` can also move in
  that moment. The returned run then has another base, so `dispatch` stops, but the run exists.
- Run titles prevent duplicates; they are not evidence. Only the report of a run says which
  commit it validated.
- `publish` and `dispatch` read at most 10 pages of 100 validation runs. They stop if there are
  more, or if the pages are not complete and consistent, because an active or matching run could
  be missing from the list.
- The candidate is not evaluated before validation, and nothing reports the result back.

## Local rehearsal of a past release

The network part cannot be simulated in production: sources, clock and branches are always the
real ones. Two things run locally and write nothing to GitHub.

The whole route, including a real temporary bare remote, with the GitHub API, nixos.org and Nix
replaced:

```bash
python3 -B -m unittest discover -s tests/release -p test_draft.py
```

The real preparation from a historical commit of the previous line. Use the commands in
[Running it](release-rehearsal.md#running-it) with that commit. For example, this is the parent
of the move to 26.11, so it still has the old pins:

```bash
commit=740010914aae582b69551d89471063d7aa0e3097
```

This needs network access and `nix`, and works only while that line is exactly one release
behind the newest. The decision is `stale` with `refs-moved`, so it can never lead to a draft,
but `preparation`, `target` and the two files show what the workflow would have proposed.
