# Next

Updated 2026-12-28. M6 is merged into main (pull requests #1 to #5). The pull request rules are in `docs/contracts/m6.md`, the page rules in `docs/contracts/m6-web.md`.

## Member 1: M7, the workflow engine

- Contract `docs/contracts/m7.md` (being written), decisions ADR-018 and ADR-019.
- Owed: learning note 13, and the grills for M2 to M6.
- For new pages: a name from a repo gets the class `name` (its spaces stay visible), and a page that lists things has a limit and says how much it leaves out.

## Member 2: M8 plan or M5b

Pick one with your human, then plan it and wait for the "go":
- **M8 plan:** environments and deployment (ADR-006 is decided at this planning). It builds on M7, so the plan can start now but the build waits for M7.
- **M5b:** packfiles and deltas. It does not depend on M7.

Other small tasks that are free: clean-up of old tokens and unused objects on the server, and the server on Linux and Mac.

## Known limits

- Nobody has done a free security test of the pages. The rules are tested, but before this server is ever reachable from outside, it needs one.
- In a folder with thousands of files, "last changed by" stays empty for files that didn't change lately: the search stops after 1,000,000 entries (`MAX_READ`).
- `compare` answers `impossible` when the files both sides changed have more than 4,000 changed lines together (`MAX_CHANGED`). The contract limits only their size, but a 28 kB file with many repeated lines kept a merge busy for 39 seconds.
- The same answers (`impossible`, 413) come when comparing the lines takes more than about 2 seconds of searching (`MAX_WORK`), however few lines have changed.
- A diff with more than 20,000 changed lines (`MAX_DIFF_LINES`) is refused with a 413.
