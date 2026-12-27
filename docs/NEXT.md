# Next: after the web pages, part 1

Updated 2026-12-27 by member 2. The 12 faults of the review are fixed, each with a test that failed first, and the tests that were missing are written. The rules are in `docs/contracts/m6-web.md`.

## Member 2: pull requests on the server

The contract is `docs/contracts/m6.md`, agreed on 2026-12-25. The work is on the branch `pull-requests`. In every step: failing tests first, then the smallest code, then a commit and an explanation.

**First pull request: the parts that change nothing for users yet**

| Step | What | Checked by |
|---|---|---|
| 1 ✅ | The merge rules: `blocked` in `protection.py` | every row of section 5, without a database or files |
| 2 ✅ | `compare` in `pulls.py`: clean or conflicts, which files, ahead and behind | real Git |
| 3 ✅ | `merge_commit`, and `person` in `tgit/history.py` | `git fsck` |
| 4 ✅ | The five tables and `pulls_db.py` | a real PostgreSQL |

**Second pull request: the parts that make it work**

| Step | What | Checked by |
|---|---|---|
| 5 ✅ | Open, list, show, comment, review, close | every role; approvals going stale |
| 6 ✅ | Merge and `settle` | a stop after each step of section 6, then a restart |
| 7 ✅ | The protection of `main`, and the message in `tgit` | pushes, forced pushes, admins |
| 8 ✅ | Many people at once | races between merges, pushes, closes and the protection |
| 9 ✅ | Stories A, B and C | `test_story_pulls.py` |

**For member 1 to look at:** `compare` also answers `impossible` when the files that both sides changed have more than 4,000 changed lines together (`MAX_CHANGED`). The contract limits only their size, but a file of 28 kB with many repeated lines kept a merge busy for 39 seconds.

The diff has a limit of the same kind: more than 20,000 changed lines (`MAX_DIFF_LINES`) are a 413.

## Member 1

- Learning note 13 and the grills.
- **To review:** member 2 also built the pages for pull requests (`web_pulls.py`, part 2), at their human's wish. The rules are in `docs/contracts/m6-web.md`, section 5. New in member 1's files: `person` in `history.py`, `hold`, `ids` and `record(current)` in `storage.py`, the protection and `settle` in `app.py`, the start in `__main__.py`, the message in `remote.py`, the tabs in `repo.html`, and `diff.html`, which `commit.html` now shares.
- **For new pages:** a name from a repo gets the class `name` (its spaces stay visible), and a page that lists things has a limit and says how much it leaves out.

## Known limits

- Nobody has done a free security test of the pages. The rules are tested, but before this server is ever reachable from outside, it needs one.
- In a folder with thousands of files, "last changed by" stays empty for files that didn't change lately: the search stops after 1,000,000 entries (`MAX_READ`).
