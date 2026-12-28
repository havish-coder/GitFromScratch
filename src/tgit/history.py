"""Commits: reading them, making one from the index, and walking the history they form.

Each commit names its parents, so history is a graph without cycles, read backwards.
"""

import heapq
import itertools
import os
import re
import time
import unicodedata
from collections import Counter, namedtuple
from datetime import datetime, timedelta

from tgit import config
from tgit.index import read_index
from tgit.objects import format_offset, read_object, write_object, write_tree
from tgit.refs import FULL_HASH, locked_tip, read_head
from tgit.repo import TgitError, locked, read_file, refuse_unfinished_switch, retried

Commit = namedtuple("Commit", "tree parents author committer message")
Person = namedtuple("Person", "name seconds zone")  # name is "Name <email>"

BLANKS = " \t\r\n"  # all that Git counts as whitespace; str.strip() alone takes more
PERSON = re.compile("([^<>]*)<([^<>]*)> ([0-9]+) ([+-][0-9]{4})")  # name, email, time
DAYS = "Mon Tue Wed Thu Fri Sat Sun".split()
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
# The start of a commit, in the only order accepted; other headers may follow.
# The repeats keep no way back, and the rest is one match: a long header costs no memory per line.
HEADER = re.compile(
    f"tree ({FULL_HASH})\n((?:parent {FULL_HASH}\n)*+)"
    "author ([^\n]*)\ncommitter ([^\n]*)((?s:\n.*)?)"
)
# A header line whose key, the text before its first space, is one of these.
RESERVED = re.compile("\n(?:tree|parent|author|committer)(?:[ \n]|\\Z)")
ENCODING = re.compile("\nencoding(?:[ \n]|\\Z)")
# Git trims these from both ends of a name or email before hashing: control
# characters, space and some punctuation.
IDENTITY_TRIM = "".join(map(chr, range(1, 33))) + "\"',:;<>\\"
LAST_DATE = 32536850399  # Git prints something else after this second
GIVE_UP = "To give up the merge: `tgit reset --hard HEAD`"
NOTHING_TO_COMMIT = "nothing to commit: no changes are staged"


class NothingToCommit(Exception):
    """The index holds what HEAD already has."""


class EmptyMessage(Exception):
    """Nothing is left of the message after cleaning."""


# --- messages ------------------------------------------------------------------


def clean_message(text):
    """What `git commit -m` stores: no trailing blanks, no runs of blank lines, one "\\n"."""
    text = "\n".join(line.rstrip(BLANKS) for line in text.split("\n"))
    text = re.sub("\n{3,}", "\n\n", text).strip("\n")
    return text + "\n" if text else ""


def subject(message):
    """The first paragraph on one line."""
    lines = []
    for line in message.split("\n"):
        line = line.rstrip(BLANKS)
        if line:
            lines.append(line)
        elif lines:
            break
    return " ".join(lines)


# --- reading and walking -------------------------------------------------------


def read_commit(repo, oid):
    kind, data = read_object(repo, oid)
    if kind != "commit":
        raise TgitError(f"{oid} is a {kind}, not a commit")
    return parse_commit(oid, data)


def parse_commit(oid, data):
    """The Commit in `data`: one tree, its parents, one author, one committer, in order.
    `oid` is only for the error messages."""
    text = data.decode("utf-8")
    if "\0" in text:  # Git would stop printing there
        raise TgitError(f"unsupported commit {oid}: NUL byte")
    header, _, message = text.partition("\n\n")
    found = HEADER.fullmatch(header)
    if not found:
        raise TgitError(f"corrupt commit {oid}")
    tree, parent_lines, author, committer, others = found.groups()
    # `others` is empty or starts with "\n"; a continuation line starts with a space.
    if RESERVED.search(others):
        raise TgitError(f"corrupt commit {oid}")
    if ENCODING.search(others):
        raise TgitError(f"unsupported commit {oid}: encoding header")
    author, committer = PERSON.fullmatch(author), PERSON.fullmatch(committer)
    if not author or not committer:
        raise TgitError(f"corrupt commit {oid}")
    parents = [line.split()[1] for line in parent_lines.splitlines()]
    # As Git shows it: exactly one space between the name and "<".
    people = [
        Person(f"{m[1].rstrip(BLANKS)} <{m[2]}>", int(m[3]), m[4]) for m in (author, committer)
    ]
    return Commit(tree, parents, *people, message)


def walk(repo, *tips):
    """Yield (hash, Commit) for all history of the `tips`, newest committer date first.

    A loop over a heap, O((commits + parent links) x log heap size). A hash enters `seen`
    when it enters the heap, so each commit comes out once.
    """
    ties = itertools.count()  # equal dates leave in the order they were found
    heap, seen = [], set()

    def push(oid):
        if oid not in seen:
            seen.add(oid)
            commit = read_commit(repo, oid)
            heapq.heappush(heap, (-commit.committer.seconds, next(ties), oid, commit))

    for tip in tips:
        push(tip)
    while heap:
        *_, oid, commit = heapq.heappop(heap)
        for parent in commit.parents:  # before yielding: Git stops here on a broken one
            push(parent)
        yield oid, commit


def topological(repo, *tips):
    """[(hash, Commit)] for all history of the `tips`, no commit before all its children.

    Kahn's algorithm with a stack, as `git log --topo-order`: it follows one line of history
    as far as it can, and the last parent of a merge comes first. It needs the whole
    history before it can give the first commit. O(commits + parent links) after the walk.
    """
    found = dict(walk(repo, *tips))  # newest first
    children = Counter(parent for commit in found.values() for parent in commit.parents)
    ready = [oid for oid in found if not children[oid]][::-1]  # the first of the walk on top
    ordered = []
    while ready:
        oid = ready.pop()
        ordered.append((oid, found[oid]))
        for parent in found[oid].parents:
            children[parent] -= 1
            if not children[parent]:
                ready.append(parent)
    return ordered


def merge_bases(repo, a, b):
    """The common commits of `a` and `b` that are not a parent of another common one.

    Parents of a common commit are common too, so looking at direct parents is enough.
    Committer dates only order the result, newest first; they never choose it. Cost: two
    full walks, O((commits + parent links) x log heap size), even when the base is close
    to the tips.
    """
    ours = dict(walk(repo, a))
    theirs = {oid for oid, _ in walk(repo, b)}
    common = [oid for oid in ours if oid in theirs]
    older = {parent for oid in common for parent in ours[oid].parents}
    bases = [oid for oid in common if oid not in older]
    return sorted(bases, key=lambda oid: ours[oid].committer.seconds, reverse=True)


def merge_head(repo):
    """The hash being merged in (MERGE_HEAD), or None if no merge is in progress.

    Git writes the tag's hash there after `git merge <annotated tag>`, so tags are followed
    to their commit. A commit that HEAD's commit already has as a parent is a leftover: that
    merge is over. Changes nothing.
    """
    try:
        data = read_file(repo / "MERGE_HEAD")
    except FileNotFoundError:
        return None
    found = re.fullmatch(f"({FULL_HASH})\n", data.decode("utf-8"))
    if not found:
        raise TgitError(f"unsupported MERGE_HEAD: it must hold one commit hash. {GIVE_UP}")
    theirs = _commit_of(repo, found[1])
    tip = read_head(repo)[1]
    if tip and theirs in read_commit(repo, tip).parents:
        return None
    return theirs


def _commit_of(repo, oid):
    """The commit that MERGE_HEAD's `oid` names, through any annotated tags."""
    try:
        kind, data = read_object(repo, oid)
        while kind == "tag":
            oid = re.match(b"object (%s)\n" % FULL_HASH.encode(), data)[1].decode()
            kind, data = read_object(repo, oid)
    except (TgitError, TypeError) as e:  # TypeError: a tag that doesn't start like one
        raise TgitError(f"bad MERGE_HEAD: {oid} can't be read. {GIVE_UP}") from e
    if kind != "commit":
        raise TgitError(f"bad MERGE_HEAD: {oid} is a {kind}, not a commit. {GIVE_UP}")
    return oid


# The files of a merge in progress, in the order they go: without MERGE_HEAD there is no
# merge any more, whatever else is still there.
MERGE_FILES = ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE", "AUTO_MERGE")


def end_merge(repo):
    for name in MERGE_FILES:
        path = repo / name
        retried(lambda: path.unlink(missing_ok=True), path)


def drop_leftover_merge(repo):
    """Remove the files of a merge whose commit is made already.

    Called before HEAD moves, by `switch` and by everything in refs.py that moves HEAD's
    branch: seen from another commit, a leftover would look like a merge in progress.
    """
    if (repo / "MERGE_HEAD").exists() and merge_head(repo) is None:
        end_merge(repo)


# --- printing ------------------------------------------------------------------


def _date(person):
    """The time in the person's own zone, with English names whatever the locale."""
    zone = int(person.zone)
    hours, minutes = divmod(abs(zone), 100)
    local = person.seconds + (hours * 60 + minutes) * (-60 if zone < 0 else 60)
    if person.zone == "-0001" or local < 0 or max(local, person.seconds) > LAST_DATE:
        raise TgitError(f"unsupported date: {person.seconds} {person.zone}")
    t = datetime(1970, 1, 1) + timedelta(seconds=local)
    day, month = DAYS[t.weekday()], MONTHS[t.month - 1]
    return f"{day} {month} {t.day} {t:%H:%M:%S} {t.year} {zone:+05}"


def _width(text):
    """Terminal columns `text` takes, or None if it holds a control character."""
    width = 0
    for char in text:
        category = unicodedata.category(char)
        if category == "Cc":
            return None
        if category not in ("Mn", "Me", "Cf"):
            width += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return width


def _expand_tabs(line):
    """Tabs to 8-column stops, as Git does; it gives up after a control character."""
    *before, last = line.split("\t")
    done = ""
    for number, part in enumerate(before):
        width = _width(part)
        if width is None:
            return done + "\t".join([*before[number:], last])
        done += part + " " * (8 - width % 8)
    return done + last


def format_commit(oid, commit, short_parents):
    """One entry of `git log`, ending in one newline."""
    lines = [f"commit {oid}"]
    if len(commit.parents) > 1:
        lines.append("Merge: " + " ".join(short_parents))
    lines += [f"Author: {commit.author.name}", f"Date:   {_date(commit.author)}", ""]
    message = (line.rstrip(BLANKS) for line in commit.message.split("\n"))
    message = itertools.dropwhile(lambda line: not line, message)
    lines += ["    " + _expand_tabs(line) for line in message]
    return ("\n".join(lines).rstrip(BLANKS) + "\n").encode("utf-8")


# --- a new commit's bytes ------------------------------------------------------


def _check_date(variable, date):
    """Git rewrites some dates before hashing (it even swaps "-0001" for the local zone).

    Only the form Git keeps unchanged is accepted.
    """
    match = re.fullmatch("(?:0|[1-9][0-9]{0,11}) [+-]([0-9]{2})([0-5][0-9])", date)
    if not match or int(match[1]) * 60 + int(match[2]) > 14 * 60 or date.endswith(("-0000", "-0001")):
        raise TgitError(
            f"{variable} must be '<seconds> <+hhmm or -hhmm>' "
            f"(like '1700000000 +0530', at most 14 hours), got: {date}"
        )


def _person(repo, role):
    """The "Name <email> seconds zone" text for AUTHOR or COMMITTER.

    Each of name and email comes from GIT_<role>_<field> if that is set (even if empty),
    else from the config's user.<field>. Git would prefer author.* or committer.* there;
    tgit refuses those instead of making a commit with another hash than Git's.
    """
    values = []
    for field in ("name", "email"):
        source = f"GIT_{role}_{field.upper()}"
        value = os.environ.get(source)
        if value is None:
            key = f"{role.lower()}.{field}"
            if config.get(repo, key) is not None:
                raise TgitError(f"{key} in .tgit/config is not supported: remove it")
            value = config.get(repo, f"user.{field}")
            if value is None:
                raise TgitError(
                    f"{role.lower()} {field} is unknown: "
                    f"run `tgit config user.{field} <{field}>` or set {source}"
                )
            source = f"user.{field}"
        # Git tidies identity before hashing; skipping that would change the hash.
        value = value.strip(IDENTITY_TRIM)
        if not value:
            raise TgitError(f"{source} is empty")
        if any(c in value for c in "<>\n"):  # these would break the line's structure
            raise TgitError(f"{source} must not contain <, > or a newline")
        values.append(value)

    date = os.environ.get(f"GIT_{role}_DATE")
    if date is None:
        date = _now()
    else:
        _check_date(f"GIT_{role}_DATE", date)
    return f"{values[0]} <{values[1]}> {date}"


def _now():
    seconds = int(time.time())
    offset = datetime.fromtimestamp(seconds).astimezone().utcoffset()
    minutes = int(offset.total_seconds()) // 60
    return f"{seconds} {format_offset(minutes)}"


def commit_content(repo, tree, parents, message, person=None):
    """Header lines, a blank line, then the message ending in one newline unless empty.

    `person` is a ready "Name <email> seconds zone" for author and committer. Without it,
    the settings of whoever runs tgit say who they are; the Forge server must not use its own.
    """
    lines = [f"tree {tree}"]
    lines += [f"parent {parent}" for parent in parents]
    author, committer = (person or _person(repo, role) for role in ("AUTHOR", "COMMITTER"))
    lines += [f"author {author}", f"committer {committer}"]
    if message and not message.endswith("\n"):
        message += "\n"
    return ("\n".join(lines) + "\n\n" + message).encode("utf-8")


# --- commit --------------------------------------------------------------------


def commit(repo, message):
    """Commit the index on top of HEAD; return (branch, parent, hash, cleaned message,
    whether it finished a merge).

    During a merge the commit gets MERGE_HEAD as second parent, and `message` may be None
    for the one in MERGE_MSG. Locks are taken before anything is read, and the branch moves
    last of what history holds, so it never names a missing object and no other writer's
    commit is lost. The merge files go after it: if that fails, they are leftovers that
    `merge_head` no longer counts.
    """
    with locked(repo / "index"):  # never replaced: held so that the index can't change
        refuse_unfinished_switch(repo)
        with locked_tip(repo) as (branch, parent, move):
            theirs = merge_head(repo)
            if theirs is None:
                if message is None:
                    raise TgitError("--no-edit finishes a merge, and none is in progress")
            files = {path: entry.oid for path, entry in read_index(repo).items()}
            tree = write_tree(repo, files)
            message = clean_message(_merge_message(repo) if message is None else message)
            parents = [oid for oid in (parent, theirs) if oid]
            content = commit_content(repo, tree, parents, message)  # checks the identity
            if theirs:  # a merge commit records the merge, even with nothing changed
                unchanged = False
            elif parent:
                unchanged = tree == read_commit(repo, parent).tree
            else:
                unchanged = not files
            if unchanged:
                raise NothingToCommit
            if not message:
                raise EmptyMessage
            oid = write_object(repo, "commit", content)
            move(oid)
            if theirs:
                try:
                    end_merge(repo)
                except (Exception, KeyboardInterrupt) as e:
                    raise TgitError(
                        f"committed, but the merge files are still there: "
                        f"{str(e) or 'interrupted'}. The next commit or merge removes them."
                    ) from e
    return branch, parent, oid, message, theirs is not None


def _merge_message(repo):
    try:
        return read_file(repo / "MERGE_MSG").decode("utf-8")
    except FileNotFoundError:
        return ""
