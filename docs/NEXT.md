# Next

Updated 2026-12-30. M6 and M7 are merged into main (pull requests #1 to #8). The pull request rules are in `docs/contracts/m6.md`, the page rules in `docs/contracts/m6-web.md`.

## Member 1: M7, the workflow engine (built and merged)

- Contract `docs/contracts/m7.md`, decisions ADR-018 and ADR-019.
- Owed: learning note 13, and the grills for M2 to M6.
- For new pages: a name from a repo gets the class `name` (its spaces stay visible), and a page that lists things has a limit and says how much it leaves out.

## Member 2: M8, deployment (built, pull request to come)

**In one sentence:** after a merge, the tested commit of `main` becomes one image, and that same image goes through dev, qa and uat to prod, with an approval before prod and a way back.

```text
main is green -> build image -> dev -> qa -> uat -> [approval] -> prod
                                 a failed smoke test stops here, and the old version stays
```

The rules are in `docs/contracts/m8.md`, the reasons in ADR-006 and ADR-032.

### Steps

1. Done: the Linux job on GitHub for the Docker tests of M7, which member 1 left to us.
2. Done: contract `docs/contracts/m8.md`, ADR-006 and ADR-032. Reviewed by member 1 on 2026-12-30, and changed after it (section 11).
3. Done: reading `deploy.yml`, and the tables: releases, environments, deployments.
4. Done: the rules: green commit to release, the order of the environments, approval, rollback, a newer release replacing one that waits.
5. Done: the routes for the deployer, and its token.
6. Done: the deployer: build, start, smoke test, switch, back again, clean up old images.
7. Done: the demo: `examples/prices` gets `/predict` and `/health`, with the standard library only.
8. Done: the pages: tab "Deployments" with what runs where, Approve, Reject, Roll back, Try again, and the logs.
9. Done: the whole story of the brief as a test (`tests/test_story_deploy.py`), with two broken versions, one that is wrong and passes, and the rollback. Learning note 15.

One pull request for steps 3 to 9, once all of it is done.

**Still free:** M5b (packfiles and deltas), clean-up of old tokens and unused objects, the server on Linux and Mac.

## Known limits

- Nobody has done a free security test of the pages. The rules are tested, but before this server is ever reachable from outside, it needs one.
- In a folder with thousands of files, "last changed by" stays empty for files that didn't change lately: the search stops after 1,000,000 entries (`MAX_READ`).
- `compare` answers `impossible` when the files both sides changed have more than 4,000 changed lines together (`MAX_CHANGED`). The contract limits only their size, but a 28 kB file with many repeated lines kept a merge busy for 39 seconds.
- The same answers (`impossible`, 413) come when comparing the lines takes more than about 2 seconds of searching (`MAX_WORK`), however few lines have changed.
- A diff with more than 20,000 changed lines (`MAX_DIFF_LINES`) is refused with a 413.
