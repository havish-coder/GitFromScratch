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
    Busy,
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
        or name.startswith(("-", "refs/", "heads/", "remotes/"))  # Git reads these as paths
        or re.fullmatch(FULL_HASH, name.lower())
        or ".." in name
        or "@{" in name
        or re.search(r"[\x00-\x20\x7f~^:?*\[\\\ud800-\udfff]", name)  # last: not Unicode
        or any(
            not part
            or part.startswith(".")
            or part.lower().endswith(".lock")
            or ntpath.isreserved(part)
            or len(part.encode("utf-16-le")) > 500  # NTFS: 255 units, and 5 are for ".lock"
            for part in name.split("/")
        )
    ):
        raise TgitError(f"'{name}' is not a valid branch name")


def check_remote_name(name):
    """Raise unless `name` can be a remote's: one path part that no other ref name starts with."""
    check_branch_name(name)
    # Git looks for .tgit/<text> and refs/<text> first, so "heads/main" must not be a remote's.
    if "/" in name or re.fullmatch("refs|heads|tags|remotes|(.*_)?head", fold(name)):
        raise TgitError(f"'{name}' is not a valid remote name")


def _prefixes(name):
    """The folders of a branch name and the name itself: "a/b" gives "a" and "a/b"."""
    parts = name.split("/")
    return ["/".join(parts[:end]) for end in range(1, len(parts) + 1)]


class _Names:
    """The names of the refs in one folder, to ask whether another fits beside them. A
    question costs O(its parts), so many can be asked after one listing. Of the names in
    `also`, which have no file, only the spelling counts."""

    def __init__(self, names, also=()):
        self.names, self.folders = set(), {}  # folder: a name in it
        self.spelled = {fold(part): part for name in also for part in _prefixes(name)}
        for name in names:
            self.add(name)

    def add(self, name):
        *folders, _ = _prefixes(name)
        self.names.add(name)
        self.folders.update((folder, name) for folder in folders)
        self.spelled.update((fold(part), part) for part in _prefixes(name))

    def check(self, name):
        """Raise unless `name` can be a ref file here."""
        *folders, _ = parts = _prefixes(name)
        for part in parts:
            if (other := self.spelled.get(fold(part), part)) != part:
                raise TgitError(f"'{name}' differs only in case from '{other}'")
        clash = next((f for f in folders if f in self.names), self.folders.get(name))
        if clash:
            raise TgitError(f"cannot create '{name}': '{clash}' exists")


def _check_spelling(name, others):
    """Windows ignores case, so no part of `name` may differ only in case from another's."""
    _Names([], also=others).check(name)


# --- reading -------------------------------------------------------------------


def _refuse_packed_refs(repo):
    if (repo / "packed-refs").exists():
        raise TgitError("packed-refs is not supported")


def branches(repo):
    """{name: commit hash} for every branch, in byte order of the names."""
    return _listing(repo, repo / "refs" / "heads")


def _listing(repo, top):
    """{name: commit hash} for every ref file below `top`, in byte order of the names.

    If something disappears during the listing, all of it is read again: a branch may only
    be reported missing if a whole listing didn't have it.
    """
    _refuse_packed_refs(repo)
    for _ in range(50):
        try:
            return retried(lambda: _list_refs(top), top)
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
            time.sleep(0.01)
    return _list_refs(top)


def _list_refs(top):
    found = {}
    for folder, _, files in os.walk(top, onerror=_fail):
        for file in files:
            path = Path(folder, file)
            name = path.relative_to(top).as_posix()
            if file.endswith(".lock") or name == "HEAD":  # a remote's HEAD is no branch
                continue

            def read():
                try:
                    return path.read_bytes()
                except PermissionError:  # Windows' answer for a folder, too
                    if path.is_dir():  # `a` was deleted and `a/b` made since the listing
                        raise IsADirectoryError(path) from None
                    raise

            match = re.fullmatch(b"(%s)\n" % FULL_HASH.encode(), retried(read, path))
            if not match:
                raise TgitError(f"bad ref file: {path}")
            found[name] = match[1].decode()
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


# --- remotes -------------------------------------------------------------------
# What a remote had when last asked: refs/remotes/<remote>/<branch>, and in HEAD the name
# of its default branch. The names come from a server, so each is checked before a path is
# built from it.


def remotes(repo):
    """The names of the remotes that have a folder, sorted."""
    folder = repo / "refs" / "remotes"
    try:
        entries = retried(lambda: list(os.scandir(folder)), folder)
    except FileNotFoundError:
        return []
    return sorted(entry.name for entry in entries if entry.is_dir())


def _remote_folder(repo, remote):
    """refs/remotes/<remote>, for a name that is one path part and clashes with no other."""
    check_remote_name(remote)
    _check_spelling(remote, remotes(repo))
    return repo / "refs" / "remotes" / remote


def _check_remote_branch(name):
    check_branch_name(name)
    if fold(name.split("/")[0]) == "head":  # Windows: the same file as the remote's HEAD
        raise TgitError(f"'{name}' is not a valid branch name")


def remote_branches(repo, remote):
    """{name: commit hash} for the remote's branches, in byte order; HEAD is not one."""
    top = _remote_folder(repo, remote)
    if not top.exists():
        _refuse_packed_refs(repo)
        return {}
    return _listing(repo, top)


def set_remote_branch(repo, remote, name, oid):
    """Point the remote's branch `name` at `oid`, a stored commit."""
    top = _remote_folder(repo, remote)
    _check_remote_branch(name)
    require(repo, oid, "commit")  # before anything is made: a new remote gets a folder

    def check():
        _Names(remote_branches(repo, remote)).check(name)

    check()  # a clash is reported before the lock makes any folder
    with _locked_ref(top / name, top) as replace:
        check()
        replace(_line(oid))


def set_remote_branches(repo, remote, moves):
    """Move many of the remote's branches, {name: (its commit now or None, the new one)}.
    Return {name: TgitError} for those that stay; the others are moved all the same.

    The names are listed only once. What another process does meanwhile is caught under each
    branch's own lock, where the file must still hold the commit it had.
    """
    top = _remote_folder(repo, remote)
    names, stayed = _Names(remote_branches(repo, remote)), {}
    for name, (old, new) in moves.items():
        path = top / name
        try:
            _check_remote_branch(name)
            names.check(name)
            require(repo, new, "commit")
            with _locked_ref(path, top) as replace:
                now = read_file(path)[:-1].decode() if path.is_file() else None
                if now not in (old, new):
                    raise TgitError(f"'{remote}/{name}' was moved by another command meanwhile")
                replace(_line(new))
            names.add(name)
        except TgitError as e:
            stayed[name] = e
    return stayed


def drop_remote_branch(repo, remote, name):
    """Delete the remote's branch `name`, spelled exactly so; not there, nothing to do."""
    top = _remote_folder(repo, remote)
    _check_remote_branch(name)
    if name not in remote_branches(repo, remote):
        return
    path = top / name
    with _locked_ref(path, top):
        if name in remote_branches(repo, remote):
            retried(lambda: path.unlink(missing_ok=True), path)


def remote_head(repo, remote):
    """The branch name in the remote's HEAD, or None without that file."""
    path = _remote_folder(repo, remote) / "HEAD"
    try:
        data = read_file(path)
    except FileNotFoundError:
        return None
    start = f"ref: refs/remotes/{remote}/"
    name = data[len(start.encode()) : -1].decode("utf-8", "replace")
    if data != f"{start}{name}\n".encode():
        raise TgitError(f"bad ref file: {path}")
    _check_remote_branch(name)
    return name


def set_remote_head(repo, remote, name):
    """Make the remote's HEAD name its branch `name`, which need not exist."""
    top = _remote_folder(repo, remote)
    _check_remote_branch(name)
    with _locked_ref(top / "HEAD", top) as replace:
        replace(f"ref: refs/remotes/{remote}/{name}\n".encode())


def remote_refs(repo):
    """[(name, hash, target)] for all of refs/remotes, in byte order of "<remote>/<branch>",
    which is not remote by remote: "origin-2/x" comes before "origin/x". `target` is what a
    HEAD names, else None. As in Git, a HEAD that names a missing branch is left out."""
    found = []
    for remote in remotes(repo):
        there = remote_branches(repo, remote)
        found += [(f"{remote}/{name}", oid, None) for name, oid in there.items()]
        head = remote_head(repo, remote)
        if head in there:
            found.append((f"{remote}/HEAD", there[head], f"{remote}/{head}"))
    return sorted(found)


# --- naming a commit -----------------------------------------------------------


def _find_ref(repo, text):
    """(full ref, hash) for a local branch, <remote>/<branch> or <remote> (through its
    HEAD), in that order; else None. Only spellings exactly as listed count."""
    local = branches(repo)
    if text in local:
        return HEADS + text, local[text]
    remote, slash, name = text.partition("/")
    if remote not in remotes(repo):  # before any path is built from `text`
        return None
    if not slash or name == "HEAD":
        name = remote_head(repo, remote)
    oid = remote_branches(repo, remote).get(name)
    return None if oid is None else (f"refs/remotes/{remote}/{name}", oid)


def full_ref(repo, text):
    """The full name of the ref that `text` stands for, or None. Hashes are not looked at:
    call resolve first to learn whether `text` is ambiguous."""
    found = _find_ref(repo, text)
    return found and found[0]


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
    """The one commit `text` names: HEAD, a branch (local or remote, see _find_ref), a full
    hash or 4+ digits of one."""
    if text == "HEAD":
        branch, oid = read_head(repo)
        if oid is None:
            raise TgitError(f"not a valid object name: '{branch}'")
    else:
        ref = _find_ref(repo, text)
        is_hex = re.fullmatch("[0-9a-fA-F]{4,40}", text)
        found = _objects_starting(repo, text.lower()) if is_hex else []
        if ref and not (len(text) == 40 and found):  # a full hash wins
            found.append(ref[1])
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
    _Names(existing, also=[head] if head else []).check(name)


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


@contextmanager
def locked_new_branch(repo, name):
    """Lock branch `name`, which must not exist yet, and yield create(commit), to be called
    at most once. For a caller that must hold every lock before its first change."""
    check_branch_name(name)  # before any path is built from it
    check_new_branch(repo, name)  # a clash is reported before the lock makes any folder
    with _locked_ref(_branch_path(repo, name), repo / "refs" / "heads") as replace:
        check_new_branch(repo, name)  # again: it may have been made meanwhile

        def create(oid):
            require(repo, oid, "commit")
            replace(_line(oid))

        yield create


def delete_branch(repo, name, merged):
    """Delete branch `name` and return its commit, only if merged(head, commit) says so.

    `head` is HEAD's commit, None if unborn. The question is passed in because history.py
    and config.py import this module. HEAD, its branch and `name` stay locked from the
    question to the deletion, so the answer can't go stale.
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
            if not merged(head, oid):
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
def _locked_ref(path, top, wait=0):
    """locked(path), then remove the folders below `top` that are left empty."""
    try:
        with locked(path, wait) as replace:
            yield replace
    finally:  # outside the `with`: the lock file is gone now
        _remove_empty_folders(path.parent, top)


@contextmanager
def hold_branch(repo, name, wait=0):
    """Lock branch `name`, which need not exist, and yield (commit or None, move).

    move(commit) sets it and move(None) deletes it; call it at most once. Waits up to
    `wait` seconds for a lock, then raises Busy. HEAD is locked only during the move, so
    that holding one branch doesn't block the others. Whether HEAD's branch may be deleted
    is for the caller to decide. The index and the folder are never looked at: it is meant
    for the server's repos, which have neither.
    """
    check_branch_name(name)  # before any path is built from it
    _check_room(repo, name)  # a clash is reported before the lock makes any folder
    path = _branch_path(repo, name)
    with _locked_ref(path, repo / "refs" / "heads", wait) as replace:
        _check_room(repo, name)  # again: the answer may have changed before we held the lock
        current = branches(repo).get(name)

        def move(new):
            if new is not None:
                require(repo, new, "commit")
            with locked(repo / "HEAD", wait):
                refuse_unfinished_switch(repo)
                if read_head(repo)[0] == name:
                    _drop_leftover_merge(repo)
                if new is not None:
                    if current is None:
                        # Only now is no other branch being made: `X/one` and `x/two` have
                        # locks of their own, but share a folder on Windows.
                        _check_room(repo, name)
                        _check_folder_case(repo / "refs" / "heads", name)
                    replace(_line(new))
                elif current is not None:
                    retried(path.unlink, path)

        yield current, move


def _check_folder_case(top, name):
    """Raise Busy if a folder for `name` exists in another case: another branch being made
    created it, and the listing would show our branch under that name."""
    folder = top
    for part in name.split("/")[:-1]:
        if part not in os.listdir(folder):
            raise Busy(f"another branch like '{name}' is being created: try again")
        folder = folder / part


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
