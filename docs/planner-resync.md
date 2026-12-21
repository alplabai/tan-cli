<!-- SPDX-License-Identifier: Apache-2.0 -->
# Planner re-sync PRs merge first

`python/tan/planner/` mirrors alp-sdk's `scripts/alp_orchestrate/`, and
`python/tests/gates/test_planner_relocation_freshness.py` checks the mirror
by hash. A planner re-sync PR moves the pinned alp-sdk commit, the mirrored
planner files and the gate's hash and audit tables in one change.

## The rule

**While a planner re-sync PR is open, it merges before any other PR that
touches `python/tan/planner/**` or
`python/tests/gates/test_planner_relocation_freshness.py`. Those other PRs
rebase onto `dev` after the re-sync lands.**

A planner re-sync PR is one whose title starts with `chore(planner): re-sync`.
The bot's re-sync PRs and hand-finished ones both use that prefix.

## Why

- A re-sync is checked as a whole against one bound alp-sdk commit: the
  freshness hashes, the hand-port tables, the planner oracle and the parity
  fixtures. Rebasing it onto another planner change means doing that whole
  check again.
- A feature PR that touches the planner usually adds a few lines to a file
  the re-sync also changes. Rebasing those few lines onto the re-sync is the
  smaller job.
- Notes that a feature PR leaves in the freshness gate for "the next
  re-sync" are written against the pin in effect once the open re-sync has
  landed. If the feature PR merges first, those notes point at the wrong
  re-sync.

## In practice

1. Before you merge a PR that touches the paths above, check for an open
   re-sync PR:

   ```sh
   gh pr list --repo alplabai/tan-cli --state open --search 'in:title "chore(planner): re-sync"'
   ```

2. If one is open and is not a bot PR waiting for someone to pick it up,
   hold your PR, say so in a comment on it, and rebase once the re-sync has
   merged.
3. A bot re-sync PR that nobody has picked up does not block other PRs.
   Whoever picks it up re-syncs on top of the `dev` they find.

Who updates a branch that has to rebase after a re-sync is covered in
`docs/pr-branch-updates.md`.

## Re-capturing the planner oracle

A re-sync that moves the pinned alp-sdk commit also re-captures
`python/tests/fixtures/planner_oracle/`. From `python/`:

```sh
python scripts/capture_planner_oracle.py --sdk <alp-sdk checkout> --sdk-ref <full commit>
```

The tool writes the new capture to a sibling of the fixture,
`.planner_oracle.tan-capture-new`, and swaps it in once it is complete. A
locked file is retried for a few seconds. When a run fails, its `On disk:` line
says what is there:

- **The previous or the new capture.** The fixture is that capture as a whole,
  never a mixture.
- **Nothing at the fixture path.** The swap failed half-way and could not be
  undone, or there was no fixture before. The line names the directories that
  hold the captures. If the complete previous one is there, the next run puts it
  back first.
- **"May be incomplete".** That directory has no `PROVENANCE.txt`, which is
  written last and deleted first. Restore the fixture with `git restore`.
- **"Is NOT a capture from this tool".** Another program created something at the
  fixture path during the run. Move it away, then rename the capture you want to
  keep, which the line names, to the fixture path.

A run that was killed prints no such line; run the tool again. It clears up what
it can be sure about and otherwise stops, names the directories and leaves the
choice to you. It also refuses a fixture that contains a symlink or junction,
and a plain file where it needs a directory.

If a sync client (OneDrive on Windows) or another program keeps the fixture
locked, pause it, or capture outside the synced folder with `--out`:

1. Copy the whole committed `planner_oracle/` directory to the scratch
   location first. The synthetic boards are read from the `--out` directory,
   so an empty one gives a capture without them.
2. Run the command above with `--out <scratch>/planner_oracle`.
3. Mirror the result back, so that goldens of deleted boards go too:
   `robocopy <scratch>\planner_oracle tests\fixtures\planner_oracle /MIR` on
   Windows, `rsync -a --delete <scratch>/planner_oracle/ tests/fixtures/planner_oracle/`
   elsewhere.
4. Review `git status` and `git diff` as for any re-capture.
