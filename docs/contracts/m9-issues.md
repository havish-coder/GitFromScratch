# M9 contract: issues

**Status: proposed by member 2 on 2026-12-31.** The reasons are in ADR-033. The rules of `m6.md` (API) and `m6-web.md` section 2 (pages) hold here too, unless this file says otherwise.

**In one sentence:** somebody writes down a bug or a task, others discuss it, and merging a pull request that says `Fixes #12` closes it.

An issue is a note for people. It blocks nothing: a merge conflict isn't an issue, and an open issue stops no merge.

## 1. Words and rules

- An issue is `open` or `closed`. Unlike a pull request it can be opened again, because no branch hangs on it.
- **Issues and pull requests share one row of numbers.** So `#12` means one thing in a repo.
- A pull request **fixes** an issue if its title or text says so (section 4). That is read once, when the pull request is opened.

**What must always hold**
1. A number is given once in a repo, whatever it is for.
2. The issue's state and the note about its change are written in one transaction.
3. A merge and the closing of its issues are one transaction. After a crash, `settle` does both or neither.
4. Nothing here touches a file or a branch.

**Order of locks:** `main`'s branch lock, the source's, then the `repos` row, the pull request's row, and issues by rising id. Whoever changes an issue by hand locks only that issue.

## 2. Tables (`src/forge/schema.sql`, added at the end)

```sql
CREATE TABLE IF NOT EXISTS issues (
    id        bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    repo_id   bigint      NOT NULL REFERENCES repos,
    number    integer     NOT NULL CHECK (number > 0),  -- shared with pulls
    author_id bigint      NOT NULL REFERENCES users,
    title     text        NOT NULL,
    body      text        NOT NULL,
    state     text        NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'closed')),
    opened    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (repo_id, number)
);

-- What was said and done, in order. Rows are only added.
CREATE TABLE IF NOT EXISTS issue_notes (
    id       bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    issue_id bigint      NOT NULL REFERENCES issues,
    user_id  bigint      NOT NULL REFERENCES users,
    kind     text        NOT NULL CHECK (kind IN ('comment', 'close', 'reopen')),
    body     text        NOT NULL DEFAULT '',
    pull_id  bigint      REFERENCES pulls,  -- the merge that closed it, else null
    created  timestamptz NOT NULL DEFAULT now(),
    CHECK (pull_id IS NULL OR kind = 'close'),
    CHECK (kind = 'comment' OR body = '')
);
CREATE INDEX IF NOT EXISTS issue_notes_issue ON issue_notes (issue_id);

-- Which issues a pull request closes when it is merged.
CREATE TABLE IF NOT EXISTS fixes (
    pull_id  bigint NOT NULL REFERENCES pulls,
    issue_id bigint NOT NULL REFERENCES issues,
    PRIMARY KEY (pull_id, issue_id)
);
CREATE INDEX IF NOT EXISTS fixes_issue ON fixes (issue_id);
```

- **Number:** the highest of `issues` and `pulls` in this repo plus one, read while holding the `repos` row, as in `m6.md`. `pulls_db.add_pull` changes to the same rule. The database can't check uniqueness across two tables, so one function gives the number for both, and a test lets many of both arrive at once.
- No existing table changes, and existing pull requests keep their numbers.

## 3. Who may do what

| | read | write | admin |
|---|---|---|---|
| See, open, comment | ✅ | ✅ | ✅ |
| Close, open again | own only | ✅ | ✅ |

A stranger gets 404 for everything.

## 4. `#12` and `Fixes #12`

- **Closing words:** `close`, `closes`, `closed`, `fix`, `fixes`, `fixed`, `resolve`, `resolves`, `resolved`, in any case, then spaces or tabs on the same line, then `#` and a number. Each number needs its own word: `Fixes #3, fixes #4`. A letter, digit or `_` directly before the word or after the number means that it doesn't count.
- They count in the title and text of a pull request, not in comments or commit messages. At most the first 20 different numbers count.
- Only issues that exist in this repo when the pull request is opened are linked. Anything else is just text.
- **At the merge,** every linked issue that is open is closed, by whoever merged. One that is closed already stays as it is. Closing a pull request without merging changes no issue.
- Opening an issue again after the merge is fine: the merge closes it only once.
- **On pages,** `#12` in the text or a comment of an issue or pull request becomes a link if 12 exists in this repo. Titles stay plain text, because they are often links themselves.

## 5. HTTP API

All paths start with `/api/repos/{owner}/{name}`.

| Request | Body | Success |
|---|---|---|
| `POST /issues` | `{"title","body"}` | 201, an issue |
| `GET /issues?state=open&before=51` | | 200 `{"issues": [short...], "more": bool}` |
| `GET /issues/{number}` | | 200, an issue |
| `POST /issues/{number}/comments` | `{"body"}` | 201, the note |
| `POST /issues/{number}/close` | none | 204 |
| `POST /issues/{number}/reopen` | none | 204 |

```json
{
  "number": 12, "title": "Prices with a comma", "body": "...", "author": "ada",
  "state": "closed", "opened": "2026-12-31T12:00:00Z",
  "notes": [
    {"id": 7, "user": "bob", "kind": "comment", "body": "I'll take it", "pull": null, "created": "..."},
    {"id": 9, "user": "ada", "kind": "close", "body": "", "pull": 14, "created": "..."}
  ],
  "more": false,
  "pulls": [{"number": 14, "title": "Story A", "state": "merged"}]
}
```

- The short form has `number`, `title`, `author`, `state` and `opened`. `state` in the list is `open` (default), `closed` or `all`; newest first, 50 at a time.
- `notes` are in order, at most the newest 500. `more` says that older ones were left out.
- `pulls` are those that fix it, newest first, at most 50.
- A pull request gets one more field: `"fixes": [{"number", "title", "state"}]`.
- **Limits** as for pull requests: title 1 to 200 characters on one line, texts 64 KiB. A comment must not be empty: 422.
- **409:** `closed` when closing a closed one, `open` when opening an open one. A number that belongs to a pull request is a 404 here, and the other way round.

## 6. Pages

| Request | Role | Shows or does |
|---|---|---|
| `GET /{owner}/{name}/issues` | read | the list, with Open, Closed and All |
| `GET .../issues/new` | read | the form |
| `POST .../issues/new` | read | 303 to the new one |
| `GET .../issues/{number}` | read | text, notes, the pull requests that fix it, the buttons this person may use |
| `POST .../issues/{number}/comments`, `/close`, `/reopen` | read | 303 back; the functions check who may |

- The tab **Issues** stands between History and Pull requests, for every reader.
- A pull request's page says `Merging this closes #12`, or what it closed. The form for a new one mentions `Fixes #12`.
- Links in texts are made of parts, (text, address or nothing), which the template puts together. So no text of a stranger is ever marked as safe HTML.

## 7. Code

**New files (member 2)**

```python
# src/forge/issues_db.py: the SQL. An open connection in, never a commit.
def next_number(conn, repo_id): ...            # locks the repos row; also for pulls_db.add_pull
def add_issue(conn, repo_id, author_id, title, body): ...
def link(conn, repo_id, pull_id, numbers): ... # the rows of `fixes`, for those that exist
def close_fixed(conn, pull_id, user_id): ...   # called with finish_merge, in its transaction
def fixed_numbers(*texts): ...                 # section 4; pure text

# src/forge/issues.py: the functions of section 5 and their routes. `at` as in m6.md.
def open_issue(*at, title, body): ...
def list_issues(*at, state="open", before=None): ...
def show_issue(*at, number): ...
def add_comment(*at, number, body): ...
def close_issue(*at, number): ...
def reopen_issue(*at, number): ...
def kinds(*at, numbers): ...                  # {12: "issues" or "pulls"}, for the links on pages

# src/forge/web_issues.py: the pages. Templates: issues.html, issue.html, issue_new.html,
# and texts.html, which puts the parts of a text together. `linker` in web_pulls.py makes them.
```

**Changes in other files**

| File | Owner | Change |
|---|---|---|
| `schema.sql` | shared | section 2 |
| `app.py` | member 1 | one line: `issues.add_routes` |
| `web.py`, `repo.html` | member 1 | the routes, the tab |
| `pulls_db.py`, `pulls.py`, `web_pulls.py`, `pull.html`, `pull_new.html` | member 2 | the number, `fixes`, closing at the merge, links in texts |

`storage.py`, `__main__.py` and `src/tgit/` stay as they are.

## 8. Tests

- `test_issue_words.py`: section 4 without a database, with long and hostile texts, whose time must grow only in step with their length.
- `test_issues_db.py`: what the tables refuse; many issues and pull requests at once get different numbers.
- `test_api_issues.py`: every route with every role, every limit, every 409.
- `test_pulls_crash.py`, one more case: a stop between moving `main` and the rows. `settle` then closes the issues, once.
- Races: two closes at once; a close against a merge that fixes the same issue.
- `test_web_issues.py`: every page and role, hostile texts, the links.
- The story: an issue for story A, a pull request with `Fixes #1`, and the merge closes it.

## 9. Left out

Labels, assigning people, editing and deleting texts, milestones, search, notifications, links to other repos, `#12` in commit messages. Workflows can't start from issues. Webhooks for issues come with the webhooks.

**Known gap:** after a crash between moving `main` and saving the rows, the pull request already shows as merged, and its issues still as open until `settle` runs: at the next start, or when `main` is held the next time.
