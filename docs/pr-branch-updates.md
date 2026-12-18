<!-- SPDX-License-Identifier: Apache-2.0 -->
# Who updates a PR branch, and when

PRs into `dev` merge directly, by squash, once the required checks pass. There
is no merge queue. This page says when a PR branch needs `dev` merged into it,
and who does that, so two people do not update the same branch at the same
time.

## The rules

1. **Update a PR branch from `dev` only when it has a conflict.** A branch
   that is only behind `dev` does not need updating. Leave it.
2. **The PR's author updates the branch.** That covers merging `dev` in and
   resolving the conflicts.
3. **Anyone else who pushes to a PR branch says so first.** Post a comment on
   the PR ("pushing a review fix"), push, then post "done". The author does not
   push to the branch between those two comments.
4. **Never force-push a PR branch someone else may have touched.** If a normal
   push is rejected, someone else pushed first. Fetch, merge their commits,
   and push again.

## Why

- `dev` does not require a branch to be up to date before it merges
  (`required_status_checks.strict` is `false`), so a branch that is behind but
  has no conflict can be merged as it is.
- Every push to a PR branch restarts its CI. An update that was not needed
  costs a full CI run, and it can collide with someone else's push.
- On 2026-10-09 #1431 and #1433 were each updated from `dev` by two people
  independently, and #1428 had `dev` merged into it twice in half an hour
  (tan-cli#1459). On #1433 the two merges were pushed a minute apart, and
  joining them took a third merge commit. Nothing was lost, because nobody
  force-pushed, but the work was done twice.

## In practice

1. Check whether the branch actually conflicts:

   ```sh
   gh pr view <N> --repo alplabai/tan-cli --json mergeable,mergeStateStatus
   ```

   `CONFLICTING` / `DIRTY` means it needs an update. Any other state does not
   call for one.

2. If you are not the author and the update cannot wait, comment on the PR
   before you start, and again when you have pushed.
3. While a planner re-sync PR is open, `docs/planner-resync.md` decides the
   merge order for planner PRs; these rules still decide who updates a branch.

## When a macOS check passes without testing everything

A macOS job can be cancelled before any runner takes it. Normally that means
GitHub had no free macOS runner, but a run that someone cancels while the job is
still queued looks the same. On a PR such a job does not block the merge:
`python -- pytest across python/ (macos-latest)` and
`clean host (freeze): all legs` still pass, with a warning and a step summary
that name the macOS jobs that were **not tested**. A macOS job that ran and
failed, or was cancelled after it started, still fails the check.

This applies to every PR, including release PRs into `main`, and to merge-queue
runs if the queue is ever turned back on. Pushes to `main`, release tags and
runs that alp-sdk dispatches get no such waiver.

If your change could behave differently on macOS, read that warning before you
merge, and run the missing jobs again:

```sh
gh run rerun <run-id> --repo alplabai/tan-cli --failed
```

## After you merge: watch `dev`

**Two PRs that each pass can break `dev` together.** A PR's checks run against
`dev` as it was when they started. If another PR merges after that, nothing
tests the two together before yours merges.

The main test suite does not run on a push to `dev` either, so a break does not
show up on the merge commit. Look for it in these places:

- **The next PR.** Its checks run on that PR merged into the current `dev`. If
  a PR fails on something it did not touch, suspect `dev` first.
- **Your own checkout.** If a PR that touches the same area merged while your
  checks were running, test `dev` right after you merge:

  ```sh
  git fetch origin dev && git switch --detach origin/dev
  cd python && python -m pytest tests -q
  ```

If `dev` is broken, fix or revert it before merging anything else.
