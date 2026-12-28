# 14: The workflow engine and its queue

## My prediction
Said on 2026-12-28, before we showed anything. Here is how each part went:

- **"Only one at a time", with Redis as the queue.** Half right. One runner takes each job, but many jobs run at once. We chose PostgreSQL, not Redis, because a job and its check can then be saved in one transaction.
- **A runner that dies halfway could resume from its logs.** Wrong. The logs only show what was printed. The job starts again in a fresh container.
- **The queue decides the order.** Half right. The queue only picks among jobs that are ready. `needs` decides which jobs are ready.
- **Virus blockers against bad code.** Wrong idea, right worry. A harmful script looks like any other script. So we limit what a job can reach, not what it contains.
- **Change the key often.** Good instinct. Every hand-out of a job gets its own key.
- **The server checks the machine every minute, or guesses how long a job needs.** Half right. The runner sends regular signs of life. Nobody can know how long a job takes, so there is a maximum instead.
- **An old runner that comes back is noticed "because we check every 10 seconds".** Half right. The silence is noticed that way. Its late answer is refused because its key is old.
- The user then found eight of the eleven problems listed in ADR-018.

## What we observed
On Docker 28.4, we tried these:

| Test | Result |
|---|---|
| Copy files into a container before it starts | works (`docker cp -a -`) |
| Container with no network | no name and no address can be reached |
| A step over the memory limit | exit code 137, `OOMKilled` set |
| Processes with a limit of 64 | the 62nd fails |
| `docker rm -f` on a running container | the running step ends in under a second |
| Image that is not on the computer, with `--pull never` | refused at once |

In the demo, bob's branch had `number > 0` where it should be `number < 0`:

| Step | `ci / test` | `ci / report` | Merge |
|---|---|---|---|
| bob's first push | failure | skipped (counts as failed) | blocked, even with an approval |
| after the fix | success | success | allowed; the old approval no longer counted |
| after the merge | | | `main` got its own run |

## How it really works
**The plain rule:** the database is the only queue, and a job's key says who may report on it.

- **Engine:** a thread of the server. Every second it makes runs from events, looks at branches, starts schedules and notices silent runners.
- **Runner:** a separate program. It knows only the server's address and its token. It never touches the database.
- **Take:** the runner asks for a job. The server hands out the oldest ready job and gives it a new key. Runners asking at the same time get different jobs, and nobody waits.
- **Heartbeat:** the runner sends a signal every few seconds. The server adds the time since the last signal to the job's running time, but never more than 15 seconds at once. So a computer that slept does not use up the 10 minutes.
- **Finish:** the runner sends its result with its key. The server saves the job state and its check in one transaction.
- **Key:** a new random key for each hand-out. The server keeps only its hash. An old key gets a `409 stop` answer.

```
job   waiting --> queued --> running --> success / failure / cancelled
                    ^           |
                    |  60 s of silence, try < 3
                    +-----------+
                                |  try 3 silent: failure "went silent 3 times"
```

## Key data structure & algorithm
- **`jobs` table:** one row per job. Its state, `tries`, `key_hash`, `alive` (last sign of life) and `used` (running time).
- **`take`:** `SELECT ... FOR UPDATE SKIP LOCKED`, the oldest `queued` job, only from the 20 oldest unfinished runs of its repo. Locked rows are skipped, so takers never wait for each other.
- **`_end` (the one way a job ends):** lock the run first, then set the job's state and its check. Then:
  1. Jobs that need a failed job become `skipped`, and this repeats until nothing changes.
  2. Waiting jobs whose needs all succeeded become `queued`.
  3. A run with no unfinished job gets `ended`.
- **Why lock the run first:** two jobs that finish together would each see the other as unfinished. The third job would wait forever. The run lock makes the second finisher see the first one's result.
- **Invariant:** a job is with at most one runner. A late answer with an old key is `Lost`, and changes nothing.
- **Invariant:** a finished job or run never changes again.

## Gotchas
- A skipped job counts as failed. Otherwise a check could be avoided by making an earlier job fail.
- The engine lives inside the server. No server means no new runs; the events wait in the table.
- A job can run twice. Only one result counts. Tests may tolerate that; see the open questions.
- Checks belong to the head of the branch, not to a test merge with `main` (ADR-018, choice 6).
- Running time is 10 minutes. The runner gives up at 10; the server fails the job at 11, for a runner that does not stop.
- The runner works only with images on its own list, and only if they are already on the computer.

## Open questions
For the M7 grill:
1. What should a pull request show if there is a typo in `ci.yml`?
2. Why may a deploy not simply run twice, as a test may?
3. Two green branches can be broken together. How, and what closes that gap?
