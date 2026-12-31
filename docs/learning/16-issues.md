# 16: Issues, and the merge that closes them

## My prediction
Nobody asked for one before we built it. The brief lists one misconception that belongs here: **"A conflict creates an issue."** It doesn't. A conflict is a state of two branches. An issue is a note that a person writes.

## What we observed
The life of one issue, with the real `tgit` and a real server (`tests/test_story_issues.py`):

| What happens | Issue 1 |
|---|---|
| cyd, who can only read, reports a bug | open |
| a pull request that says `see #1` is merged | still open: named, not fixed |
| bob's pull request says `Fixes #1`, and conflicts | still open, and no new issue appears |
| bob repairs the conflict and merges | closed by bob, with #3 |
| the bug comes back, cyd opens it again | open |
| a second pull request says `fixes #1`, ada merges it | closed by ada, with #4 |

And what our tests found when we broke the code on purpose:

| Taken away | What went wrong |
|---|---|
| the lock on the repo's row | an issue and a pull request wanted the same number |
| the lock on the issue | one issue was closed twice |
| "only open ones" at the merge | an issue that was closed already got a second closing |

## How it really works
**The plain rule:** an issue is a few rows in the database. The only hard part is the moment where it meets a merge.

1. **One row of numbers.** Issues and pull requests count together, so `#12` means one thing. The server locks the repo's row, takes the highest number of both tables, and adds one. Whoever comes at the same moment waits.
2. **`Fixes #12` is read once,** when the pull request is opened, and saved as a link. From then on nobody reads the text again. So the page can say what a merge will close before anybody clicks.
3. **The merge closes the issue.** `main` is a file and the issue is a row, and the two can't change in one step. The merge of M6 already had an answer to that, and issues only join in:

```text
1. save the plan        database   pull request: open, planned commit
2. move main            file       <- from here on the merge has happened
3. finish               database   pull request: merged  )
                                   issue 12:     closed  )  one transaction
```

A crash before 2: nothing happened, the plan is thrown away. A crash after 2: the next start sees the planned commit in `main` and does step 3. Both rows change, or neither.

**A link in a text:** the server cuts `see #12.` into the parts `see `, `#12` with an address, and `.`. The template puts them together and escapes each one. If the server made the HTML itself and called it safe, one forgotten `<` would let a stranger put a script on the page.

## Key data structure & algorithm
- **`issues`:** number, title, text, author, and `open` or `closed`.
- **`issue_notes`:** what was said and done, in order. Rows are only added. So an issue that was closed, opened and closed again keeps all of it.
- **`fixes`:** pairs of a pull request and an issue. Many to many: one pull request can fix several, and several can fix the same one.
- **Cost:** reading a text takes one pass over it. The database is asked once for all the numbers on a page, not once for each.
- **Invariant:** a number is given once in a repo, whatever it is for.
- **Invariant:** the state and the note about its change are written together.
- **Invariant:** "merged" and "closed by the merge" are saved together.

## Gotchas
- **The database can't check the first invariant.** `UNIQUE` works within one table, and here are two. Only the lock keeps it, so one function gives out all numbers.
- After waiting for a lock you have to look again. The issue you wanted to close may be closed by now.
- `prefixes #1` contains `fixes #1`, and `fixes #1a` isn't issue 1. The sides of a match count too.
- `Fixes #12` in a commit message does nothing here, other than on GitHub.
- Closing a pull request without merging changes no issue.
- After a crash, the pull request already shows as merged and the issue still as open, until step 3 is done. The branch is asked at every look, the issue isn't.
- An issue can be opened again, a pull request can't. A bug can come back, but the branches of a merged pull request have moved on.

## Open questions
For the M9 grill:
1. Why is the link saved when the pull request is opened, and not looked for at the merge?
2. The server dies between moving `main` and closing the issue. Who closes it, when, and in whose name?
3. Two people report a bug and open a pull request at the same moment. What stops both from getting number 7?
4. In the brief's story B there is a conflict. Which issue does it create?
