# Next

Updated 2026-12-31. M0 to M8 are merged into main (pull requests #1 to #10). The pull request rules are in `docs/contracts/m6.md`, the page rules in `docs/contracts/m6-web.md`, deployment in `docs/contracts/m8.md`.

## Member 1: M5b, packfiles

- Contract `docs/contracts/m5b.md`, decision ADR-020. Part 1 is in pull request 11.
- Owed: learning note 13, and the grills for M2 to M8.
- For new pages: a name from a repo gets the class `name` (its spaces stay visible), and a page that lists things has a limit and says how much it leaves out.

## Member 2: M9, the extras

One extra is one pull request: issues, squash merge, webhooks. Then secrets and artifacts, after talking to member 1.

### Issues (built, in review: pull request 12)

**In one sentence:** somebody writes down a bug or a task, others discuss it, and merging a pull request that says `Fixes #12` closes it.

The rules are in `docs/contracts/m9-issues.md`, the reasons in ADR-033.

1. Done: the plan: contract, ADR-033, and the shared notes brought up to date.
2. Done: the tables, one row of numbers for issues and pull requests, and the API.
3. Done: `Fixes #12`: reading it, and closing the issues at the merge, also after a crash.
4. Done: the pages: tab "Issues", the list, one issue, a new one, and `#12` as a link.
5. Done: the story as a test (`tests/test_story_issues.py`), and learning note 16.

**Still free:** clean-up of old tokens and unused objects, trying the server on a Mac.

## Known limits

- Nobody has done a free security test of the pages. The rules are tested, but before this server is ever reachable from outside, it needs one.
- In a folder with thousands of files, "last changed by" stays empty for files that didn't change lately: the search stops after 1,000,000 entries (`MAX_READ`).
- `compare` answers `impossible` when the files both sides changed have more than 4,000 changed lines together (`MAX_CHANGED`). The contract limits only their size, but a 28 kB file with many repeated lines kept a merge busy for 39 seconds.
- The same answers (`impossible`, 413) come when comparing the lines takes more than about 2 seconds of searching (`MAX_WORK`), however few lines have changed.
- A diff with more than 20,000 changed lines (`MAX_DIFF_LINES`) is refused with a 413.
