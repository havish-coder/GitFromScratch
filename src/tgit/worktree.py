"""The working folder: `status`, `switch` and `checkout`.

Four snapshots, each a {path: blob hash}: HEAD's commit (H), the index (I), the folder (W,
hashed now; stored times and sizes are never trusted) and the commit switched to (T).
Invariant: a file is replaced or removed only if it holds what H and I hold for its path,
and that blob is stored. The plan is checked before the first change. A switch that stops
halfway leaves a marker, and running it again finishes it, once any file it then lists is
moved away. Two gaps: a program that holds a file open and allows deleting can still write
to it after the check, and a commit with names that are short 8.3 aliases of each other
(which only a hostile one has) stops halfway and can't be finished, only given up.
"""

import os
import re
import stat
import tempfile
from contextlib import nullcontext
from pathlib import Path

from tgit.history import read_commit, subject
from tgit.index import (
    check_path,
    check_paths,
    folders,
    index_bytes,
    is_repository,
    new_entry,
    quote,
    read_index,
)
from tgit.objects import (
    FILE_MODE,
    FOLDER_MODE,
    hash_object,
    parse_tree,
    read_object,
    require,
    tree_content,
)
from tgit.refs import (
    HEADS,
    branches,
    check_new_branch,
    locked_branch,
    read_head,
    resolve,
    set_branch,
    short_hash,
)
from tgit.repo import (
    TgitError,
    fold,
    locked,
    refuse_unfinished_switch,
    retried,
    switching_marker,
    unfinished_switch,
)

LONGEST_PATH = 259  # Windows' limit without opting into long paths


def _hash(file):
    return hash_object("blob", file.read_bytes())


def _low(path):
    """Two paths with the same value here are one file to Windows."""
    return fold(path.decode("utf-8"))


# --- reading the snapshots -----------------------------------------------------


def tree_files(repo, tree):
    """{path: blob hash} for every file of a tree. A tree may come from anyone, so any name
    or mode that can't safely become a file is fatal. A loop, so depth has no limit."""
    files = {}
    pending = [(tree, b"")]
    while pending:
        oid, prefix = pending.pop()
        kind, data = read_object(repo, oid)
        if kind != "tree":
            raise TgitError(f"{oid} is a {kind}, not a tree")
        entries = list(parse_tree(data))
        names = {name for _, name, _ in entries}
        if tree_content(entries) != data or len(names) != len(entries):
            raise TgitError(f"unsupported tree {oid}: bad order or repeated name")
        for mode, name, child in entries:
            if b"/" in name:
                raise TgitError(f"unsupported tree {oid}: a name holds '/'")
            check_path(name)
            if mode == FOLDER_MODE:
                pending.append((child, prefix + name + b"/"))
            elif mode == FILE_MODE:
                files[prefix + name] = child
            else:
                raise TgitError(f"unsupported tree {oid}: mode {mode.decode()}")
    check_paths(files)
    return files


def commit_files(repo, oid):
    """The files of commit `oid`; none for an unborn branch."""
    return {} if oid is None else tree_files(repo, read_commit(repo, oid).tree)


def scan(repo, tracked):
    """{path: file} for everything in the folder, spelled as `tracked` spells it where only
    case differs. Another repository with nothing tracked in it is one entry, "name/".
    Links and junctions are fatal and never followed."""
    spelled = {_low(name): name for path in tracked for name in (*folders(path), path)}
    tracked_folders = {folder for path in tracked for folder in folders(path)}
    found = {}
    pending = [(repo.parent, b"")]
    while pending:
        folder, prefix = pending.pop()
        with os.scandir(folder) as listing:
            children = list(listing)
        seen = set()
        for child in children:
            if fold(child.name) in seen:  # one key in `found` would hide the other file
                raise TgitError(f"two names in {folder} differ only in case: {child.name!r}")
            seen.add(fold(child.name))
            if child.name.lower() in (".git", ".tgit"):
                continue
            check_path(child.name.encode("utf-8"))
            name = prefix + child.name.encode("utf-8")
            name = spelled.get(_low(name), name)
            path = folder / child.name
            if child.is_symlink() or child.is_junction():
                raise TgitError(f"symlinks and junctions are not supported: {path}")
            if not child.is_dir(follow_symlinks=False):
                found[name] = path
            elif name not in tracked_folders and is_repository(path):
                found[name + b"/"] = path
            else:
                pending.append((path, name + b"/"))
    return found


# --- status --------------------------------------------------------------------


def status(repo):
    """[(code, path)] as `git status --porcelain` lists them: tracked paths, then untracked
    ones, each in byte order. The first letter is H to I, the second I to W."""
    index = {path: entry.oid for path, entry in read_index(repo).items()}
    head = commit_files(repo, read_head(repo)[1])
    disk = scan(repo, index)

    rows = []
    for path in sorted(head.keys() | index.keys()):
        h, i = head.get(path), index.get(path)
        staged = " " if h == i else "A" if h is None else "D" if i is None else "M"
        unstaged = " "
        if i is not None:
            unstaged = "D" if path not in disk else " " if _hash(disk[path]) == i else "M"
        if staged + unstaged != "  ":
            rows.append((staged + unstaged, path))

    tracked = {_low(folder) for path in index for folder in folders(path)}
    untracked = set()
    for path in disk.keys() - index.keys():
        if any(folder in index for folder in folders(path)):
            continue  # a tracked file is now a folder: Git shows only that it is gone
        # Show the topmost folder holding nothing tracked, else the file itself.
        new_folders = (f + b"/" for f in folders(path) if _low(f) not in tracked)
        untracked.add(next(new_folders, path))
    return rows + [("??", path) for path in sorted(untracked)]


# --- switch: decide ------------------------------------------------------------


class _UserFile(TgitError):
    """Something was saved at a path while the switch was changing it."""


def _refuse(paths, unfinished=False):
    """`unfinished`: this run is to finish a stopped switch, when nothing can be committed."""
    listed = "".join(f"\t{quote(path).decode()}\n" for path in sorted(paths))
    advice = "Commit or move them first."
    if unfinished:
        advice = (
            "An earlier run stopped halfway: move them out of the project, "
            "then run the same command again."
        )
    raise TgitError(f"switching would lose work, so nothing was changed:\n{listed}{advice}")


def plan(head, target, index, disk, cwd, unfinished):
    """(removes, writes, adopted): the paths to delete, {path: blob} to write, and
    {path: blob} whose file already holds that blob, so only the index takes it.

    For each path, with W the file on disk, the first row that fits:

        H = T                     leave it
        I = T                     leave it (but refuse an untracked file where T has none)
        I = H, W = T              adopt: the index takes T, the file stays
        I = H, W = I or no file   delete or write the file, and the index takes T
        anything else             refuse

    A write is still refused if a file or folder that stays is at, under or above its path
    (in any case), or if it would turn the current folder into a file.
    `cwd` is the current folder, relative to the root and folded. `unfinished` only changes
    the advice in a refusal. Changes nothing.
    """
    removes, writes, adopted, refused = [], {}, {}, set()
    for path in sorted(head.keys() | target.keys() | index.keys()):
        h, t, i = head.get(path), target.get(path), index.get(path)
        if h == t:
            continue
        if i == t and not (i is None and path in disk):
            continue
        w = _hash(disk[path]) if path in disk else None
        if i == h and w is not None and w == t:
            adopted[path] = t
        elif i == h and (w is None or w == i):
            if t is None:
                removes.append(path)
            else:
                writes[path] = t
        else:
            refused.add(path)

    # Nothing that stays may sit at, under or above a path about to be written.
    kept = {p.rstrip(b"/") for p in (disk.keys() | index.keys()) - set(removes) - writes.keys()}
    kept_files = {_low(path) for path in kept}
    spellings = {_low(name): name for path in kept for name in (*folders(path), path)}
    for path in writes:
        taken = _low(path) in spellings  # a file or a folder stays here
        below_a_file = any(_low(f) in kept_files for f in folders(path))
        other_case = any(spellings.get(_low(f), f) != f for f in folders(path))
        if taken or below_a_file or other_case:
            refused.add(path)
    if refused:
        _refuse(refused, unfinished)
    for path in writes:
        if f"{cwd}/".startswith(_low(path) + "/"):
            raise TgitError(
                f"the current folder has to become the file {quote(path).decode()}, so nothing "
                "was changed: run this from the top folder."
            )
    check_paths((index.keys() - set(removes)) | writes.keys() | adopted.keys())
    return removes, writes, adopted


def _check_disk(repo, index, removes, writes, adopted, disk, unfinished):
    """The last checks that need the disk or the store, all before anything changes."""
    for path in (*removes, *writes):
        full = repo.parent / path.decode("utf-8")
        # A junction or a short 8.3 name would make this path mean some other file.
        if fold(os.path.realpath(full)) != fold(str(full)) or len(str(full)) > LONGEST_PATH:
            raise TgitError(f"unsupported path: {full}")
    for path in writes:
        full = repo.parent / path.decode("utf-8")
        # The scan doesn't list what is inside .git or .tgit, so look before clearing.
        if full.is_dir() and any(
            name.lower() in (".git", ".tgit")
            for _, names, files in os.walk(full)
            for name in (*names, *files)
        ):
            _refuse([path], unfinished)
    old = {index[path] for path in (*removes, *writes) if path in disk}
    for oid in old | set(writes.values()) | set(adopted.values()):
        require(repo, oid, "blob")
    for path in (*removes, *writes):
        if path in disk:
            try:
                os.rename(disk[path], disk[path])  # fails while another program holds it
            except OSError:
                raise TgitError(
                    f"{quote(path).decode()} is in use by another program; nothing was changed"
                ) from None


# --- switch: do ----------------------------------------------------------------


def _take_away(repo, file, oid):
    """Delete `file` if it holds blob `oid`. It is first renamed into .tgit and hashed
    there, so a save made under its own name up to that moment is seen. Anything else goes
    back, never over a newer file; if it can't, it stays in .tgit."""
    aside = repo / f"tmp_{os.urandom(8).hex()}"
    os.rename(file, aside)
    try:
        if _hash(aside) != oid:
            raise _UserFile("the file changed while switching")
    except BaseException:
        try:
            os.rename(aside, file)
        except OSError:
            raise _UserFile(
                f"{file} changed while switching; what was there is kept at {aside}"
            ) from None
        raise
    os.chmod(aside, stat.S_IREAD | stat.S_IWRITE)  # Windows won't delete a read-only file
    os.unlink(aside)


def _write_file(repo, file, data, old):
    """Put `data` at `file`, taking away the blob `old` if there is one. The rename fails
    if any file is there, so nothing is ever overwritten."""
    if file.is_dir():
        for folder, _, _ in os.walk(file, topdown=False):
            os.rmdir(folder)  # refuses a folder that holds anything
    file.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix="tmp_", dir=repo)
    try:
        with os.fdopen(handle, "wb") as f:
            f.write(data)
        if old is not None:
            _take_away(repo, file, old)
        try:
            os.rename(temp, file)
        except FileExistsError:
            raise _UserFile("a new file appeared there while switching") from None
    finally:
        Path(temp).unlink(missing_ok=True)


def _apply(repo, entries, changes, disk, going_to, head_line, write_index, write_head):
    """Carry out a checked plan: files, then the index, then HEAD (`head_line`, or None to
    leave it). The marker is there from the first change until HEAD is written, so however
    this stops, tgit knows, and running the same command again finishes the job."""
    removes, writes, adopted = changes
    new = {path: entry._replace(size=0) for path, entry in entries.items()}
    marker = switching_marker(repo)
    if removes or writes or adopted:
        try:
            with locked(marker) as replace:
                replace(going_to.encode("utf-8") + b"\n")
        except KeyboardInterrupt:
            raise TgitError(
                "stopped at the start: interrupted. No file was changed; "
                "run the same command again to finish."
            ) from None
    at = "index"
    try:
        # Removals first: README must be gone before readme can be written.
        for path in removes:
            at = quote(path).decode()
            if path in disk:
                _take_away(repo, disk[path], entries[path].oid)
            del new[path]
        for folder in sorted({f for p in removes for f in folders(p)}, reverse=True):
            try:
                os.rmdir(repo.parent / folder.decode("utf-8"))
            except OSError:
                pass  # still holds something
        # A long name written first could take "name~1" as its 8.3 alias.
        for path in sorted(writes, key=lambda p: (not re.search(rb"~[0-9]", p), p)):
            at = quote(path).decode()
            file = repo.parent / path.decode("utf-8")
            old = entries[path].oid if path in disk else None
            _write_file(repo, file, read_object(repo, writes[path])[1], old)
            new[path] = new_entry(file, writes[path])
        for path, oid in adopted.items():
            at = quote(path).decode()
            new[path] = new_entry(disk[path], oid)
        at = "index"
        if removes or writes or adopted:
            write_index(index_bytes(new))
        at = "HEAD"
        if head_line:
            write_head(head_line)
        at = marker.name
        retried(lambda: marker.unlink(missing_ok=True), marker)
    except (Exception, KeyboardInterrupt) as e:
        first = ""
        if isinstance(e, _UserFile):
            first = f"move your version of {at} out of the project, then "
        raise TgitError(
            f"stopped halfway at {at}: {str(e) or 'interrupted'}. "
            f"Your work is safe: {first}run the same command again to finish."
        ) from e


def _kept_changes(target, index, disk, changed):
    """[(letter, path)]: how the index and folder will differ from the commit switched to.
    Paths in `changed` will be equal to it."""
    kept = []
    for path in sorted((target.keys() | index.keys()) - changed):
        t, i = target.get(path), index.get(path)
        if t is not None and (i is None or path not in disk):
            kept.append(("D", path))
        elif path not in disk:
            continue  # gone from both the commit and the folder
        elif t is None:
            kept.append(("A", path))
        elif not t == i == _hash(disk[path]):
            kept.append(("M", path))
    return kept


def _position(repo, oid):
    return f"{short_hash(repo, oid)} {subject(read_commit(repo, oid).message)}"


def switch(repo, cwd, name, create=False, detach=False):
    """Move HEAD to branch `name` (with `detach`, also to any commit) and bring the index
    and folder along; with `create`, start branch `name` here. Returns (messages, kept
    changes).

    The locks on the index and HEAD are taken before anything is read, and the target
    branch is locked too, so none of the three can move. HEAD is written last.
    """
    repo = Path(os.path.realpath(repo))
    try:
        here = Path(os.path.realpath(cwd)).relative_to(repo.parent).as_posix()
    except ValueError:  # reached through a junction that leads elsewhere
        raise TgitError("the current folder is outside the repository") from None
    here = fold(here)

    with locked(repo / "index") as write_index, locked(repo / "HEAD") as write_head:
        branch, old = read_head(repo)
        if create:
            refuse_unfinished_switch(repo)
            check_new_branch(repo, name)
            if old:
                set_branch(repo, name, old, create=True)
            write_head(f"ref: {HEADS}{name}\n".encode("utf-8"))
            return [f"Switched to a new branch '{name}'"], []

        existing = branches(repo)
        stay = detach and name == "HEAD" and old is not None
        if stay:
            new_branch = branch
        elif name in existing:  # a branch wins over a short hash of the same spelling
            new_branch = name
        elif detach:
            new_branch = None
        else:
            raise TgitError(f"no branch named '{name}' (to look at a commit, use checkout)")

        with locked_branch(repo, new_branch) if new_branch else nullcontext() as tip:
            new = tip or (old if stay else resolve(repo, name))
            going_to = new_branch or new
            refuse_unfinished_switch(repo, going_to)
            unfinished = unfinished_switch(repo) is not None
            entries = read_index(repo)
            index = {path: entry.oid for path, entry in entries.items()}
            head, target = commit_files(repo, old), commit_files(repo, new)
            disk = scan(repo, index)
            removes, writes, adopted = plan(head, target, index, disk, here, unfinished)
            _check_disk(repo, index, removes, writes, adopted, disk, unfinished)

            # Everything to report is read now: after the first change nothing may fail.
            kept = _kept_changes(target, index, disk, {*removes, *writes, *adopted})
            messages = []
            if branch is None and old != new:
                messages.append(f"Previous HEAD position was {_position(repo, old)}")
            head_line = None
            if not stay:
                if new_branch is None:
                    messages.append(f"HEAD is now at {_position(repo, new)}")
                    head_line = f"{new}\n".encode("utf-8")
                else:
                    already = new_branch == branch
                    verb = "Already on" if already else "Switched to branch"
                    messages.append(f"{verb} '{name}'")
                    head_line = f"ref: {HEADS}{new_branch}\n".encode("utf-8")

            changes = (removes, writes, adopted)
            _apply(repo, entries, changes, disk, going_to, head_line, write_index, write_head)
    return messages, kept
