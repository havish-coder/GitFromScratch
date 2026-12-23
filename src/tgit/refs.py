"""Branches and HEAD.

A branch is a file under refs/heads holding one commit hash. HEAD names a branch, or holds
a hash itself ("detached"). Invariant: a ref only ever names a commit already stored.
"""

import ntpath
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path

from tgit.objects import require
from tgit.repo import (
    TgitError,
    fold,
    locked,
    read_file,
    refuse_unfinished_switch,
    retried,
)

HEADS = "refs/heads/"
FULL_HASH = "[0-9a-f]{40}"


# --- names ---------------------------------------------------------------------


def check_branch_name(name):
    """Raise unless Git accepts `name`, Windows can hold it and it can't be mistaken."""
    if (
        name in ("@", "HEAD")
        or name.startswith(("-", "refs/", "heads/"))
        or re.fullmatch(FULL_HASH, name.lower())
        or ".." in name
        or "@{" in name
        or re.search(r"[\x00-\x20\x7f~^:?*\[\\\ud800-\udfff]", name)  # last: not Unicode
        or any(
            not part
            or part.startswith(".")
            or part.lower().endswith(".lock")
            or ntpath.isreserved(part)
            for part in name.split("/")
        )
    ):
        raise TgitError(f"'{name}' is not a valid branch name")


def _prefixes(name):
    """The folders of a branch name and the name itself: "a/b" gives "a" and "a/b"."""
    parts = name.split("/")
    return ["/".join(parts[:end]) for end in range(1, len(parts) + 1)]


def _check_spelling(name, others):
    """Windows ignores case, so no part of `name` may differ only in case from another's."""
    known = {fold(prefix): prefix for other in others for prefix in _prefixes(other)}
    for prefix in _prefixes(name):
        if known.get(fold(prefix), prefix) != prefix:
            raise TgitError(f"'{name}' differs only in case from '{known[fold(prefix)]}'")


# --- reading -------------------------------------------------------------------


def _refuse_packed_refs(repo):
    if (repo / "packed-refs").exists():
        raise TgitError("packed-refs is not supported")


def branches(repo):
    """{name: commit hash} for every branch, in byte order of the names.

    If something disappears during the listing, all of it is read again: a branch may only
    be reported missing if a whole listing didn't have it.
    """
    _refuse_packed_refs(repo)
    heads = repo / "refs" / "heads"
    for _ in range(50):
        try:
            return retried(lambda: _list_branches(heads), heads)
        except FileNotFoundError:
            time.sleep(0.01)
    return _list_branches(heads)


def _list_branches(heads):
    found = {}
    for folder, _, files in os.walk(heads, onerror=_fail):
        for file in files:
            if file.endswith(".lock"):
                continue
            path = Path(folder, file)
            match = re.fullmatch(b"(%s)\n" % FULL_HASH.encode(), read_file(path))
            if not match:
                raise TgitError(f"bad ref file: {path}")
            found[path.relative_to(heads).as_posix()] = match[1].decode()
    return dict(sorted(found.items()))


def _fail(error):
    raise error  # os.walk would otherwise skip the folder without a word


def read_head(repo):
    """(branch, commit): branch is None when detached, commit is None when unborn."""
    _refuse_packed_refs(repo)
    data = read_file(repo / "HEAD")
    if re.fullmatch(b"%s\n" % FULL_HASH.encode(), data):
        return None, data[:-1].decode()
    prefix = b"ref: " + HEADS.encode()
    if not data.startswith(prefix) or not data.endswith(b"\n"):
        raise TgitError("bad HEAD file")
    name = data[len(prefix) : -1].decode("utf-8")
    check_branch_name(name)  # before any path is built from it
    existing = branches(repo)
    _check_spelling(name, existing)  # else MAIN would look unborn and then overwrite main
    return name, existing.get(name)


def _objects_starting(repo, prefix):
    """Names of the stored objects that begin with `prefix` (at least 2 hex digits)."""
    folder = repo / "objects" / prefix[:2]
    names = os.listdir(folder) if folder.is_dir() else []
    return [
        prefix[:2] + name
        for name in names
        if re.fullmatch("[0-9a-f]{38}", name) and name.startswith(prefix[2:])
    ]


def short_hash(repo, oid):
    """The first 7 digits, or as many more as it takes to match no other object."""
    others = [other for other in _objects_starting(repo, oid[:2]) if other != oid]
    length = 7
    while any(other.startswith(oid[:length]) for other in others):
        length += 1
    return oid[:length]


def resolve(repo, text):
    """The one commit `text` names: HEAD, a branch, a full hash or 4+ digits of one."""
    if text == "HEAD":
        branch, oid = read_head(repo)
        if oid is None:
            raise TgitError(f"not a valid object name: '{branch}'")
    else:
        existing = branches(repo)
        is_hex = re.fullmatch("[0-9a-fA-F]{4,40}", text)
        found = _objects_starting(repo, text.lower()) if is_hex else []
        if text in existing and not (len(text) == 40 and found):  # a full hash wins
            found.append(existing[text])
        if not found:
            raise TgitError(f"not a valid object name: '{text}'")
        if len(found) > 1:
            raise TgitError(f"'{text}' is ambiguous")
        oid = found[0]
    require(repo, oid, "commit")
    return oid


# --- writing -------------------------------------------------------------------


def _branch_path(repo, name):
    return repo / "refs" / "heads" / name


def _line(oid):
    return oid.encode() + b"\n"


def _check_room(repo, name):
    """Raise unless refs/heads can hold `name` beside what is already there."""
    existing = branches(repo)
    head = read_head(repo)[0]  # an unborn branch has no file yet, but has a spelling
    _check_spelling(name, [*existing, head] if head else existing)
    for other in existing:
        if other.startswith(name + "/") or name.startswith(other + "/"):
            raise TgitError(f"cannot create '{name}': '{other}' exists")


def check_new_branch(repo, name):
    """Raise unless `name` can become a new branch."""
    check_branch_name(name)
    if name in branches(repo):
        raise TgitError(f"a branch named '{name}' already exists")
    _check_room(repo, name)


def set_branch(repo, name, oid, create=False):
    """Point branch `name` at `oid`, a stored commit. `create` refuses an existing one."""
    check_branch_name(name)  # before any path is built from it
    check = check_new_branch if create else _check_room
    check(repo, name)  # a clash is reported before the lock makes any folder
    with locked(_branch_path(repo, name)) as replace:
        check(repo, name)  # again: the answer may have changed before we held the lock
        replace(_line(oid))


def delete_branch(repo, name, merged):
    """Delete branch `name` and return its commit, only if HEAD's history holds that commit.

    merged(head, commit) answers that; it is passed in because history.py imports this
    module. HEAD, its branch and `name` stay locked from the question to the deletion, so
    the answer can't go stale.
    """
    check_branch_name(name)  # before any path is built from it
    path = _branch_path(repo, name)
    with locked_tip(repo) as (current, head, _):
        refuse_unfinished_switch(repo)
        if name == current:  # before locking it: locked_tip holds that lock already
            raise TgitError(f"cannot delete branch '{name}': it is checked out")
        if name not in branches(repo):  # exact spelling: the file system would ignore case
            raise TgitError(f"branch '{name}' not found")
        with locked(path):
            oid = branches(repo).get(name)
            if oid is None:
                raise TgitError(f"branch '{name}' not found")
            if head is None or not merged(head, oid):
                raise TgitError(f"the branch '{name}' is not fully merged")
            retried(path.unlink, path)
    _remove_empty_folders(path.parent, repo / "refs" / "heads")  # the lock file is gone now
    return oid


def _remove_empty_folders(folder, top):
    """Remove `folder` and its parents below `top`, up to the first that holds something."""
    while folder != top:
        try:
            folder.rmdir()
        except OSError:  # it holds something, or a program holds it: the branch is gone anyway
            return
        folder = folder.parent


@contextmanager
def locked_branch(repo, name):
    """Lock the existing branch `name` and yield its commit, which can't move meanwhile."""
    with locked(_branch_path(repo, name)):
        oid = branches(repo).get(name)
        if oid is None:
            raise TgitError(f"branch '{name}' is gone")
        yield oid


def _drop_leftover_merge(repo):
    from tgit.history import drop_leftover_merge  # here, as history.py imports this module

    drop_leftover_merge(repo)


@contextmanager
def locked_tip(repo):
    """Lock HEAD, then its branch, and yield (branch, commit, move).

    Neither can change during the block, so `commit` is still the tip when move(new)
    replaces it. move() first removes what a finished merge left behind.
    """

    def moving(replace):
        def move(new):
            _drop_leftover_merge(repo)
            replace(_line(new))

        return move

    with locked(repo / "HEAD") as replace_head:
        branch, oid = read_head(repo)
        if branch is None:
            yield None, oid, moving(replace_head)
            return
        with locked(_branch_path(repo, branch)) as replace:
            oid = read_head(repo)[1]  # read again, now that the branch can't move
            yield branch, oid, moving(replace)


def update_ref(repo, ref, oid):
    """Point HEAD (through to its branch) or refs/heads/<name> at a stored commit."""
    refuse_unfinished_switch(repo)
    oid = oid.lower()
    require(repo, oid, "commit")
    if ref == "HEAD":
        with locked_tip(repo) as (_, _, move):
            move(oid)
    elif ref.startswith(HEADS):
        name = ref[len(HEADS) :]
        with locked(repo / "HEAD"):  # so that `name` can't become HEAD's branch meanwhile
            if name == read_head(repo)[0]:
                _drop_leftover_merge(repo)
            set_branch(repo, name, oid)
    else:
        raise TgitError(f"only HEAD and refs/heads/<name> can be updated, not '{ref}'")
