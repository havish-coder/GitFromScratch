"""Commits: reading them, making one from the index, and walking the history they form.

Each commit names its parents, so history is a graph without cycles, read backwards.
"""

import heapq
import itertools
import re
import unicodedata
from collections import namedtuple
from datetime import datetime, timedelta

from tgit.index import read_index
from tgit.objects import commit_content, read_object, write_object, write_tree
from tgit.refs import FULL_HASH, locked_tip
from tgit.repo import TgitError, locked, refuse_unfinished_switch

Commit = namedtuple("Commit", "tree parents author committer message")
Person = namedtuple("Person", "name seconds zone")  # name is "Name <email>"

BLANKS = " \t\r\n"  # all that Git counts as whitespace; str.strip() alone takes more
PERSON = re.compile("([^<>]*)<([^<>]*)> ([0-9]+) ([+-][0-9]{4})")  # name, email, time
DAYS = "Mon Tue Wed Thu Fri Sat Sun".split()
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
# The start of a commit, in the only order accepted; other headers may follow.
HEADER = re.compile(
    f"tree ({FULL_HASH})\n((?:parent {FULL_HASH}\n)*)"
    "author ([^\n]*)\ncommitter ([^\n]*)((?:\n[^\n]*)*)"
)
LAST_DATE = 32536850399  # Git prints something else after this second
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
    """Parse a stored commit: one tree, its parents, one author, one committer, in order."""
    kind, data = read_object(repo, oid)
    if kind != "commit":
        raise TgitError(f"{oid} is a {kind}, not a commit")
    text = data.decode("utf-8")
    if "\0" in text:  # Git would stop printing there
        raise TgitError(f"unsupported commit {oid}: NUL byte")
    header, _, message = text.partition("\n\n")
    found = HEADER.fullmatch(header)
    if not found:
        raise TgitError(f"corrupt commit {oid}")
    tree, parent_lines, author, committer, others = found.groups()
    # A continuation line starts with a space, so its key is empty.
    keys = {line.partition(" ")[0] for line in others.split("\n")}
    if keys & {"tree", "parent", "author", "committer"}:
        raise TgitError(f"corrupt commit {oid}")
    if "encoding" in keys:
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


def walk(repo, tip):
    """Yield (hash, Commit) for all history of `tip`, newest committer date first.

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

    push(tip)
    while heap:
        *_, oid, commit = heapq.heappop(heap)
        for parent in commit.parents:  # before yielding: Git stops here on a broken one
            push(parent)
        yield oid, commit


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


# --- commit --------------------------------------------------------------------


def commit(repo, message):
    """Commit the index on top of HEAD; return (branch, parent, hash, cleaned message).

    Locks are taken before anything is read, and the branch moves last, so it never names
    a missing object and no other writer's commit is lost.
    """
    with locked(repo / "index"):  # never replaced: held so that the index can't change
        refuse_unfinished_switch(repo)
        with locked_tip(repo) as (branch, parent, move):
            files = {path: entry.oid for path, entry in read_index(repo).items()}
            tree = write_tree(repo, files)
            message = clean_message(message)
            parents = [parent] if parent else []
            content = commit_content(tree, parents, message)  # checks the identity
            if parent:
                unchanged = tree == read_commit(repo, parent).tree
            else:
                unchanged = not files
            if unchanged:
                raise NothingToCommit
            if not message:
                raise EmptyMessage
            oid = write_object(repo, "commit", content)
            move(oid)
    return branch, parent, oid, message
