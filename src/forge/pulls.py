"""Pull requests: what a source branch would do to main, and the commit that merges it.

The invariant: comparing only reads. Its answer depends on the two commits alone, so it
stays right for ever. Making the merge commit only adds objects, the commit last, and moves
no branch. So both are done outside every lock, and what isn't used in the end does no harm.
"""

import functools
import itertools
import logging
import re
import time
import unicodedata
from collections import namedtuple
from datetime import datetime, timedelta, timezone

import psycopg
from fastapi import Depends, HTTPException, Request
from fastapi.responses import Response

from forge import db, issues_db, jobs_db, pulls_db
from forge.app import Body, check_role, find_access, json_body
from forge.db import Taken
from forge.protection import Protection, blocked, counting
from forge.storage import MAX_BRANCH, Rejected
from forge.web_read import blob_size, reaches
from tgit import refs, transfer
from tgit.diff import TooDifferent, Work, is_binary, split_lines
from tgit.diff import compare as compare_lines
from tgit.history import commit_content, merge_bases, read_commit, subject, walk
from tgit.merge import merge_files
from tgit.objects import read_blob, write_object, write_tree
from tgit.patch import commits_patch
from tgit.repo import Busy, TgitError
from tgit.worktree import commit_files

log = logging.getLogger("forge")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
TRIES = 5  # how often a merge starts again because main has moved

# The limits are read at call time.
PAGE = 50  # pull requests in one answer of the list
MAX_COMMITS = 250  # commits shown of one pull request
MAX_TEXT = 64 * 1024  # bytes of a body
MAX_DIFF_LINES = 20_000  # changed lines of a diff, in files that both sides have
# Both are for the files that both sides changed, together.
MAX_MERGE = 20 * 1024 * 1024  # bytes of their three versions; of a diff, of all versions
MAX_CHANGED = 4000  # lines out and in, on both sides
MAX_WORK = 2_000_000  # steps of the line search, all files together: this bounds its time

# base: the merge base, or None if there is none or more than one
Comparison = namedtuple("Comparison", "merge conflicts ahead behind base")


def compare(repo, main, head):
    """The Comparison of commit `head` with commit `main`.

    A commit that only one of them reaches is one the other lacks: that is ahead and
    behind. Cost: the whole history of both, then the merge itself, without storing it.
    """
    ahead, behind = _apart(repo, main, head)
    bases = merge_bases(repo, main, head)
    base = bases[0] if len(bases) == 1 else None
    merge, conflicts = "impossible", []
    if not ahead:
        merge = "nothing"
    elif base:
        merged = merge_snapshots(repo, base, main, head)
        if merged:
            conflicts = [path.decode("utf-8") for path in sorted(merged.conflicts)]
            merge = "conflicts" if conflicts else "clean"
    return Comparison(merge, conflicts, len(ahead), len(behind), base)


def _apart(repo, main, head):
    """(the commits only `head` has, those only `main` has)."""
    ours = {oid for oid, _ in walk(repo, main)}
    theirs = {oid for oid, _ in walk(repo, head)}
    return theirs - ours, ours - theirs


def merge_commit(repo, main, head, number, source, title, user):
    """Store the merge of `head` into `main`, made by `user`, and return its hash.

    It has two parents also where a fast-forward would do, so the history shows the pull
    request. Only for what `compare` calls clean: anything else is a TgitError, and then
    nothing is stored.
    """
    bases = merge_bases(repo, main, head)
    merged = None
    if len(bases) == 1 and bases[0] != head:
        merged = merge_snapshots(repo, bases[0], main, head)
    if not merged or merged.conflicts:
        raise TgitError(f"{head} can't be merged into {main}")
    for data in merged.blobs.values():
        write_object(repo, "blob", data)
    tree = write_tree(repo, merged.files)
    person = f"{user.name} <{user.name}@users.tinyforge.invalid> {int(time.time())} +0000"
    message = f"Merge pull request #{number} from {source}\n\n{title}"
    return write_object(
        repo, "commit", commit_content(repo, tree, [main, head], message, person))


def merge_snapshots(repo, *commits):
    """tgit's Merged of the commits (base, main, head), or None if tgit can't merge them."""
    sides = _snapshots(repo, *commits)
    if sides is None:
        return None
    base, main, head = sides
    both = [  # the files whose lines `merge_files` will merge
        (base.get(path), ours, head[path]) for path, ours in main.items()
        if path in head and len({base.get(path), ours, head[path]}) == 3
    ]
    if _size(repo, both) > MAX_MERGE:
        return None
    pairs = ((base, side) for base, *sides in _contents(repo, both) for side in sides)
    if _too_different(pairs, MAX_CHANGED):
        return None
    try:
        return merge_files(repo, *sides, b"main", b"source")
    except TgitError:  # every blob it needs was read just now, so it is about the names
        return None


def _snapshots(repo, *commits):
    """The files of each commit, or None if one has names that Windows can't hold.

    A push lets those in, and any size: that is no fault of the server. A damaged object is
    one, so it stays a TgitError.
    """
    try:
        return [commit_files(repo, oid) for oid in commits]
    except (TgitError, UnicodeDecodeError):
        transfer.reachable(repo, commits)  # raises if the reason is damage
        return None


def _size(repo, files):
    return sum(blob_size(repo, oid) for versions in files for oid in versions if oid)


def _contents(repo, files):
    """The versions of each file, one file at a time. Binary ones are left out: nobody looks
    at their lines."""
    for versions in files:
        contents = [read_blob(repo, oid) if oid else b"" for oid in versions]
        if not any(map(is_binary, contents)):
            yield contents


def _too_different(pairs, left):
    """Whether these (old, new) contents together have more than `left` changed lines.

    Also when finding that out takes more than MAX_WORK steps: many repeated lines make the
    search slow long before the lines are too many. All pairs share those steps.
    """
    work = Work(MAX_WORK)
    for old, new in pairs:
        try:
            script = compare_lines(split_lines(old), split_lines(new), left, work)
        except TooDifferent:
            return True
        left -= sum(mark != b" " for mark, _ in script)
        if left < 0:
            return True
    return False


# --- what every function below starts with -------------------------------------


def _enter(pool, storage, user, owner, name, needed):
    """(the Repo, its folder), if the user has the role."""
    repo = find_access(pool, owner, name, user, needed).repo
    return repo, storage.folder(repo.id)


def _load(pool, repo, folder, number):
    """(main's name, {branch: commit}, the Pull), or 404.

    The branches are read first: a row is only finished after main has moved, so a newer row
    beside older branches is right, and the other way round would show a merge as undone.
    """
    main, tips = refs.read_head(folder)[0], refs.branches(folder)
    with pool.connection() as conn:
        pull = pulls_db.find_pull(conn, repo.id, number)
    if pull is None:
        raise HTTPException(404, "no such pull request")
    if _happened(folder, tips.get(main), pull):
        seconds = read_commit(folder, pull.made).committer.seconds
        pull = pull._replace(state="merged", ended=EPOCH + timedelta(seconds=seconds))
    return main, tips, pull


def _happened(folder, tip, pull):
    """Whether main, now at `tip`, has the planned merge of an open pull request."""
    return bool(
        pull.state == "open" and pull.made and tip
        and any(oid == pull.made for oid, _ in walk(folder, tip)))


def _ends(main, tips, pull):
    """(main's commit, the source's) now, or as they were when it was merged or closed."""
    if pull.state == "open":
        return tips.get(main), tips.get(pull.source)
    return pull.base, pull.head


@functools.lru_cache(maxsize=500)
def _remembered(folder, main, head):
    """`compare`, once for each pair: the answer depends on nothing else."""
    return compare(folder, main, head)


def _comparison(folder, main, head):
    return _remembered(folder, main, head) if head else Comparison("gone", [], 0, 0, None)


Rules = namedtuple("Rules", "words protection reviews checks")


def _rules(conn, repo, pull, comparison, head):
    """What the database says about merging `head`, and the words that follow from it."""
    protection = pulls_db.find_protection(conn, repo.id)
    reviews = pulls_db.reviews_of(conn, pull.id)
    checks = pulls_db.checks_of(conn, repo.id, head)
    words = blocked(
        pull.state, comparison, protection, reviews, checks, head, pull.author.name)
    return Rules(words, protection, reviews, checks)


# --- limits --------------------------------------------------------------------


def _one_line(field, value, most):
    """Raise unless `value` is 1 to `most` characters on one line that can be stored."""
    bad = any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in value)
    if bad or not 1 <= len(value) <= most:
        raise HTTPException(422, f"{field}: 1 to {most} characters on one line")


def _text(field, value):
    if any(unicodedata.category(c) in ("Cc", "Cs") and c not in "\t\r\n" for c in value):
        raise HTTPException(422, f"{field}: only text, tabs and line breaks")
    if len(value.encode()) > MAX_TEXT:
        raise HTTPException(422, f"{field}: at most {MAX_TEXT // 1024} KiB")


def _one_of(field, value, allowed):
    if value not in allowed:
        raise HTTPException(422, f"{field}: one of {', '.join(allowed)}")


# --- what they answer ----------------------------------------------------------


def _time(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _review(review, counts):
    return {
        "user": review.user, "verdict": review.verdict, "commit": review.commit,
        "body": review.body, "created": _time(review.created), "counts": counts,
    }


def _comment(comment):
    return comment._asdict() | {"created": _time(comment.created)}


# --- the functions of the contract ---------------------------------------------


def open_pull(pool, storage, user, owner, name, *, source, title, body):
    """A new pull request from `source` into main, as `show_pull` gives it."""
    repo, folder = _enter(pool, storage, user, owner, name, "write")
    _one_line("source", source, MAX_BRANCH)
    _one_line("title", title, 200)
    _text("body", body)
    main, tips = refs.read_head(folder)[0], refs.branches(folder)
    if source == main:
        raise HTTPException(422, f"source: '{main}' is where pull requests go")
    if source not in tips or main not in tips:
        raise Rejected("no branch")
    try:
        with pool.connection() as conn:
            pull = pulls_db.add_pull(conn, repo.id, user.id, source, title, body)
            issues_db.link(conn, repo.id, pull.id, issues_db.fixed_numbers(title, body))
            jobs_db.add_event(conn, repo.id, user.id, "pull request", source, tips[source])
    except Taken:
        raise Rejected("exists") from None
    return show_pull(pool, storage, user, owner, name, number=pull.number)


def list_pulls(pool, storage, user, owner, name, *, state="open", before=None):
    """The newest PAGE pull requests of this state, or those older than number `before`."""
    repo, folder = _enter(pool, storage, user, owner, name, "read")
    _one_of("state", state, ("open", "merged", "closed", "all"))
    tip = refs.branches(folder).get(refs.read_head(folder)[0])
    with pool.connection() as conn:
        plans = pulls_db.planned(conn, repo.id)
    happened = [pull.id for pull in plans if _happened(folder, tip, pull)]
    with pool.connection() as conn:
        found = pulls_db.list_pulls(conn, repo.id, state, before, PAGE + 1, happened)
    return {
        "pulls": [pull._asdict() | {"opened": _time(pull.opened)} for pull in found[:PAGE]],
        "more": len(found) > PAGE,
    }


def show_pull(pool, storage, user, owner, name, *, number):
    """Everything about one pull request. It changes nothing."""
    repo, folder = _enter(pool, storage, user, owner, name, "read")
    main_name, tips, pull = _load(pool, repo, folder, number)
    main, head = _ends(main_name, tips, pull)
    is_open = pull.state == "open"
    if is_open:
        comparison = _comparison(folder, main, head)
    else:
        ahead, behind = _apart(folder, main, head) if head else ((), ())
        comparison = Comparison(None, [], len(ahead), len(behind), None)
    with pool.connection() as conn:
        rules = _rules(conn, repo, pull, comparison, head)
        fixes = issues_db.fixed_by(conn, pull.id)
    counted = counting(rules.reviews, head, pull.author.name)
    required = rules.protection.checks if rules.protection else []
    return {
        "number": pull.number, "title": pull.title, "body": pull.body,
        "author": pull.author.name, "source": pull.source,
        "state": pull.state, "opened": _time(pull.opened),
        "main": main, "head": head,
        "merge": comparison.merge, "conflicts": list(comparison.conflicts),
        "ahead": comparison.ahead, "behind": comparison.behind,
        "blocked": rules.words,
        "approvals": {
            "have": sum(review.verdict == "approve" for review in counted),
            "need": rules.protection.approvals if rules.protection else 0,
        },
        "reviews": [_review(review, review in counted) for review in rules.reviews],
        "checks": [
            {"name": check, "state": rules.checks.get(check, "missing"),
             "required": check in required}
            for check in dict.fromkeys([*required, *rules.checks])
        ],
        "ended": None if is_open else {
            "by": pull.ended_by.name, "at": _time(pull.ended), "commit": pull.made},
        "fixes": [issue._asdict() for issue in fixes],
    }


def pull_commits(pool, storage, user, owner, name, *, number):
    """The commits it brings, newest first, at most MAX_COMMITS."""
    repo, folder = _enter(pool, storage, user, owner, name, "read")
    main, head = _ends(*_load(pool, repo, folder, number))
    commits = []
    if head:
        known = {oid for oid, _ in walk(folder, main)}
        new = (pair for pair in walk(folder, head) if pair[0] not in known)
        commits = list(itertools.islice(new, MAX_COMMITS + 1))
    return {
        "commits": [
            {
                "commit": oid, "parents": commit.parents,
                "author": commit.author.name.rsplit(" <", 1)[0],
                "date": _commit_time(commit.author.seconds), "subject": subject(commit.message),
            }
            for oid, commit in commits[:MAX_COMMITS]
        ],
        "more": len(commits) > MAX_COMMITS,
    }


def _commit_time(seconds):
    """A commit may claim any time. One that no calendar has is None."""
    try:
        return _time(EPOCH + timedelta(seconds=seconds))
    except OverflowError:
        return None


def _changed(folder, main, head):
    """(the merge base, {path: (old hash, new hash)}) of what `head` changes, a missing side
    being None. From the merge base, so what main did meanwhile doesn't show up."""
    bases = merge_bases(folder, main, head)
    sides = _snapshots(folder, bases[0], head) if len(bases) == 1 else None
    if sides is None:
        raise Rejected("impossible")
    old, new = sides
    return bases[0], {
        path: (old.get(path), new.get(path))
        for path in old.keys() | new.keys() if old.get(path) != new.get(path)
    }


def pull_diff(pool, storage, user, owner, name, *, number):
    """The patch as bytes, as `git diff <merge base> <head>` prints it."""
    repo, folder = _enter(pool, storage, user, owner, name, "read")
    main, head = _ends(*_load(pool, repo, folder, number))
    if head is None:
        return b""
    base, files = _changed(folder, main, head)
    if _size(folder, files.values()) > MAX_MERGE or _too_different(
        _contents(folder, (pair for pair in files.values() if all(pair))), MAX_DIFF_LINES
    ):
        raise HTTPException(413, "the diff is too large")
    return commits_patch(folder, base, head)


def list_comments(pool, storage, user, owner, name, *, number):
    repo, folder = _enter(pool, storage, user, owner, name, "read")
    _, _, pull = _load(pool, repo, folder, number)
    with pool.connection() as conn:
        return {"comments": [_comment(c) for c in pulls_db.comments_of(conn, pull.id)]}


def add_comment(
    pool, storage, user, owner, name, *, number, commit, body, path=None, side=None, line=None
):
    """A comment on the whole, or with path, side and line on one line of the diff."""
    repo, folder = _enter(pool, storage, user, owner, name, "read")
    _text("body", body)
    if len({path is None, side is None, line is None}) > 1:
        raise HTTPException(422, "path, side, line: all three or none")
    if side is not None:
        _one_of("side", side, ("old", "new"))
    main_name, tips, pull = _load(pool, repo, folder, number)
    main, head = _ends(main_name, tips, pull)
    if commit != head:
        raise Rejected("head moved")
    if path is not None:
        _check_line(folder, main, head, path, side, line)
    with pool.connection() as conn:
        return _comment(
            pulls_db.add_comment(conn, pull.id, user.id, commit, body, path, side, line))


def _check_line(folder, main, head, path, side, line):
    _, files = _changed(folder, main, head)
    # A lone surrogate can't be in a name that `_snapshots` took: UTF-8 has none.
    pair = files.get(path.encode("utf-8", "replace"))
    if pair is None:
        raise HTTPException(422, "path: not in the diff")
    oid = pair[side == "new"]
    lines = 0
    if oid and blob_size(folder, oid) <= MAX_MERGE:
        lines = sum(len(split_lines(content)) for content, in _contents(folder, [(oid,)]))
    if not 1 <= line <= lines:
        raise HTTPException(422, "line: the file has no such line")


def add_review(pool, storage, user, owner, name, *, number, commit, verdict, body):
    """Approve, request changes, or withdraw one's own review."""
    repo, folder = _enter(pool, storage, user, owner, name, "write")
    _one_of("verdict", verdict, ("approve", "request changes", "withdraw"))
    _text("body", body)
    main, tips, pull = _load(pool, repo, folder, number)
    if user.name == pull.author.name:
        raise Rejected("own")
    if pull.state != "open":
        raise Rejected("not open")
    if commit != tips.get(pull.source):
        raise Rejected("head moved")
    with pool.connection() as conn:
        # A merge or a close may hold the row: wait for it, then look again.
        if pulls_db.find_pull(conn, repo.id, number, lock=True).state != "open":
            raise Rejected("not open")
        made = pulls_db.add_review(conn, pull.id, user.id, commit, verdict, body)
    return _review(made, bool(counting([made], commit, pull.author.name)))


def merge_pull(pool, storage, user, owner, name, *, number, head):
    """Merge it, if the source still is at `head` and every rule holds.

    The slow part, making the commit, is done without a lock. So under the locks both
    branches must still be where they were: if main moved, all of it starts again.
    """
    repo, folder = _enter(pool, storage, user, owner, name, "write")
    for _ in range(TRIES):
        main_name, tips, pull = _load(pool, repo, folder, number)
        main, now = tips.get(main_name), tips.get(pull.source)
        if pull.state != "open":
            raise Rejected("not open")
        # A gone source leaves `head` unchecked, and only a hash may reach the database.
        if now not in (None, head) or not re.fullmatch(refs.FULL_HASH, head):
            raise Rejected("head moved")
        comparison = _comparison(folder, main, now)
        with pool.connection() as conn:
            words = _rules(conn, repo, pull, comparison, head).words
        if words:
            raise Rejected(words[0])
        made = merge_commit(folder, main, head, number, pull.source, pull.title, user)
        with storage.hold(repo.id, main_name, pull.source) as held:
            (tip, move), (now, _) = held[main_name], held[pull.source]
            if now != head:
                raise Rejected("head moved")
            if tip == main:
                with pool.connection() as conn:
                    settle(conn, folder, repo.id, tip)
                    conn.commit()
                    check_role(conn, repo, user, "write")
                    pull = pulls_db.find_pull(conn, repo.id, number, lock=True)
                    words = _rules(conn, repo, pull, comparison, head).words
                    if words:
                        raise Rejected(words[0])
                    pulls_db.plan_merge(conn, pull.id, user.id, main, head, made)
                # The plan is saved: from here on, where main is decides.
                _move(pool, folder, repo, main_name, move, made)
                return {"commit": made}
    raise Busy(f"{main_name} keeps moving")


def _move(pool, folder, repo, main_name, move, made):
    """Move main to `made`, then make the rows say what main says.

    Main's lock is its new file, so it is gone once main has moved: from then on the next
    merge may have a plan of its own, and only ours is settled here.
    """
    failure = None
    try:
        move(made)
    except Exception as error:
        failure = error
    tip = refs.branches(folder).get(main_name)
    try:
        with pool.connection() as conn:
            settle(conn, folder, repo.id, tip, only=made)
    except psycopg.Error as error:  # whoever holds main next does it
        log.error("repo %s: %s is at %s, but the rows of its pull requests are not settled (%s)",
                  repo.id, main_name, tip, type(error).__name__)
    if failure and tip != made:
        raise failure


def close_pull(pool, storage, user, owner, name, *, number):
    """Close it without a merge. Readers may close only their own."""
    found = find_access(pool, owner, name, user, "read")
    repo, folder = found.repo, storage.folder(found.repo.id)
    main_name, _, pull = _load(pool, repo, folder, number)
    needed = "read" if user.name == pull.author.name else "write"
    # Main's lock, so that no merge is halfway through.
    with storage.hold(repo.id, main_name) as held, pool.connection() as conn:
        tip = held[main_name][0]
        settle(conn, folder, repo.id, tip)
        conn.commit()
        check_role(conn, repo, user, needed)
        if pulls_db.find_pull(conn, repo.id, number, lock=True).state != "open":
            raise Rejected("not open")
        head = refs.branches(folder).get(pull.source)
        pulls_db.close_pull(conn, pull.id, user.id, tip if head else None, head)


def add_check(pool, storage, user, owner, repo_name, /, *, commit, name, state):
    """The result of a check on a commit that a branch reaches."""
    repo, folder = _enter(pool, storage, user, owner, repo_name, "admin")
    _one_line("name", name, 100)
    if " / " in name:  # a workflow's job reports these, so nobody turns one green by hand
        raise HTTPException(422, 'names with " / " belong to workflows')
    _one_of("state", state, ("pending", "success", "failure"))
    if not re.fullmatch(refs.FULL_HASH, commit) or not reaches(folder, commit):
        raise HTTPException(404, "no such commit")
    with pool.connection() as conn:
        made = pulls_db.add_check(conn, repo.id, commit, name, state, user.id)
    return {"commit": commit} | made._asdict() | {"created": _time(made.created)}


def show_protection(pool, storage, user, owner, name):
    repo, _ = _enter(pool, storage, user, owner, name, "read")
    with pool.connection() as conn:
        found = pulls_db.find_protection(conn, repo.id)
    return {"protection": found and found._asdict()}


def set_protection(pool, storage, user, owner, name, *, protection):
    """`protection` is what `show_protection` gives, or None to switch it off."""
    repo, folder = _enter(pool, storage, user, owner, name, "admin")
    wanted = None
    if protection is not None:
        wanted = Protection(**protection)
        if not 0 <= wanted.approvals <= 10:
            raise HTTPException(422, "approvals: 0 to 10")
        if len(wanted.checks) > 20 or len(set(wanted.checks)) < len(wanted.checks):
            raise HTTPException(422, "checks: at most 20, each once")
        for check in wanted.checks:
            _one_line("checks", check, 100)
    main_name = refs.read_head(folder)[0]
    # Under main's lock: once this has answered, no direct push can still slip in.
    with storage.hold(repo.id, main_name) as held, pool.connection() as conn:
        tip = held[main_name][0]
        if wanted and tip is None:
            raise Rejected("no branch")
        settle(conn, folder, repo.id, tip)
        conn.commit()
        check_role(conn, repo, user, "admin")
        pulls_db.set_protection(conn, repo.id, wanted)


# --- putting things right ------------------------------------------------------


def settle(conn, repo, repo_id, tip, only=None):
    """Make the rows say what main says, after a merge that was cut off.

    `tip` is where main is. The caller commits, and either holds main's lock or names the
    commit of its own plan, the `only` one to look at. A plan whose commit main reaches has
    happened: the row is finished, its issues are closed and the move is logged. Any other plan
    never will, as nobody but its merge moves main to that commit, and that merge had the lock.
    """
    for pull in pulls_db.planned(conn, repo_id):
        if only not in (None, pull.made):
            continue
        # The merge itself may be writing the same rows just now: wait for it, then look again.
        now = pulls_db.find_pull(conn, repo_id, pull.number, lock=True)
        if (now.state, now.made) != ("open", pull.made):
            continue
        if _happened(repo, tip, pull):
            pulls_db.finish_merge(conn, pull.id)
            issues_db.close_fixed(conn, pull.id, pull.ended_by.id)
            db.add_push(
                conn, repo_id, pull.ended_by.id, refs.read_head(repo)[0], pull.base, pull.made,
                False)
        else:
            pulls_db.clear_plan(conn, pull.id)


def settle_all(pool, storage):
    """`settle` every repo. Only at start-up, when nobody else is there, so without locks."""
    for repo_id in storage.ids():
        folder = storage.folder(repo_id)
        try:
            tip = refs.branches(folder).get(refs.read_head(folder)[0])
            with pool.connection() as conn:
                settle(conn, folder, repo_id, tip)
        except (TgitError, OSError) as error:  # one bad repo must not keep the others offline
            log.error("repo %s: its pull requests are not settled: %s", repo_id, error)


# --- the routes ----------------------------------------------------------------


class NewPull(Body):
    source: str
    title: str
    body: str


class NewComment(Body):
    commit: str
    body: str
    path: str | None
    side: str | None
    line: int | None


class NewReview(Body):
    commit: str
    verdict: str
    body: str


class Head(Body):
    head: str


class NewCheck(Body):
    name: str
    state: str


class MainRules(Body):
    approvals: int
    checks: list[str]
    up_to_date: bool


class NewProtection(Body):
    protection: MainRules | None


def add_routes(app, pool, storage, access):
    """The routes: each reads the request, and one function above does the work."""
    can_read, can_write, can_admin = access("read"), access("write"), access("admin")
    base = "/api/repos/{owner}/{name}"

    def at(found):
        return pool, storage, found.user, found.repo.owner, found.repo.name

    def numbered(number: str):
        if not re.fullmatch("[1-9][0-9]{0,8}", number):
            raise HTTPException(404, "no such pull request")
        return int(number)

    @app.post(base + "/pulls", status_code=201)
    def post_pull(found=Depends(can_write), sent=Depends(json_body(NewPull, can_write))):
        return open_pull(*at(found), **sent.model_dump())

    @app.get(base + "/pulls")
    def get_pulls(request: Request, found=Depends(can_read)):
        before = request.query_params.get("before")
        if before is not None and not re.fullmatch("[1-9][0-9]{0,8}", before):
            raise HTTPException(422, "before: the number of a pull request")
        state = request.query_params.get("state", "open")
        return list_pulls(*at(found), state=state, before=before and int(before))

    @app.get(base + "/pulls/{number}")
    def get_pull(found=Depends(can_read), number=Depends(numbered)):
        return show_pull(*at(found), number=number)

    @app.get(base + "/pulls/{number}/commits")
    def get_commits(found=Depends(can_read), number=Depends(numbered)):
        return pull_commits(*at(found), number=number)

    @app.get(base + "/pulls/{number}/diff")
    def get_diff(found=Depends(can_read), number=Depends(numbered)):
        patch = pull_diff(*at(found), number=number)
        return Response(patch, media_type="application/octet-stream")

    @app.get(base + "/pulls/{number}/comments")
    def get_comments(found=Depends(can_read), number=Depends(numbered)):
        return list_comments(*at(found), number=number)

    @app.post(base + "/pulls/{number}/comments", status_code=201)
    def post_comment(
        found=Depends(can_read), number=Depends(numbered),
        sent=Depends(json_body(NewComment, can_read)),
    ):
        return add_comment(*at(found), number=number, **sent.model_dump())

    @app.post(base + "/pulls/{number}/reviews", status_code=201)
    def post_review(
        found=Depends(can_write), number=Depends(numbered),
        sent=Depends(json_body(NewReview, can_write)),
    ):
        return add_review(*at(found), number=number, **sent.model_dump())

    @app.post(base + "/pulls/{number}/merge")
    def post_merge(
        found=Depends(can_write), number=Depends(numbered),
        sent=Depends(json_body(Head, can_write)),
    ):
        return merge_pull(*at(found), number=number, head=sent.head)

    @app.post(base + "/pulls/{number}/close", status_code=204)
    def post_close(found=Depends(can_read), number=Depends(numbered)):
        close_pull(*at(found), number=number)
        return Response(status_code=204)

    @app.post(base + "/commits/{commit}/checks", status_code=201)
    def post_check(
        commit: str, found=Depends(can_admin), sent=Depends(json_body(NewCheck, can_admin))
    ):
        return add_check(*at(found), commit=commit, name=sent.name, state=sent.state)

    @app.get(base + "/protection")
    def get_protection(found=Depends(can_read)):
        return show_protection(*at(found))

    @app.put(base + "/protection", status_code=204)
    def put_protection(
        found=Depends(can_admin), sent=Depends(json_body(NewProtection, can_admin))
    ):
        set_protection(*at(found), **sent.model_dump())
        return Response(status_code=204)
