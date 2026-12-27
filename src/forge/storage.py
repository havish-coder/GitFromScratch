"""The repos on the server's disk: <root>/repos/<id>, each laid out like a .tgit folder.

Files only: no HTTP, no database. Invariant: a branch only ever names a commit whose whole
history is stored, because objects are written first and the branch moves last.
"""

import os
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from tgit import refs, transfer
from tgit.history import walk
from tgit.repo import Busy, TgitError, fold

MIB = 1024 * 1024
# Both are read at call time.
LIMITS = transfer.Limits(stream=100 * MIB, object=50 * MIB, total=1024 * MIB, count=200_000)
WAIT = 5  # seconds a push waits for a branch that another push holds
MAX_BRANCH = 200  # characters: Windows limits a path, and refs.py is slow on many parts


class Rejected(Exception):
    """A request that no longer fits what the branches hold. Nothing was moved."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class BadBranch(TgitError):
    """A name that can't be a branch: the sender's mistake, not damage in our files."""


class Storage:
    def __init__(self, root):
        self.root = Path(root)

    def folder(self, repo_id):
        return self.root / "repos" / str(int(repo_id))  # a number can't leave the folder

    def create(self, repo_id):
        """Lay out an empty repo. A folder that holds objects or branches is left alone."""
        repo = self.folder(repo_id)
        parts = ("objects", "refs/heads")
        if any(path.is_file() for part in parts for path in (repo / part).rglob("*")):
            raise TgitError(f"not empty: {repo}")  # before anything is made
        for part in parts:
            (repo / part).mkdir(parents=True, exist_ok=True)
        (repo / "HEAD").write_bytes(b"ref: refs/heads/main\n")

    def clean_up(self):
        """Remove what a crash left. Only safe while no push runs: at start-up."""
        for repo in (self.root / "repos").glob("*"):
            # No branch may end in .lock, and temp files sit only beside objects.
            for pattern in ("HEAD.lock", "refs/**/*.lock", "objects/??/tmp_obj_*"):
                for path in repo.glob(pattern):
                    path.unlink()
            # A crash can leave empty "a/b/" folders, which would block a later branch "a".
            heads = repo / "refs" / "heads"
            for folder, _, _ in os.walk(heads, topdown=False):  # inner folders first
                if Path(folder) != heads:
                    with suppress(OSError):  # it holds a branch
                        os.rmdir(folder)

    def ids(self):
        """The ids of all repos on disk."""
        return [int(path.name) for path in (self.root / "repos").glob("*") if path.name.isdecimal()]

    @contextmanager
    def hold(self, repo_id, *branches):
        """Lock the branches in this order; yield {name: (commit or None, move)}.

        Everybody names main first, so no two can each hold what the other waits for.
        """
        repo, held = self.folder(repo_id), {}
        with ExitStack() as locks:
            for name in branches:
                try:
                    held[name] = locks.enter_context(refs.hold_branch(repo, name, wait=WAIT))
                except Busy:
                    raise
                except TgitError as error:  # as in push: another branch took its place
                    raise Busy(str(error)) from error
            yield held

    def refs(self, repo_id):
        repo = self.folder(repo_id)
        return {"head": refs.read_head(repo)[0], "branches": refs.branches(repo)}

    def fetch(self, repo_id, wants, haves):
        """An iterator over the stream. Every refusal happens here, before it is returned."""
        repo = self.folder(repo_id)
        tips = set(refs.branches(repo).values())
        if not set(wants) <= tips:  # only an older commit costs a walk through the history
            reached = transfer.reachable(repo, tips)
            if any(reached.get(want) != "commit" for want in wants):
                raise Rejected("fetch first")
        return transfer.pack(repo, transfer.missing(repo, wants, haves))

    def push(self, repo_id, file, branch, old, new, force, record):
        """Move `branch` from `old` to `new` (None: not there), or raise and move nothing.

        record(current) is entered just before the move and left just after it, so the
        caller's log row is committed only if the branch moved. `current` is where it is.
        """
        repo = self.folder(repo_id)
        _check_name(repo, branch)  # before any object is received
        if new is None:
            if file.read(1):
                raise transfer.BadStream("a delete has no objects")
        else:
            transfer.receive(repo, file, [new], refs.branches(repo).values(), LIMITS)
        # Two fixed hashes, so the answer can't change: ask before the lock, not under it.
        forward = force or old is None or new is None
        forward = forward or any(oid == old for oid, _ in walk(repo, new))
        try:
            with refs.hold_branch(repo, branch, wait=WAIT) as (current, move):
                if current != old:  # compare and move under one lock: no push is lost
                    raise Rejected("fetch first")
                if not forward:
                    raise Rejected("non-fast-forward")
                if new is None and refs.read_head(repo)[0] == branch:
                    raise Rejected("current branch")
                if old != new:
                    with record(current):
                        move(new)
        except Busy:
            raise
        except TgitError as error:
            _check_name(repo, branch)  # another push may have taken the name's place
            # The name is fine now: `a` and `a/b` met halfway. Nothing moved, and the
            # next try gets the real reason.
            raise Busy(str(error)) from error


def _check_name(repo, branch):
    """Raise BadBranch unless `branch` exists or could be created."""
    if len(branch) > MAX_BRANCH:  # first: the checks below are slow on a huge name
        raise BadBranch(f"a branch name has at most {MAX_BRANCH} characters")
    if branch in refs.branches(repo):  # outside the `try`: damaged files are not BadBranch
        return
    if fold(branch.split("/")[0]) == "head":  # no client could keep it beside origin/HEAD
        raise BadBranch(f"a branch can't be named '{branch}'")
    try:
        refs.check_new_branch(repo, branch)
    except TgitError as error:
        if branch not in refs.branches(repo):  # else it was made this very moment
            raise BadBranch(str(error)) from None
