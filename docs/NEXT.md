# Next: after the web pages, part 1

Updated 2026-12-25 by member 2. The 12 faults of the review are fixed, each with a test that failed first, and the tests that were missing are written. The rules are in `docs/contracts/m6-web.md`.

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
| 5 | Open, list, show, comment, review, close | every role; approvals going stale |
| 6 | Merge and `settle` | a stop after each step of section 6, then a restart |
| 7 | The protection of `main`, and the message in `tgit` | pushes, forced pushes, admins |
| 8 | Many people at once | races between merges, pushes, closes and the protection |
| 9 | Stories A, B and C | `test_story_pulls.py` |

**For member 1 to look at:** `compare` also answers `impossible` when the files that both sides changed have more than 4,000 changed lines together (`MAX_CHANGED`). The contract limits only their size, but a file of 28 kB with many repeated lines kept a merge busy for 39 seconds.

**Watch out**
- Refusing such a file still takes some seconds, so step 5 should remember the answers of `compare`.
- `recording` must commit what `settle` repaired **before** the push moves `main`. In one transaction with the log row, a failed commit after a forced push would hide a merge that did happen.
- Tests that call `storage.push` themselves change with it, because `record` gets the current commit.

## Member 1

- Learning note 13, the grills, and the pages for pull requests.
- **For new pages:** a name from a repo gets the class `name` (its spaces stay visible), and a page that lists things has a limit and says how much it leaves out.

## Known limits

- Nobody has done a free security test of the pages. The rules are tested, but before this server is ever reachable from outside, it needs one.
- In a folder with thousands of files, "last changed by" stays empty for files that didn't change lately: the search stops after 1,000,000 entries (`MAX_READ`).
