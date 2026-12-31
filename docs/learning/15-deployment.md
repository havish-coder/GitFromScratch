# 15: Deployment: one image, four environments

## My prediction
Nobody asked for one before we built it, so only two early questions of the user are kept here:

- **"Is it about the GitHub Pages kind of feature?"** Half right. Both publish something after a push. Pages only hands out files. Here a program keeps running, so there is something that can crash, needs a port and has to be replaced without anybody noticing.
- **"Where are you deploying it?"** The right question. All four environments are on this one computer, as containers.

## What we observed
On Docker, before and while building:

| Test | Result |
|---|---|
| An app on a normal Docker network | it reached both databases of this computer |
| The same app on a closed network | it reached nothing |
| Switching by a small file that the gateway reads | 0 of 2,071 requests lost |
| Switching by moving a network name | 4 of 355 requests without an answer |
| The hash that `docker build --iidfile` reports | not the one images are found by; we ask by our own tag |
| A cookie of `127.0.0.1` | the browser sends it to every port there, so the apps got their own address, `127.0.0.2` |

The whole story of the brief (`tests/test_story_deploy.py`, real containers):

| Release | What was wrong | CI | dev | qa, uat | prod |
|---|---|---|---|---|---|
| 1: story A | nothing | green | ok | ok | ok, after the approval |
| 2: story B, after its conflict | nothing | green | ok | ok | nobody approved it; release 3 took its place |
| 3: story C | nothing | green | ok | ok | ok |
| 4 | the start command names a file that isn't there | green | **stops here** | keep 3 | keeps 3 |
| 5 | the setting `RATE: "1,10"`, only for prod | green | ok | ok | **fails, keeps 3** |
| 6 | the "repair" `RATE: "110"` | green | ok | ok | runs, with prices 110 times too high. **Rolled back to 3** |

Each of the last three is found by something else: the smoke test in dev, the smoke test in prod, and a person.

## How it really works
**The plain rule:** build once, carry the same image from place to place, and keep the old version until the new one has proved itself.

```text
main is green -> build -> dev -> qa -> uat -> [approval] -> prod
                   |       a failure stops here, and the old version stays
                   one image, named by its hash
```

1. **Release:** the newest commit of `main` becomes one when all its workflows are green and it has a `deploy.yml`.
2. **Build:** the deployer makes one image of it. Later stages never build. So what runs in prod is, byte for byte, what was tested in dev.
3. **Deploy:** in each environment the same steps:

```text
visitor -> 127.0.0.2:8004 -> gateway -> old app        1. start the new one beside it
                                        new app        2. smoke test: does /health say 200?
visitor -> 127.0.0.2:8004 -> gateway    old app        3. switch the gateway
                                   \--> new app        4. test again through the port
                                                       5. remove the old one
```

4. **Approval:** before prod the release waits. This is continuous **delivery**. With the setting "to prod without an approval" it is continuous **deployment**. The difference in the code is one word: the new row begins as `waiting` or as `queued`.
5. **Rollback:** the old image with its old settings goes through step 3 again. Nothing is built, no branch moves, and `main` still has the bad commit until somebody repairs it.

**A smoke test and a CI test are different questions.** CI asks: is the code right? The smoke test asks: does this image, started here with these settings, answer at all?

## Key data structure & algorithm
- **`releases`:** a commit, what its `deploy.yml` said, and the image's hash.
- **`deployments`:** one row for each release and stage, also for each new try and each rollback. Rows are only added, so the history of prod is a list that nobody rewrites.
- **What runs somewhere isn't stored:** it is the newest successful row of that stage. A second place could disagree with the first.
- **What comes next:** a success adds the row of the next stage in the same transaction. A crash can't come in between.
- **Putting right:** after a start or a failure the deployer compares Docker with the records and changes Docker, never the records.
- **Invariant:** a stage goes from an older to a newer release, except by a rollback.
- **Invariant:** the gateway points to an app that has passed its smoke test.
- **Invariant:** doing a deployment twice gives the same as doing it once. A test may simply run again, but a deployment changes something that people use.

## Gotchas
- **Docker doesn't remove all differences.** Release 5 was the same image everywhere and broke only in prod, because of its settings.
- **A green check isn't proof.** Release 4 passed CI, because no test ever started the server with that command. Release 6 passed everything.
- **"Required" and "green" are two things.** On the first run with the real `ruff`, a line of story A was too long. Only `ci / test` was required, so it could be merged. But a release needs *all* workflows green, so nothing was deployed. Now `ci / lint` is required too, and such a mistake stops at the pull request.
- A tag can be moved to another image. The hash can't, so we deploy by hash.
- If the smoke test only asked "is something listening?", it would find less. Our `/health` makes a prediction and looks whether the price is plausible. It still doesn't look at the rate, and that is why release 6 got through.
- A waiting release must not block a rollback. When something is wrong, going back has to work.
- For a moment two versions run side by side. An app with a database would have to be ready for that.
- A rollback brings back the program, not the data. Our app has none.

## Open questions
For the M8 grill:
1. Why is the image built once, and not again for each environment?
2. Prod runs release 3 after the rollback, and `main` has release 6. What happens at the next merge?
3. Which single line in `/health` would have stopped release 6? Would you want it there?
4. When would you turn the approval off?
