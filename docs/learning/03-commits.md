# 03 — Commits

## My prediction
Not given: I asked to finish M1 without stopping.

## What we observed
Real Git, in a scratch repo:

- A commit is plain text. It has a `tree` line, zero or more `parent` lines, an `author` line, a `committer` line, a blank line, and then the message.
- The same input gives the same hash: `c85fe636158aa6388393452370785e44b0f6f668`.
- The same input one second later gives `30ccf22abb75d8d573df130104b60530b124cba9`. The time is part of the hash.
- Changing both author and committer to Bob gives `83452f160ddc90c15de6f85f2fb22cdfdf39eeaa`.
- `-m` adds one final newline to the message.
- If the same parent is given twice, it is recorded once.

## How it really works
A commit points to one root tree. It also points to its parent commits, and it records who wrote it and when.

Parent links form a DAG (a directed acyclic graph), not a list:

- The first commit has 0 parents.
- A normal commit has 1 parent.
- A merge commit has 2 parents.

The commit's hash covers its tree hash and its parent hashes. So it covers all the history behind it. If you change an old commit, its hash changes. Every commit after it changes too.

Building one commit costs the same, however long the history is. You only name the tree and the parents. You do not walk the history.

`commit_content` in `src/tgit/objects.py` builds the text. The author and committer come from the `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME` and `GIT_COMMITTER_EMAIL` variables. The dates come from `GIT_AUTHOR_DATE` and `GIT_COMMITTER_DATE`, or from the clock if those are not set.

## Key data structure & algorithm
- **Data structure:** a node with one tree name, a list of parent names, two identity lines, and a message. Stored like any other object, with type `commit`.
- **Algorithm:** write the text lines in fixed order, add a blank line, then the message. Ensure the message ends in one newline unless it is empty. Hash and store it, the same as any object.
- **Invariant:** the name covers the tree and the parents. So history cannot change without changing the name.

Diagram: a branch and a merge.

```
    A --- B --- C --------- M   (main; M is the merge commit)
           \               /
            D ----------- E     (feature branch)

Parents:  M -> [C, E]    C -> [B]    E -> [D]    D -> [B]    B -> [A]    A -> []
```

## Gotchas
- **Identity text:** Git tidies the name and email before hashing. It trims spaces and some punctuation at the ends. If tgit copies the raw value, the hash differs. Our verifier caught tgit doing this.
- **Negative timezone:** a zone such as `-0330` is easy to format wrongly. Splitting a negative number with `divmod` gives the wrong hours and minutes. `format_offset` in `src/tgit/objects.py` splits the absolute value first.
- **Odd dates:** Git quietly rewrites some dates before hashing: it drops leading zeros, turns `-0000` into `+0000`, and swaps `-0001` or `+2500` for the computer's own timezone. tgit refuses these, so it never gives a different hash without saying so.

## Open questions
To fill in at the M1 grill.
