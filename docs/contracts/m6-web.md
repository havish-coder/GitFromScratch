# M6 contract: the web pages

What the people and agents who build the pages work against. The reasons are in ADR-017. Sections 1 to 4 are part 1; section 5 is part 2, the pull request pages. The look is the approved cyberpunk design.

**Invariant:** a page never shows more than the API would tell the same person, and nothing that comes from a repo is ever treated as HTML.

## 1. `src/forge/web_read.py`: reading a repo

Files only: no HTTP, no database, no HTML. Names, paths and texts from the repo are **bytes**. Hashes, branch names, `kind`, `status` and `note` are `str`. `repo` is the folder of a bare repo.

```python
MAX_FILE = 1024 * 1024        # a larger file isn't shown            (all read at call time)
LOOK_BACK = 1000              # commits that last_changes looks at
MAX_READ = 1_000_000          # tree entries that last_changes reads in all
MAX_ROWS = 3000               # diff rows on one page
MAX_DIFF = 20 * 1024 * 1024   # bytes of all changed files of one diff

class Missing(Exception)      # no such branch, commit or path: a 404

At = namedtuple("At", "branch commit")            # branch is None when a hash was given
def find(repo, at): ...                            # At
def reaches(repo, oid): ...                        # bool: a branch reaches this commit

Entry = namedtuple("Entry", "name path is_folder oid")
def look(repo, commit, path): ...                  # [Entry] of a folder, or the Entry of a file
def last_changes(repo, commit, entries): ...       # {path: hash of the commit}

File = namedtuple("File", "size lines")            # lines: [bytes] without line ends, or None
def read_file(repo, oid): ...                      # File

Row = namedtuple("Row", "oid commit column into out past")
def history(repo, tips, skip, count): ...          # ([Row], more)

FileDiff = namedtuple("FileDiff", "path status added removed rows note")
DiffRow = namedtuple("DiffRow", "kind old new text")
def changes(repo, old, new): ...                   # [FileDiff]; old is None for a first commit
```

- **`find`:** `at` is `None` or `""` (HEAD's branch; if that doesn't exist, the first branch by name), a branch name, or a full hash. A branch wins over a hash. A hash must be reached by a branch, else `Missing`: leftovers of refused pushes stay hidden. Short hashes, `HEAD` and a repo without branches are `Missing` too.
- **`look`:** `path` is `b""` for the top, else names joined with `/`. `..`, `.`, empty parts and a leading or trailing `/` are `Missing`. Folders first, then files, each in byte order. It reads only the trees on the way.
- **`last_changes`:** for each entry the commit that `git log -1 <commit> -- <path>` names. The rule: at a commit, if a parent has the same object at that path, go on to the first such parent; otherwise this commit is the answer. No parent: this commit. Entries that aren't settled after `LOOK_BACK` commits are left out of the answer. Only trees that are still needed stay in memory (at most a few dozen), so memory doesn't grow with the history. It also stops, as at `LOOK_BACK`, once it has read `MAX_READ` tree entries. Each commit that is looked at counts once, the first one included, however many entries need it.
- **`read_file`:** `lines` is `None` if the file is larger than `MAX_FILE` or binary (`is_binary`). Line ends are `\n` or `\r\n`. An empty file has no lines.
- **`history`:** the order of `git log --topo-order <tips>`, `count` rows after the first `skip`; `more` says whether others follow.
  - `column` is the commit's lane. `into`: the lanes at the top of the row that end in this commit. `out`: the lanes at the bottom that its lines to its parents take. `past`: the lanes that run by, top to bottom. All are sorted lists of numbers.
  - A lane waits for one commit. A commit takes the leftmost lane that waits for it, or the first free one. Its first parent takes over the lane unless another lane waits for that parent already. Each further parent gets the lane that waits for it, or the first free one; that may be the commit's own lane, if its first parent waits elsewhere.
  - **Invariant:** `out` and `past` of a row together are exactly `into` and `past` of the next.
- **`changes`:** the files in byte order of their paths, no renames, as `git diff <old> <new>`. `status` is `added`, `deleted` or `changed`. `kind` is `@` (a hunk header: `text` is what follows the second `@@ `, `old` and `new` are the two first line numbers as Git prints them), ` `, `+`, `-`, or `\` (`text` is `No newline at end of file`, no numbers). `old` and `new` are line numbers or `None`. `text` has no `\n`; a `\r` before it stays, and the page leaves it out.
  - After `MAX_LISTED = 1000` files, the others are still listed, but not opened: `too large`.
  - `note` is `None`, `binary`, or `too large` (a side over `MAX_FILE`; or the file would pass `MAX_ROWS` or `MAX_DIFF`, and then every later file too). With a note there are no rows, and `added` and `removed` are `None`.

## 2. `src/forge/web.py`: the pages

```python
def create_site(api, pool, storage): ...   # an ASGI app; `api` is what create_app returns
```

- A path that is `/api` or starts with `/api/` goes to `api`, untouched. All others are pages. So `create_app` and its tests stay as they are. `python -m forge` serves the site.
- **Access:** `app.py` gets `find_access(pool, owner, name, user, needed)`, today's `check` as a plain function. The API's dependency and the pages both call it.
- `storage.folder(repo_id)` is today's `_repo`, public.

| Request | Signed in | Answer |
|---|---|---|
| `GET /login`, `GET /new/account` | no | the form. Somebody signed in is sent to `/` |
| `POST /login` | no | 303 to `next` or `/`; wrong: 401, the form with a message |
| `POST /new/account` | no | signs in too, 303 to `/`; bad name or password 422, taken 409, with the form |
| `POST /logout` | | 303 to `/login`; the token is deleted, not only the cookie |
| `GET /` | yes | the repos the person can see, own ones first, with their role (own ones: `owner`) |
| `POST /new/repo` | yes | 303 to the repo; bad name 422, taken 409, on the home page |
| `GET /{owner}/{name}?at=&path=` | read | a folder or a file; an empty repo shows how to push |
| `GET /{owner}/{name}/history?at=&skip=` | read | 50 commits (`web.PAGE`); without `at` HEAD's branch, `all=1` every branch |
| `GET /{owner}/{name}/commits/{hash}` | read | one commit against its first parent |
| `GET /{owner}/{name}/people` | admin | owner and collaborators |
| `POST /{owner}/{name}/people` | admin | fields `user`, `role` (`read`, `write`, `admin`, `none`); 303 back; unknown user 404, owner 409, a bad role 422, with the page |
| `GET /static/...` | | styles, fonts, icon |

- **Signed out,** or with a cookie that isn't valid: 303 to `/login?next=<path and query>` for every page that needs a login, whether the repo exists or not. A `POST` is sent to `/login` without `next`.
- `next` must start with one `/`, not followed by `/` or `\`, and hold no control characters (also not U+0080 to U+009F). Anything else is `/`.
- **The cookie** is called `tinyforge`, holds the token of `auth.log_in`, and is `HttpOnly; SameSite=Lax; Path=/; Max-Age` 30 days. `/api` ignores it.
- **Every `POST`** needs an `Origin` header that equals `http://<Host>` or `https://<Host>`: else 403, before the body is read. Cookies ignore the port, so `SameSite` alone wouldn't stop a page on another local port. This check comes first, also before the sign-in check.
- No handler takes a second database connection while it holds one.
- **Order:** an address or method that no route knows is 404 or 405 for everybody; then `Origin`; then sign-in; then access; then the body.
- **Forms** (fields `name`, `password`, `next`; for a new repo `name`; a missing field counts as empty) are `application/x-www-form-urlencoded`, read with `read_body`, at most 64 KiB (413), parsed with the standard library.
- **Every page** has `Content-Security-Policy: default-src 'none'; style-src 'self'; font-src 'self'; img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin` and `Cache-Control: no-store`. Static files have the first three and may be cached.
- **Errors are pages:** 403, 404, 405, 413, 500, 503, with the texts of the API and no detail of the inside. Never a traceback or a path of the server.
- No JavaScript, no inline styles, nothing from another site.
- Jinja with autoescape on for every template, and `StrictUndefined`. Bytes from a repo go through one filter (UTF-8, `backslashreplace`; every character of Unicode category C except tab is shown as its code, `\x1b` or `\u202e`, so that a name can't pretend to be another). Bytes in a link are percent-encoded, so that a name that isn't UTF-8 still works; `path` is read from the raw query string.
- **Big repos:** a page shows at most `web.MAX_ENTRIES = 1000` entries of a folder, 1,000 files of a commit and `web.MAX_LINES = 20_000` lines of a file (more: the note "Too large to show"). It says how many it leaves out. `last_changes` is asked only for the entries that are shown.
- **History lines:** 12 lanes at most. All lanes from the 12th on are drawn in the 12th, so every commit has its dot inside the picture.
- **Totals of a commit** count only the files whose lines are shown. If others exist, the line says so: `3 files changed, 1 line added, 0 removed, not counting 2 files that are not shown`.
- The text of a commit below the title is what follows the paragraph that `subject` takes, found in the same way.
- Spaces in names are kept visible (`white-space: pre-wrap`).
- Times are the author's, shown in UTC as `24 Dec 2026, 12:00`.
- In a folder with a `README.md`, its text is shown below the list, as plain text. An empty repo has one page for files and history: how to push. History past the end is a page with no rows; a `skip` that isn't 1 to 18 digits is 404.

## 3. `src/forge/web_db.py`

As in `db.py`: open connection, never commit.

```python
def repos_of(conn, user_id): ...      # [(owner, name, role)], own ones first, then by owner and name, COLLATE "C"; own ones are "admin", as `db.role` says, and the page writes `owner`
def people_of(conn, repo_id): ...     # [(user, role)] of the collaborators, by name; without the owner
```

## 4. Tests

- `test_web_read.py`: real Git is the answer key for `look`, `last_changes`, `history` and `changes`.
- `test_web_account.py`: sign in, sign up, sign out, home, new repo, people, headers, `Origin`, cookie, errors, the switch between `/api` and pages.
- `test_web_pages.py`: files, one file, history, one commit; every role; hostile names, messages and contents.
- `forge_fixtures.py` gets the fixture `site`, like `server`, but with `create_site` around the API.

## 5. Part 2: the pull request pages (`src/forge/web_pulls.py`)

The rules of section 2 hold for these too. Every fact and every change goes through the functions of `m6.md` section 8, so a page can't allow what the API refuses.

| Request | Role | Answer |
|---|---|---|
| `GET /{owner}/{name}/pulls?state=&before=` | read | the list, 50 at a time; `state` as in the API, else 404 |
| `GET /{owner}/{name}/pulls/new?source=` | write | the form: branch, title, text |
| `POST /{owner}/{name}/pulls/new` | write | 303 to the new pull request |
| `GET /{owner}/{name}/pulls/{number}` | read | state, what is missing, commits, conversation, and the forms this person may use |
| `GET /{owner}/{name}/pulls/{number}/changes` | read | the diff with its line comments; `path`, `side` and `line` open the form below that line |
| `POST .../pulls/{number}/comments` | read | fields `commit`, `body`, and for a line `path`, `side`, `line` |
| `POST .../pulls/{number}/reviews` | write | fields `commit`, `verdict`, `body` |
| `POST .../pulls/{number}/merge` | write | field `head` |
| `POST .../pulls/{number}/close` | read | writers, or its author |
| `GET`, `POST /{owner}/{name}/rules` | admin | the protection of main: `protect`, `approvals`, `checks` (one per line), `up_to_date` |

- **Every form carries the commit that was on the page,** so nobody approves or merges commits they haven't seen. If the branch has moved: 409, the page as it is now, a message, and the text that was typed.
- A refusal (409, 422) shows the page again with the reason in words. 403, 404, 413 and 503 are the error pages.
- The merge button is there only while nothing is missing. Otherwise the page says what is, and for conflicts which files and which `tgit` commands help.
- **Comments on lines work without JavaScript:** each line number is a link to the same page with the form opened below that line. A comment on an older commit is listed in the conversation as `outdated`.
- Texts from people go through `shown`, line by line, like texts from a repo. An empty comment, or "request changes" without a reason, is 422 here; the API takes them.
- These forms may be 256 KiB, because a text of 64 KiB grows when a browser encodes it. `\r\n` from a browser is stored as `\n`.
- Tests: `test_web_pulls.py`.
