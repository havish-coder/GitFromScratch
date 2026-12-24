"""Creating and finding the .tgit folder, and replacing files in it safely."""

import os
import time
from contextlib import contextmanager, suppress
from pathlib import Path


UNLOCK_WAIT = 5  # seconds to try to remove a lock that another program holds open


class TgitError(Exception):
    """An expected failure: the CLI prints it as `fatal: ...` with no traceback."""


class Busy(TgitError):
    """Someone else holds a lock that is needed."""


def init(folder):
    """Create .tgit in `folder`. Anything already there is left untouched."""
    repo = Path(folder) / ".tgit"
    (repo / "objects").mkdir(parents=True, exist_ok=True)
    (repo / "refs" / "heads").mkdir(parents=True, exist_ok=True)
    head = repo / "HEAD"
    if not head.exists():
        head.write_bytes(b"ref: refs/heads/main\n")
    return repo


def find_repo(start):
    """Return the nearest .tgit folder, looking at `start` and then each parent."""
    start = Path(start).absolute()
    for folder in (start, *start.parents):
        if (folder / ".tgit").is_dir():
            return folder / ".tgit"
    raise TgitError("not a tgit repository (or any parent folder): .tgit")


def fold(name):
    """Names that Windows takes for one file have the same fold (so do a few it keeps apart,
    which tgit then refuses to hold together). Lowered one character at a time: lowering a
    whole string gives a final "\u03a3" another form, which NTFS doesn't."""
    return "".join(char.lower() for char in name)


def lock_path(path):
    return path.with_name(path.name + ".lock")


def _create_lock(path, lock, wait):
    """Create `lock`, which must not exist yet, and its folder; return the open file."""
    deadline = time.monotonic() + wait
    lost = 0  # times the folder could not be made, or was gone again before the lock
    while True:
        try:
            # Windows denies both for a moment while an older folder or lock is going away.
            retried(lambda: path.parent.mkdir(parents=True, exist_ok=True), path.parent)
            try:  # only here does FileExistsError mean that another holds the lock
                return retried(lambda: open(lock, "xb"), lock)
            except FileExistsError:
                if time.monotonic() >= deadline:
                    raise Busy(f"{lock} exists: delete it if no tgit or git is running") from None
                lost = 0
        except (FileExistsError, FileNotFoundError, NotADirectoryError):
            # Another process removed the empty folder (try again), or a file is where a
            # folder must be (which stays so).
            lost += 1
            if lost == 50:
                raise TgitError(f"cannot create {lock}: is a file in the way?") from None
        time.sleep(0.01)


@contextmanager
def locked(path, wait=0):
    """Hold <path>.lock for the block, which may call replace(data) once to set `path`.

    Only one process can create the lock, and the rename is all or nothing, so `path` is
    always the whole old or the whole new file. Without the call, `path` is unchanged.
    If the lock is still another's after `wait` seconds, Busy is raised.
    """
    lock = lock_path(path)
    file = _create_lock(path, lock, wait)  # before the `try`: never delete another's lock
    mine = os.stat(lock)
    renamed = False

    def replace(data):
        nonlocal renamed
        with file:
            file.write(data)
        retried(rename, path)
        renamed = True

    def rename():
        if path.is_dir():  # left empty by an old branch such as <name>/x
            try:
                path.rmdir()
            except OSError:  # someone is just creating <name>/x
                raise TgitError(f"cannot write {path}: it is a folder in use") from None
        os.replace(lock, path)

    def unlock():
        if not renamed and lock.exists() and os.path.samestat(os.stat(lock), mine):
            os.unlink(lock)

    try:
        yield replace
    finally:
        file.close()
        # After the rename, a lock of this name is someone else's. Ctrl-C can land between
        # the rename and `renamed = True`, so make sure it is the file made above.
        # If it can't be removed, the block's own result still counts: raising here would
        # report a branch that has moved as a failure. The next command names the lock.
        with suppress(TgitError, FileNotFoundError):
            retried(unlock, lock, UNLOCK_WAIT)


def retried(action, path, wait=0.5):
    """action(), tried again for `wait` seconds while Windows denies access to `path`: most
    often another program holds it open for a moment."""
    deadline = time.monotonic() + wait
    while True:
        try:
            return action()
        except PermissionError:
            if time.monotonic() > deadline:
                raise TgitError(
                    f"{path} is in use by another program, read-only or protected"
                ) from None
            time.sleep(0.01)


def read_file(path):
    """The bytes of a file that another process may be replacing right now, perhaps by a
    folder: IsADirectoryError."""

    def read():
        try:
            return path.read_bytes()
        except PermissionError:  # Windows' answer for a folder, too
            if path.is_dir():
                raise IsADirectoryError(f"{path} is a folder") from None
            raise

    return retried(read, path)


# --- an unfinished command -----------------------------------------------------
# .tgit/SWITCHING exists from the first change of a switch, merge, merge --abort or reset
# until its last step is done. For a switch it holds the branch or commit being switched to
# (which has no spaces), otherwise the command itself. While it is there, the folder may be
# a mix of two commits, so nothing may be staged or committed (that could land on the wrong
# branch) and no branch may be moved by hand (the finished files would then match no
# commit).


def switching_marker(repo):
    return repo / "SWITCHING"


def unfinished_switch(repo):
    """The marker of a command that stopped halfway, or None."""
    try:
        data = read_file(switching_marker(repo))
    except FileNotFoundError:
        return None
    return data.decode("utf-8", "backslashreplace").removesuffix("\n")


def unfinished_text(marker):
    """What stopped halfway, and the exact command that finishes it."""
    words = marker.split()
    if words[:1] == ["merge"] and len(words) > 1:
        what = "merge abort" if words[1] == "--abort" else f"merge of {words[-1]}"
    elif words[:1] == ["pull"] and len(words) > 1:
        return f"pull of {words[1]} stopped halfway: finish it with `tgit pull`"
    elif words[:1] == ["reset"] and len(words) > 1:
        what = f"reset to {words[-1]}"
    else:
        return f"switch to {marker} stopped halfway: finish it with `tgit checkout {marker}`"
    return f"{what} stopped halfway: finish it with `tgit {marker}`"


def refuse_unfinished_switch(repo, going_to=None):
    """Raise if a command stopped halfway, unless its marker is `going_to`."""
    target = unfinished_switch(repo)
    if target not in (None, going_to):
        raise TgitError(
            f"a {unfinished_text(target)}\n"
            "(if it is still running, just wait for it; to give up instead, delete "
            f"{switching_marker(repo)} and look at `tgit status` before you commit)"
        )
