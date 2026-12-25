# Next: finish the web pages (branch `m6-pages`)

For member 2 and their Claude Code. Member 1 can't continue until 28 December and hands this branch over. Written 2026-12-25.

**Paste this into Claude Code, opened in the project folder:**

```text
Finish the TinyForge web pages on the branch m6-pages. Member 1 handed this branch over to us.
1. git fetch, switch to m6-pages, pull. Start Docker and run: docker compose up -d --wait
   Install again, there is a new package: .\.venv\Scripts\python -m pip install -e ".[dev,server]"
2. Read docs/NEXT.md completely, then docs/contracts/m6-web.md and ADR-017 in docs/DECISIONS.md.
3. Make a short plan for the list in docs/NEXT.md and wait for my "go".
4. For each point: first a test that fails, then the smallest fix. Commit after each group.
5. Push to m6-pages and wait until all tests on GitHub are green. Then tell me to merge the
   pull request. Don't merge it yourself.
No Claude lines in commits or pull requests.
```

## Where it stands

- **Working:** sign in, sign up, home, people, files, one file, history with branch lines, one commit. Look: cyberpunk, approved by member 1. Please keep it.
- **Tested:** the whole suite was green on GitHub at `0a9a483`. Later commits changed only rules, some CSS, a help text and notes.
- **Compared with real Git:** 120 random histories, 6,766 commits: "last changed by", history lines and diffs had no difference. So don't rewrite these algorithms.
- **A review then found the faults below.** The new rules are already in `docs/contracts/m6-web.md`. **No fix and no new test has been written yet.**

## Faults to fix, in this order

Line numbers are those of commit `2f3de89`. All files are in `src/forge/`.

**A. Reading (`web_read.py`)**

| # | Fault | Where | Should be |
|---|---|---|---|
| 1 | "Last changed by" keeps every version of a folder in memory: 10,000 files with 300 commits took 24 s and 898 MiB | `last_changes`, 102 to 170 (`trees`, `commits`) | keep only trees that are still needed (a small bounded cache), and stop after `MAX_READ` entries. Names not settled by then are left out, never guessed |
| 2 | If only `trunk` was pushed, `/ada/repo` and its history are "not found" | `find`, 47 to 57 | fall back to the first branch by name |
| 3 | A commit with very many files opens them all | `changes`, 306 to 352 | after `MAX_LISTED = 1000` files: list them, don't open them |

**B. Repo pages (`web_repo.py`, `templates/`, `static/style.css`)**

| # | Fault | Where | Should be |
|---|---|---|---|
| 4 | With more than 12 lanes, dots and lines lie outside the picture | `history` 207, `graph` 239 to 260 | lanes from the 12th on share the 12th; no path twice |
| 5 | A folder with 100,000 files makes a page of 55 MB; a file with 500,000 lines one of 62 MB | `rows_of` 157, `one_file` 172 | `MAX_ENTRIES` and `MAX_LINES`, with a line that says how much is left out. Ask `last_changes` only for the entries shown |
| 6 | The totals of a commit leave out files that aren't shown, without saying so | 280, `commit.html` | "not counting N files that are not shown" |
| 7 | The text of some commits repeats the title | `body_of`, 104 | take the same paragraph as `subject` in `tgit/history.py` |
| 8 | `skip=1000000000` is "not found" | 195 | 1 to 18 digits; past the end is a page without rows |
| 9 | Spaces at the start or end of file names, and double ones, can't be seen | `folder.html`, `file.html`, `commit.html` | `white-space: pre-wrap` for names |

**C. Accounts (`web.py`)**

| # | Fault | Where | Should be |
|---|---|---|---|
| 10 | Adding an unknown person takes a second database connection while holding the first. Several at once can block each other | `change_role`, 312 to 316 | build the page after the `with` block |
| 11 | `GET /new/repo` is 303 or 404 | routes, 357 | 405 for everybody |
| 12 | The address after sign-in may hold U+0080 to U+009F | `local_path`, 71 | refuse them |

## Tests that are missing

**One test must change:** `tests/test_web_read.py`, about line 253, expects "missing" when HEAD's branch doesn't exist. The new rule (fault 2) says: the first branch by name. Only a repo without any branch is `Missing`.

| For | Put it in | Helper that fits |
|---|---|---|
| 1, 2, 3 | `test_web_read.py` | patch the limits small; `tracemalloc` for the memory |
| 4 to 9 | `test_web_pages.py` | patch `MAX_ENTRIES` and the others; 13 or more branches for the lanes |
| 10 | `test_web_account.py`, people | `small_pool` in `forge_fixtures.py` |
| 11, 12 | `test_web_account.py`, wrong methods and the list of bad `next` values | |

**The code is right here, but no test would notice a mistake.** We put mistakes in on purpose and the tests stayed green:
- the committer's time shown instead of the author's (the helper `commit` gives both the same time);
- a hunk header `1,1` where Git prints `1`;
- new line numbers wrong after line 40;
- "Newer commits" always leading to the first page;
- `+` in a file name inside links;
- wrongly drawn history lines (no test reads the SVG of a small branch and merge).

**Also without a test:** the headers on 303 answers and on static 404 and 405; a form sent from another origin by someone who is signed out (403); U+202E must be shown as `\u202e`.

## Then

1. All tests green on GitHub. On Windows at home, run only the `test_web_*` files, side by side.
2. Look at every page in a browser, wide and at 400 px. Start the server with `python -m forge --port 8010`.
3. `docs/PROGRESS.md`: M6 part 1 done, and take the finished points out of this file.
4. The pull request for this branch is open as a draft: mark it as ready. Member 1 or 2 merges it.
5. After that, your own task: pull requests on the server. Bring `m6-pulls` up to date with `main`, add the two points from the comments on that pull request, and set the contract to "agreed". `storage.folder` and `find_access` exist already on `m6-pages`.

**Leave for member 1:** learning note 13, the grills, and the pages for pull requests.

**Known limit:** nobody has done a free security test of the pages. The rules are tested, but before this server is ever reachable from outside, it needs one.
