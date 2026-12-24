# 12: Server, database and login

## My prediction
(not asked yet)

## What we observed
This computer's port 8000 is used by another project, so start our server with:

```
python -m forge --port 8010
```

After Ada's first push:

```
<data>/repos/1/HEAD
<data>/repos/1/objects/..        (3 loose objects)
<data>/repos/1/refs/heads/main
```

Real `git --git-dir=<data>/repos/1 log --oneline` showed the commit, and `git fsck --full` printed nothing.

Ada and Bob signed up with the same password. Their stored hashes differ:

```
ada  scrypt$32768$8$3$553042ea...$72e42a70...
bob  scrypt$32768$8$3$bcb908b5...$18c4a823...
```

## How it really works
**The plain rule:** files hold the code and branches. PostgreSQL holds people and permissions.

| Where | What | Why |
|---|---|---|
| Files `<data>/repos/<id>` | objects, branches | real Git can check them, and `tgit` code works on them unchanged |
| PostgreSQL | users, tokens, repos, roles, push log | unique names, transactions |

**Order of a push:**

```
objects stored -> branch lock + compare -> [ role check, INSERT log row
                                             move branch
                                           ] commit row
```

**Rollback:** we made the move fail (a `HEAD.lock` was in the way). The row was already inserted, but another database session did not see it. It was rolled back and the branch stayed. The next successful push skipped an id: a sequence number is not given back.

If only the commit fails **after** the move, the branch counts and the server logs the lost row (by code only, not run).

**Login:**
- **Password:** `scrypt` with a random 16-byte salt. Slow and memory-hungry on purpose (32 MiB, N=2^15, r=8, p=3), at most 4 at once. In our runs it was about 40,000 to 190,000 times slower than one SHA-256.
- **Token:** 32 random bytes, valid 30 days. Only its SHA-256 is stored, so a copy of the table logs nobody in.
- **Why the difference** (the code says scrypt is slow on purpose; the token part is reasoning, not tested): a person picks a password, so it can be guessed and each guess must cost a lot. A token can't be guessed and is checked on every request, so it must be cheap.

**Status codes:**

| Code | Meaning | Seen when |
|---|---|---|
| 401 | who are you? | no or wrong token; wrong password or unknown name (same answer) |
| 403 | you may see it, but not do this | Bob has `read` and pushes |
| 404 | no such repo, or not yours to see | Bob without a role; a missing repo (same answer) |
| 409 | your request no longer fits the state | user name taken, stale `old`, changing the owner's role |

- Bob's role removed: his next request got 404.
- Ada logged out: that token then got 401.

## Key data structure & algorithm
- **Structure:** tables `users`, `tokens`, `repos`, `collaborators`, `pushes`; one bare-style folder per repo, named by its database id.
- **Algorithm:** the push is one transaction around the branch move. Checking a token costs one SHA-256 and a lookup. Checking a password costs one scrypt.
- **Invariant:** a log row is committed only if the branch moved. The reverse can fail: a moved branch may lose its row.
- **Unique names:** `INSERT ... ON CONFLICT DO NOTHING RETURNING`, so asking and taking are one step.

## Gotchas
- Two stores can disagree (the lost log row). The branch is the truth.
- The token is checked before the body is read, so broken JSON without a token is 401, not 422.
- The role is checked twice: again just before the move, because the body may have taken long (by code).
- No database connection is held while a body is being received (by code).
- One server per data folder: it holds a lock on `<data>/server.lock` (by code; a second server was not started).

## Open questions
- Why are objects not stored in PostgreSQL?
- Why is the log row written before the branch moves, and committed after?
- Which failure can still leave the two stores disagreeing?
- Why are passwords and tokens hashed differently?
- Why does a repo you may not see answer 404 and not 403?
- Ada removes Bob while he is logged in. When does it take effect, and why?
