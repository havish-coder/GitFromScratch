"""The working folder: `status`, `switch` and `checkout`, and the plan and apply steps that
they share with `merge` and `reset` (operations.py).

Four snapshots, each a {path: blob hash}: HEAD's commit (H), the index (I), the folder (W,
hashed now; stored times and sizes are never trusted) and the commit switched to (T).
During a conflict a path has no I, only its stages: `status` shows just a code for it, and
`switch` refuses.

Invariant: a file is replaced or removed only if it holds what the caller of `plan` gave as
I for its path, and that blob is stored. Everything that can fail from bad input is found
before the first change; after it only the disk can fail. An operation that stops halfway
leaves a marker, and running the named command again finishes it, once any file it then
lists is moved away. Two gaps: a program that holds a file open and allows deleting can
still write to it after the check, and a commit with names that are short 8.3 aliases of
each other (which only a hostile one has) stops halfway and can't be finished, only given
up.
"""

import os
import re
import stat
import tempfile
from contextlib import nullcontext
from pathlib import Path

from tgit import config
from tgit.history import drop_leftover_merge, merge_head, read_commit, subject
from tgit.index import (
    Entry,
    check_path,
    check_paths,
    folders,
    index_bytes,
    is_repository,
    new_entry,
    quote,
    read_index,
    read_stages,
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
    locked_new_branch,
    read_head,
    remote_branches,
    remotes,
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
MAX_FILES = 100_000  # most files, and most folders, of a tree that is read
MAX_PATHS = 512 * 1024 * 1024  # all its paths together: the bytes of each times its parts
# The stages a conflicted path has (1 base, 2 ours, 3 theirs) -> its code, as in Git.
CONFLICTS = {
    (1,): "DD",
    (2,): "AU",
    (3,): "UA",
    (1, 2): "UD",
    (1, 3): "DU",
    (2, 3): "AA",
    (1, 2, 3): "UU",
}
CONFLICT_CODES = frozenset(CONFLICTS.values())


def file_hash(file):
    return hash_object("blob", file.read_bytes())


def _low(path):
    """Two paths with the same value here are one file to Windows."""
    return fold(path.decode("utf-8"))


# --- reading the snapshots -----------------------------------------------------


def tree_files(repo, tree):
    """{path: blob hash} for every file of a tree. A tree may come from anyone, so any name
    or mode that can't safely become a file is fatal. A loop, so depth has no limit.

    No blob is read. Each distinct tree is read once, and files and folders are counted
    before they are kept, so a tree that names one big subtree again and again is refused
    after at most MAX_FILES of each.
    """
    files, count, size = {}, 0, 0
    read = {}  # tree hash: its (folders, files), each [(name, hash)]
    pending = [(tree, b"")]
    while pending:
        oid, prefix = pending.pop()
        if oid not in read:
            read[oid] = _tree_entries(repo, oid)
        below, blobs = read[oid]
        count += len(below)
        if count > MAX_FILES or len(files) + len(blobs) > MAX_FILES:
            raise TgitError(f"tree {tree} has more than {MAX_FILES} files or folders")
        # Checking a path looks at each folder above it, so deep folders with long names cost
        # much more than their number says.
        parts = prefix.count(b"/") + 1
        size += parts * sum(len(prefix) + len(name) for name, _ in (*below, *blobs))
        if size > MAX_PATHS:
            raise TgitError(f"the paths of tree {tree} are too long")
        pending += [(child, prefix + name + b"/") for name, child in below]
        for name, child in blobs:
            files[prefix + name] = child
    check_paths(files)
    return files


def _tree_entries(repo, oid):
    """(folders, files) of one tree object, each [(name, hash)], or TgitError."""
    kind, data = read_object(repo, oid)
    if kind != "tree":
        raise TgitError(f"{oid} is a {kind}, not a tree")
    entries = list(parse_tree(data))
    names = {name for _, name, _ in entries}
    if tree_content(entries) != data or len(names) != len(entries):
        raise TgitError(f"unsupported tree {oid}: bad order or repeated name")
    below, blobs = [], []
    for mode, name, child in entries:
        if b"/" in name:
            raise TgitError(f"unsupported tree {oid}: a name holds '/'")
        check_path(name)
        if mode == FOLDER_MODE:
            below.append((name, child))
        elif mode == FILE_MODE:
            blobs.append((name, child))
        else:
            raise TgitError(f"unsupported tree {oid}: mode {mode.decode()}")
    return below, blobs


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
    ones, each in byte order. The first letter is H to I, the second I to W; a conflicted
    path gets the code of its stages instead."""
    entries, conflicts = read_stages(repo)
    index = {path: entry.oid for path, entry in entries.items()}
    head = commit_files(repo, read_head(repo)[1])
    known = index.keys() | conflicts.keys()  # tracked, resolved or not
    disk = scan(repo, known)

    rows = []
    for path in sorted(head.keys() | known):
        if path in conflicts:
            stages = tuple(n for n, oid in enumerate(conflicts[path], 1) if oid)
            rows.append((CONFLICTS[stages], path))
            continue
        h, i = head.get(path), index.get(path)
        staged = " " if h == i else "A" if h is None else "D" if i is None else "M"
        unstaged = " "
        if i is not None:
            unstaged = "D" if path not in disk else " " if file_hash(disk[path]) == i else "M"
        if staged + unstaged != "  ":
            rows.append((staged + unstaged, path))

    tracked = {_low(folder) for path in known for folder in folders(path)}
    untracked = set()
    for path in disk.keys() - known:
        if any(folder in known for folder in folders(path)):
            continue  # a tracked file is now a folder: Git shows only that it is gone
        # Show the topmost folder holding nothing tracked, else the file itself.
        new_folders = (f + b"/" for f in folders(path) if _low(f) not in tracked)
        untracked.add(next(new_folders, path))
    return rows + [("??", path) for path in sorted(untracked)]


# --- switch: decide ------------------------------------------------------------


class _UserFile(TgitError):
    """Something was saved at a path while the switch was changing it."""


def refuse(paths, unfinished=False, doing="switching"):
    """`unfinished`: this run is to finish a stopped command, when nothing can be committed."""
    listed = "".join(f"\t{quote(path).decode()}\n" for path in sorted(paths))
    advice = "Commit or move them first."
    if unfinished:
        advice = (
            "An earlier run stopped halfway: move them out of the project, "
            "then run the same command again."
        )
    raise TgitError(f"{doing} would lose work, so nothing was changed:\n{listed}{advice}")


def plan(head, target, index, disk, cwd, unfinished, doing="switching"):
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
    `cwd` is the current folder, relative to the root and folded. `unfinished` and `doing`
    only change the words of a refusal. Changes nothing.
    """
    removes, writes, adopted, refused = [], {}, {}, set()
    for path in sorted(head.keys() | target.keys() | index.keys()):
        h, t, i = head.get(path), target.get(path), index.get(path)
        if h == t:
            continue
        if i == t and not (i is None and path in disk):
            continue
        w = file_hash(disk[path]) if path in disk else None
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
        refuse(refused, unfinished, doing)
    for path in writes:
        if f"{cwd}/".startswith(_low(path) + "/"):
            raise TgitError(
                f"the current folder has to become the file {quote(path).decode()}, so nothing "
                "was changed: run this from the top folder."
            )
    check_paths((index.keys() - set(removes)) | writes.keys() | adopted.keys())
    return removes, writes, adopted


def check_disk(repo, index, changes, disk, unfinished, doing="switching"):
    """The last checks that need the disk or the store, all before anything changes."""
    removes, writes, adopted = changes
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
            refuse([path], unfinished, doing)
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


# --- do ------------------------------------------------------------------------


def _take_away(repo, file, oid):
    """Delete `file` if it holds blob `oid`. It is first renamed into .tgit and hashed
    there, so a save made under its own name up to that moment is seen. Anything else goes
    back, never over a newer file; if it can't, it stays in .tgit."""
    aside = repo / f"tmp_{os.urandom(8).hex()}"
    os.rename(file, aside)
    try:
        if file_hash(aside) != oid:
            raise _UserFile("the file changed while tgit was working")
    except BaseException:
        try:
            os.rename(aside, file)
        except OSError:
            raise _UserFile(
                f"{file} changed while tgit was working; what was there is kept at {aside}"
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
            raise _UserFile("a new file appeared there while tgit was working") from None
    finally:
        Path(temp).unlink(missing_ok=True)


def updated_index(index, changes):
    """{path: blob} once the planned changes are made."""
    removes, writes, adopted = changes
    new = {**index, **writes, **adopted}
    for path in removes:
        del new[path]
    return new


def _new_index(staged, entries, made):
    """{path: Entry} holding the blobs of `staged`. An entry keeps the stat fields of the
    file just written; any other gets size 0, so that Git compares the contents."""
    new = {}
    for path, oid in staged.items():
        if path in made and made[path].oid == oid:
            new[path] = made[path]
        elif path in entries and entries[path].oid == oid:
            new[path] = entries[path]._replace(size=0)
        else:
            new[path] = Entry(oid, 0, 0, 0)
    return new


def apply(repo, command, changes, old, disk, current, wanted, write_index, last=(), mark=False):
    """Carry out a checked plan: files, then the index, then the `last` steps.

    changes: what `plan` returned. old: what `plan` was given as I, so what each file to be
    replaced holds. current and wanted: (entries, conflicts) now, and ({path: blob},
    conflicts) to become; the index is not always the same as the folder.
    last: [(what, function)], run after the index, so a branch moves last.

    The marker holds `command` from the first change until the last step is done, so however
    this stops, tgit knows, and running that command again finishes the job. `mark` asks for
    it when only the last steps change something, and there are several changes.
    """
    removes, writes, adopted = changes
    entries, conflicts = current
    staged, new_conflicts = wanted
    index_changes = (
        any(changes)
        or conflicts != new_conflicts
        or staged != {path: entry.oid for path, entry in entries.items()}
    )
    marker = switching_marker(repo)
    if index_changes or mark:
        try:
            with locked(marker) as replace:
                replace(command.encode("utf-8") + b"\n")
        except KeyboardInterrupt:
            raise TgitError(
                "stopped at the start: interrupted. No file was changed; "
                "run the same command again to finish."
            ) from None
    made = {}  # path: the entry of each file written or adopted
    at = "index"
    try:
        # Removals first: README must be gone before readme can be written.
        for path in removes:
            at = quote(path).decode()
            if path in disk:
                _take_away(repo, disk[path], old[path])
        for folder in sorted({f for p in removes for f in folders(p)}, reverse=True):
            try:
                os.rmdir(repo.parent / folder.decode("utf-8"))
            except OSError:
                pass  # still holds something
        # A long name written first could take "name~1" as its 8.3 alias.
        for path in sorted(writes, key=lambda p: (not re.search(rb"~[0-9]", p), p)):
            at = quote(path).decode()
            file = repo.parent / path.decode("utf-8")
            replaced = old[path] if path in disk else None
            _write_file(repo, file, read_object(repo, writes[path])[1], replaced)
            made[path] = new_entry(file, writes[path])
        for path, oid in adopted.items():
            at = quote(path).decode()
            made[path] = new_entry(disk[path], oid)
        at = "index"
        if index_changes:
            write_index(index_bytes(_new_index(staged, entries, made), new_conflicts))
        for at, step in last:
            step()
        at = marker.name
        clear_marker(repo)
    except (Exception, KeyboardInterrupt) as e:
        first = ""
        if isinstance(e, _UserFile):
            first = f"move your version of {at} out of the project, then "
        raise TgitError(
            f"stopped halfway at {at}: {str(e) or 'interrupted'}. "
            f"Your work is safe: {first}run the same command again to finish."
        ) from e


def clear_marker(repo):
    marker = switching_marker(repo)
    retried(lambda: marker.unlink(missing_ok=True), marker)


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
        elif not t == i == file_hash(disk[path]):
            kept.append(("M", path))
    return kept


def position(repo, oid):
    return f"{short_hash(repo, oid)} {subject(read_commit(repo, oid).message)}"


def current_folder(repo, cwd):
    """(repo, `cwd` relative to the root and folded), both on real paths."""
    repo = Path(os.path.realpath(repo))
    try:
        here = Path(os.path.realpath(cwd)).relative_to(repo.parent).as_posix()
    except ValueError:  # reached through a junction that leads elsewhere
        raise TgitError("the current folder is outside the repository") from None
    return repo, fold(here)


def _refuse_during_merge(repo):
    if merge_head(repo) is not None:
        raise TgitError(
            "cannot switch branch while merging\n"
            "Finish with `tgit commit --no-edit` (after `tgit add` of any conflicts), "
            "or give up with `tgit merge --abort`."
        )


def _on_a_remote(repo, name):
    """(remote, commit) of the one configured remote with a branch `name`, else None."""
    folders_there = remotes(repo)
    found = []
    for remote in config.remotes(repo):
        if remote in folders_there and name in (there := remote_branches(repo, remote)):
            found.append((remote, there[name]))
    if len(found) > 1:
        raise TgitError(f"'{name}' matched multiple ({len(found)}) remote tracking branches")
    return found[0] if found else None


def switch(repo, cwd, name, create=False, detach=False):
    """Move HEAD to branch `name` (with `detach`, also to any commit) and bring the index
    and folder along; with `create`, start branch `name` here. Without `detach`, a name
    that only one remote has starts the branch there and follows it. Returns (messages,
    kept changes, the line about the upstream or None).

    The locks on the index and HEAD are taken before anything is read, and the target
    branch is locked too (for a new upstream, the config as well), so none of them can
    move. All checks come before the first change. HEAD is written last.
    """
    repo, here = current_folder(repo, cwd)
    with locked(repo / "index") as write_index, locked(repo / "HEAD") as write_head:
        branch, old = read_head(repo)
        if create:
            refuse_unfinished_switch(repo)
            _refuse_during_merge(repo)
            check_new_branch(repo, name)
            drop_leftover_merge(repo)  # before HEAD moves, or it would look like a merge
            if old:
                set_branch(repo, name, old, create=True)
            write_head(f"ref: {HEADS}{name}\n".encode("utf-8"))
            return [f"Switched to a new branch '{name}'"], [], None

        existing = branches(repo)
        stay = detach and name == "HEAD" and old is not None
        start = None  # (remote, commit) if the branch has to be made
        if stay:
            new_branch = branch
        elif name in existing:  # a branch wins over a short hash of the same spelling
            new_branch = name
        elif detach:
            new_branch = None
        elif start := _on_a_remote(repo, name):
            new_branch = name
        else:
            raise TgitError(f"no branch named '{name}' (to look at a commit, use checkout)")

        upstream_lock = branch_lock = nullcontext()
        if start:
            upstream_lock = config.locked_upstream(repo, name, start[0], name)
            branch_lock = locked_new_branch(repo, name)
        elif new_branch:
            branch_lock = locked_branch(repo, new_branch)
        # `held` is the branch's commit, or for a new branch the function that makes it.
        with upstream_lock as save_upstream, branch_lock as held:
            if start:
                new = start[1]
            else:
                new = held or (old if stay else resolve(repo, name))
            going_to = new_branch or new
            refuse_unfinished_switch(repo, going_to)
            _refuse_during_merge(repo)
            unfinished = unfinished_switch(repo) is not None
            entries = read_index(repo)
            index = {path: entry.oid for path, entry in entries.items()}
            head, target = commit_files(repo, old), commit_files(repo, new)
            disk = scan(repo, index)
            removes, writes, adopted = plan(head, target, index, disk, here, unfinished)
            changes = (removes, writes, adopted)
            check_disk(repo, index, changes, disk, unfinished)

            # Everything to report is read now: after the first change nothing may fail.
            kept = _kept_changes(target, index, disk, {*removes, *writes, *adopted})
            messages = []
            if branch is None and old != new:
                messages.append(f"Previous HEAD position was {position(repo, old)}")
            head_line = None
            if not stay:
                if new_branch is None:
                    messages.append(f"HEAD is now at {position(repo, new)}")
                    head_line = f"{new}\n".encode("utf-8")
                else:
                    already = new_branch == branch
                    switched = "Switched to a new branch" if start else "Switched to branch"
                    verb = "Already on" if already else switched
                    messages.append(f"{verb} '{name}'")
                    head_line = f"ref: {HEADS}{new_branch}\n".encode("utf-8")

            last = [("HEAD", lambda: write_head(head_line))] if head_line else []
            current, wanted = (entries, {}), (updated_index(index, changes), {})
            tracking = None
            if start:  # the config first: a section without its branch does no harm
                tracking = save_upstream()
                held(new)  # before the marker, which then may name it
            drop_leftover_merge(repo)  # before HEAD moves, or it would look like a merge
            apply(repo, going_to, changes, index, disk, current, wanted, write_index, last)
    return messages, kept, tracking
