# Next: after the web pages, part 1

Updated 2026-12-25 by member 2. The 12 faults of the review are fixed, each with a test that failed first, and the tests that were missing are written. The rules are in `docs/contracts/m6-web.md`.

## Member 2: pull requests on the server

The contract is `docs/contracts/m6.md`, agreed on 2026-12-25. Start from an up-to-date `main`, on a new branch. `storage.folder` and `find_access` exist already.

## Member 1

- Learning note 13, the grills, and the pages for pull requests.
- **For new pages:** a name from a repo gets the class `name` (its spaces stay visible), and a page that lists things has a limit and says how much it leaves out.

## Known limits

- Nobody has done a free security test of the pages. The rules are tested, but before this server is ever reachable from outside, it needs one.
- In a folder with thousands of files, "last changed by" stays empty for files that didn't change lately: the search stops after 1,000,000 entries (`MAX_READ`).
