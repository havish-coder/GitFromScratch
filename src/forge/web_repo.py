"""The pages of a repo: files, one file, history and one commit.

Invariant: every byte and every word from a repo reaches a page as text through `shown`, and
reaches an address percent-encoded through `link`. Nothing here asks who is looking: web.py
has already let the reader in.

A page function takes (folder of the repo, "/owner/name", request) and gives (template,
values). web_read.Missing means 404.
"""

import re
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, unquote_to_bytes

from forge import web_read
from tgit import refs
from tgit.history import BLANKS, read_commit, subject
from tgit.refs import FULL_HASH

MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
LANES = 12  # lanes of the graph that are drawn; the last one stands for all further ones
LANE_WIDTH = 24
COLOURS = ("#00E5F5", "#FF2E88", "#FCEE0A")  # cyan, magenta, yellow, by lane


# --- repo text on a page, and in an address --------------------------------------


def shown(value):
    """`value` (bytes or str) as it may stand on a page.

    A character of Unicode category C (control, format, unassigned ...) is written as its
    code, so that no name can hide a part of itself or turn its letters around.
    """
    if isinstance(value, bytes):
        value = value.decode("utf-8", "backslashreplace")
    return "".join(
        _code(ord(c)) if unicodedata.category(c)[0] == "C" and c != "\t" else c for c in value
    )


def _code(number):
    if number <= 0xFF:
        return f"\\x{number:02x}"
    return f"\\u{number:04x}" if number <= 0xFFFF else f"\\U{number:08x}"


def link(path, at="", file=b"", skip=0, every=False):
    """An address on this server. `file` is raw bytes, so any name survives the way back."""
    query = []
    if at:
        query.append("at=" + quote(at, safe="", errors="surrogateescape"))
    if file:
        query.append("path=" + quote(file, safe="/"))
    if every:
        query.append("all=1")
    if skip:
        query.append(f"skip={skip}")
    return path + ("?" + "&".join(query) if query else "")


def parameters(request):
    """{name: bytes} of the query, the first value of each. The bytes are not decoded."""
    found = {}
    for pair in request.scope["query_string"].split(b"&"):
        name, _, value = pair.partition(b"=")
        found.setdefault(name, unquote_to_bytes(value.replace(b"+", b" ")))
    return found


def chosen(query):
    """The `at` of the request as text; "" if there is none."""
    try:
        return query.get(b"at", b"").decode("utf-8")
    except UnicodeDecodeError:
        raise web_read.Missing("at") from None


# --- commits ---------------------------------------------------------------------


def when(seconds):
    """The instant in UTC, like "24 Dec 2026, 12:00"."""
    try:
        time = EPOCH + timedelta(seconds=seconds)
    except OverflowError:  # a commit may claim any number
        return "a time out of range"
    return f"{time.day} {MONTHS[time.month - 1]} {time.year}, {time:%H:%M}"


def about(base, oid, commit):
    """What the pages say about one commit."""
    return {
        "oid": oid,
        "href": f"{base}/commits/{oid}",
        "subject": shown(subject(commit.message)) or "(no message)",
        "author": shown(commit.author.name.rsplit(" <", 1)[0]),
        "time": when(commit.author.seconds),
    }


def body_of(message):
    """The lines after the first paragraph, which `subject` takes. What counts as a blank
    line must be the same here as there, or the title would stand on the page twice."""
    lines = "\n".join(line.rstrip(BLANKS) for line in message.split("\n")).strip("\n")
    _, _, rest = lines.partition("\n\n")
    return "\n".join(shown(line) for line in rest.strip("\n").split("\n"))


def chooser(base, branches, branch, commit):
    """What chooser.html needs: the value of an option is exact, its text is `shown`."""
    options = [(name, shown(name), name == branch) for name in branches]
    if branch is None and commit:
        options.insert(0, (commit, f"commit {commit[:7]}", True))
    return {"action": base, "options": options}


def how_to_push(base, request):
    server = f"{request.url.scheme}://{request.headers.get('host', '')}"
    return "empty.html", {"server": shown(server), "url": shown(server + base)}


# --- files -----------------------------------------------------------------------


def files(folder, base, request, max_entries, max_lines):
    """A folder (its first `max_entries`) or a file, at a branch or a commit."""
    branches = refs.branches(folder)
    if not branches:
        return how_to_push(base, request)
    query = parameters(request)
    at, path = chosen(query), query.get(b"path", b"")
    found = web_read.find(folder, at)
    there = web_read.look(folder, found.commit, path)
    parts = path.split(b"/") if path else []
    crumbs = [(shown(base.rsplit("/", 1)[1]), link(base, at))] + [
        (shown(part), link(base, at, b"/".join(parts[: n + 1]))) for n, part in enumerate(parts)
    ]
    values = {"crumbs": crumbs, "chooser": chooser(base, branches, found.branch, found.commit)}
    if isinstance(there, web_read.Entry):  # an Entry: a file; a list: a folder
        return "file.html", values | one_file(folder, there, max_lines)

    clone = f"{request.url.scheme}://{request.headers.get('host', '')}{base}"
    readme = next((e for e in there if e.name == b"README.md" and not e.is_folder), None)
    lines = readme and web_read.read_file(folder, readme.oid).lines
    return "folder.html", values | {
        "rows": rows_of(folder, base, at, found.commit, there[:max_entries]),
        "left_out": max(0, len(there) - max_entries),
        "tip": about(base, found.commit, read_commit(folder, found.commit)),
        "branch_count": len(branches),
        "readme": None if lines is None else "\n".join(shown(line) for line in lines),
        "clone": shown(clone),
    }


def rows_of(folder, base, at, commit, entries):
    """The rows of the file table, each with the commit that last changed it, if known."""
    changed = web_read.last_changes(folder, commit, entries)
    commits = {oid: about(base, oid, read_commit(folder, oid)) for oid in set(changed.values())}
    return [
        {
            "name": shown(entry.name),
            "href": link(base, at, entry.path),
            "is_folder": entry.is_folder,
            "last": commits.get(changed.get(entry.path)),
        }
        for entry in entries
    ]


def one_file(folder, entry, max_lines):
    content = web_read.read_file(folder, entry.oid)
    note = None
    if content.lines is None:  # MAX_FILE is read now: it can change while the server runs
        note = "Too large to show." if content.size > web_read.MAX_FILE else "Binary file, not shown."
    elif not content.lines:
        note = "This file is empty."
    elif len(content.lines) > max_lines:  # each line is an element of the page
        note = "Too large to show."
    lines = [] if note else [shown(line) for line in content.lines]
    return {"name": shown(entry.name), "size": content.size, "lines": lines, "note": note}


# --- history ---------------------------------------------------------------------


def history(folder, base, request, size):
    """`size` commits of one branch or commit, or with all=1 of every branch."""
    branches = refs.branches(folder)
    if not branches:
        return how_to_push(base, request)
    query = parameters(request)
    every = query.get(b"all") == b"1"
    at = "" if every else chosen(query)
    text = query.get(b"skip", b"0")
    if not re.fullmatch(rb"[0-9]{1,18}", text):  # int() takes more, and fails on very long
        raise web_read.Missing("skip")
    skip = int(text)
    if every:
        branch, commit, tips = "", "", list(branches.values())
        title = "History of all branches"
    else:
        branch, commit = web_read.find(folder, at)
        tips = [commit]
        title = f"History of {shown(branch) if branch else 'commit ' + commit[:7]}"

    rows, more = web_read.history(folder, tips, skip, size)
    lanes = max((max([r.column, *r.into, *r.out, *r.past]) + 1 for r in rows), default=1)
    width = max(2, min(lanes, LANES)) * LANE_WIDTH + 8  # one width, so the texts line up
    labels = {}
    for name, tip in branches.items():
        labels.setdefault(tip, []).append(shown(name))
    page = base + "/history"
    return "history.html", {
        "title": title,
        "chooser": chooser(page, branches, branch, commit),
        "every": every,
        "one_url": page,
        "all_url": link(page, every=True),
        "width": width,
        "rows": [
            about(base, row.oid, row.commit)
            | graph(row)
            | {"labels": labels.get(row.oid, [])}
            for row in rows
        ],
        "older": link(page, at, skip=skip + len(rows), every=every) if more else None,
        "newer": link(page, at, skip=max(0, skip - size), every=every) if skip else None,
    }


def graph(row):
    """The SVG of one history row, 72 high with the commit in the middle.

    Lanes that pass run straight through. A line that ends here comes down from the top, and
    a line to a parent leaves at the bottom: straight in the commit's own lane, else curved
    into the other one. Its colour is that of the other lane. Lanes from the 12th on are
    drawn as the 12th, so several lines can become one, which is drawn once.
    """
    column = min(row.column, LANES - 1)
    into, out, past = (
        sorted({min(lane, LANES - 1) for lane in lanes}) for lanes in (row.into, row.out, row.past)
    )

    def x(lane):
        return 14 + LANE_WIDTH * lane

    def colour(lane):
        return COLOURS[lane % len(COLOURS)]

    node = x(column)
    paths = [(f"M{x(lane)} 0V72", colour(lane)) for lane in past]
    for lane in into:
        top = x(lane)
        shape = f"M{node} 0V36" if lane == column else f"M{top} 0C{top} 22 {node} 14 {node} 36"
        paths.append((shape, colour(lane)))
    for lane in out:
        end = x(lane)
        shape = f"M{node} 36V72" if lane == column else f"M{node} 36C{node} 58 {end} 50 {end} 72"
        paths.append((shape, colour(lane)))
    return {
        "paths": paths,
        "node": node,
        "colour": colour(column),
        "tone": column % len(COLOURS),
    }


# --- one commit ------------------------------------------------------------------


def one_commit(folder, base, request):
    """A commit against its first parent. Only a full hash that a branch reaches."""
    oid = request.path_params["hash"]
    if not re.fullmatch(FULL_HASH, oid) or not web_read.reaches(folder, oid):
        raise web_read.Missing(oid)  # not find(): that would take a branch name too
    commit = read_commit(folder, oid)
    parent = commit.parents[0] if commit.parents else None
    changed = [file_diff(diff) for diff in web_read.changes(folder, parent, oid)]
    return "commit.html", {
        "commit": about(base, oid, commit),
        "body": body_of(commit.message),
        "parents": [(p[:7], f"{base}/commits/{p}") for p in commit.parents],
        "files_url": link(base, at=oid),
        "files": changed[: web_read.MAX_LISTED],
        "file_count": len(changed),
        "not_shown": sum(f["note"] is not None for f in changed),
        "added": sum(f["added"] or 0 for f in changed),
        "removed": sum(f["removed"] or 0 for f in changed),
    }


def file_diff(diff):
    notes = {None: None, "binary": "Binary file, not shown.", "too large": "Too large to show."}
    lines = []
    for index, row in enumerate(diff.rows):
        if row.kind == "@":
            text = hunk_header(diff.rows, index)
        else:
            text = shown(row.text.removesuffix(b"\r"))
        lines.append((row.kind, row.old, row.new, text))
    return {
        "path": shown(diff.path),
        "status": {"added": "new file", "deleted": "deleted", "changed": ""}[diff.status],
        "added": diff.added,
        "removed": diff.removed,
        "note": notes[diff.note],
        "lines": lines,
    }


def hunk_header(rows, start):
    """"@@ -1,3 +1,4 @@ text" for the hunk whose header is rows[start], as Git writes it.

    The row has only the first line numbers, so the two lengths are counted from the hunk.
    """
    old = new = 0
    for row in rows[start + 1 :]:
        if row.kind == "@":
            break
        old += row.kind in (" ", "-")
        new += row.kind in (" ", "+")
    head = rows[start]

    def span(first, count):
        return f"{first}" if count == 1 else f"{first},{count}"

    text = f"@@ -{span(head.old, old)} +{span(head.new, new)} @@"
    return f"{text} {shown(head.text)}" if head.text else text
