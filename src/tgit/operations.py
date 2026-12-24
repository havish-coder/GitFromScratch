"""`merge`, `merge --abort` and `reset`.

All three change the folder and the index as `switch` does, through `plan`, `check_disk` and
`apply` (worktree.py). Each takes the locks on the index, HEAD and HEAD's branch before it
reads anything, finds everything that bad input can cause before the first change, and
changes files, then the index, then the branch. MERGE_HEAD is written after the index and is
the first file removed, so a merge is "in progress" only while its index is complete.
"""

from tgit.diff import is_binary
from tgit.history import (
    commit_content,
    MERGE_FILES,
    EmptyMessage,
    clean_message,
    drop_leftover_merge,
    end_merge,
    merge_bases,
    merge_head,
)
from tgit.index import check_paths, quote, read_index, read_stages
from tgit.merge import merge_files
from tgit.objects import read_object, require, write_object, write_tree
from tgit.patch import change_summary
from tgit.refs import branches, full_ref, locked_tip, resolve, short_hash
from tgit.repo import TgitError, locked, refuse_unfinished_switch, unfinished_switch
from tgit.worktree import (
    apply,
    check_disk,
    clear_marker,
    commit_files,
    current_folder,
    file_hash,
    plan,
    position,
    refuse,
    scan,
    updated_index,
)

NO_CHANGES = ([], {}, {})  # what `plan` returns when no file has to change; never altered


def _oids(entries):
    return {path: entry.oid for path, entry in entries.items()}


def _listed(paths):
    return "".join(f"\t{quote(path).decode()}\n" for path in sorted(paths))


def _keep(repo, changes, disk):
    """Store what is about to be thrown away, so that no content is lost."""
    removes, writes, _ = changes
    for path in (*removes, *writes):
        if path in disk:
            write_object(repo, "blob", disk[path].read_bytes())


def _add_gone(changes, leaving, disk):
    """Also "remove" the tracked paths that leave but have no file: a run that stopped may
    have deleted it, and its empty folders still have to go."""
    removes = changes[0]
    removes += [path for path in sorted(leaving) if path not in disk and path not in removes]


# --- merge ---------------------------------------------------------------------


def merge(repo, cwd, name, message=None, no_ff=False, pull=None):
    """Merge commit `name` into HEAD; return (exit code, stdout).

    Running it again after it stopped halfway finishes it: files already done are adopted,
    and steps already done are left out.

    `pull` is given by `tgit pull`: the default message. The command that finishes it is then
    `pull <hash>`, and an unborn branch takes the commit over, as a fast-forward from nothing.
    """
    repo, here = current_folder(repo, cwd)
    # --no-ff is part of the command that finishes it: without it, a re-run could fast-forward.
    command = f"merge --no-ff {name}" if no_ff else f"merge {name}"
    if pull is not None:
        command = f"pull {name}"
    if message is not None:
        message = clean_message(message)
        if not message:
            raise EmptyMessage
    with locked(repo / "index") as write_index, locked_tip(repo) as (branch, ours, move):
        refuse_unfinished_switch(repo, command)
        unfinished = unfinished_switch(repo) is not None
        if ours is None and pull is None:
            raise TgitError(f"cannot merge: '{branch}' has no commits yet")
        waiting = merge_head(repo)
        if waiting is not None and not unfinished:
            _refuse_second_merge(repo)
        theirs = resolve(repo, name)

        bases = [None] if ours is None else merge_bases(repo, ours, theirs)
        if not bases:
            raise TgitError("refusing to merge unrelated histories")
        if len(bases) > 1:
            raise TgitError(
                f"these commits have {len(bases)} merge bases, which tgit can't merge; "
                "nothing was changed"
            )
        if bases[0] == theirs:
            drop_leftover_merge(repo)
            clear_marker(repo)
            return 0, b"Already up to date.\n"
        head, target = commit_files(repo, ours), commit_files(repo, theirs)

        if bases[0] == ours and not no_ff:
            entries = read_index(repo)
            index = _oids(entries)
            disk = scan(repo, index)
            changes = plan(head, target, index, disk, here, unfinished, "merging")
            check_disk(repo, index, changes, disk, unfinished, "merging")
            note = " (no commit created; -m option ignored)" if message else ""
            out = b""  # as Git, nothing for an unborn branch
            if ours is not None:
                out = f"Updating {short_hash(repo, ours)}..{short_hash(repo, theirs)}\n"
                out = f"{out}Fast-forward{note}\n".encode() + change_summary(repo, head, target)
            wanted = (updated_index(index, changes), {})
            last = [("the branch", lambda: move(theirs))]
            apply(repo, command, changes, index, disk, (entries, {}), wanted, write_index, last)
            return 0, out

        entries, conflicted = read_stages(repo)
        index = _oids(entries)
        base = commit_files(repo, bases[0])
        merged = merge_files(repo, base, head, target, b"HEAD", name.encode("utf-8"))
        for data in merged.blobs.values():
            write_object(repo, "blob", data)
        staged = {p: oid for p, oid in merged.files.items() if p not in merged.conflicts}
        wanted = (staged, merged.conflicts)

        changes, disk = NO_CHANGES, {}
        # An earlier run wrote the index, so every file was done: only the last step is left.
        if not (unfinished and (index, conflicted) == wanted):
            if conflicted or index != head:
                differ = {p for p in head.keys() | index.keys() if head.get(p) != index.get(p)}
                raise TgitError(
                    "cannot merge with staged changes, so nothing was changed:\n"
                    f"{_listed(differ | conflicted.keys())}Commit them first."
                )
            disk = scan(repo, index)
            changes = plan(head, merged.files, index, disk, here, unfinished, "merging")
            # A conflicted file that stays as it is must be unedited too, or `merge --abort`
            # would put HEAD's version over the edit.
            edited = [
                p
                for p in merged.conflicts
                if p in disk and file_hash(disk[p]) not in (head.get(p), merged.files.get(p))
            ]
            if edited:
                refuse(edited, unfinished, "merging")
            check_disk(repo, index, changes, disk, unfinished, "merging")

        if message is None:
            message = pull or _default_message(repo, name, branch)
        out = _merge_report(repo, merged, name)
        if merged.conflicts:
            code = 1
            out += b"Automatic merge failed; fix conflicts and then commit the result.\n"
            listed = "".join(f"#\t{path.decode('utf-8')}\n" for path in sorted(merged.conflicts))
            last = [
                _write(repo, "MERGE_MSG", f"{message}\n# Conflicts:\n{listed}"),
                _write(repo, "MERGE_HEAD", f"{theirs}\n"),
            ]
            if waiting == theirs:  # both were written by the run that stopped
                last = []
        else:
            code = 0
            # Made before the first file changes, so that a missing identity is found first.
            tree = write_tree(repo, merged.files)
            content = commit_content(repo, tree, [ours, theirs], message)
            made = write_object(repo, "commit", content)
            out += b"Merge made.\n" + change_summary(repo, head, merged.files)
            last = [("the branch", lambda: move(made))]
        current = (entries, conflicted)
        if waiting is None:
            end_merge(repo)  # files of an older merge must not mix with those of this one
        apply(repo, command, changes, index, disk, current, wanted, write_index, last)
    return code, out


def _refuse_second_merge(repo):
    if read_stages(repo)[1]:
        advice = "fix the conflicts, `tgit add` them and `tgit commit --no-edit`"
    else:
        advice = "commit first, with `tgit commit --no-edit`"
    raise TgitError(f"a merge is in progress: {advice}, or give up with `tgit merge --abort`")


def _write(repo, name, text):
    """A last step for `apply`: put `text` in .tgit/`name`, all of it or nothing."""

    def step():
        with locked(repo / name) as replace:
            replace(text.encode("utf-8"))

    return name, step


def _default_message(repo, name, branch):
    if name in branches(repo):
        what = "branch"
    elif (full_ref(repo, name) or "").startswith("refs/remotes/"):
        what = "remote-tracking branch"
    else:
        what = "commit"
    into = "" if branch in ("main", "master") else f" into {branch or 'HEAD'}"
    return f"Merge {what} '{name}'{into}\n"


def _merge_report(repo, merged, name):
    """Git's lines about the files whose contents were merged or are in conflict."""
    their = name.encode("utf-8")
    out = []
    for path in sorted({*merged.opened, *merged.conflicts}):
        stages = merged.conflicts.get(path)
        if stages is None:
            out.append(b"Auto-merging %s\n" % path)
            continue
        base, ours, theirs = stages
        if ours is None or theirs is None:
            gone, kept = (their, b"HEAD") if theirs is None else (b"HEAD", their)
            out.append(
                b"CONFLICT (modify/delete): %s deleted in %s and modified in %s.  "
                b"Version %s of %s left in tree.\n" % (path, gone, kept, kept, path)
            )
            continue
        if any(is_binary(read_object(repo, oid)[1]) for oid in stages if oid):
            out.append(b"warning: Cannot merge binary files: %s (HEAD vs. %s)\n" % (path, their))
        kind = b"add/add" if base is None else b"content"
        out.append(b"Auto-merging %s\n" % path)
        out.append(b"CONFLICT (%s): Merge conflict in %s\n" % (kind, path))
    return b"".join(out)


# --- merge --abort -------------------------------------------------------------


def abort_merge(repo, cwd):
    """Put back HEAD's version of every path the merge touched; leave all the others.

    Which paths those are is found by merging again. A cleanly merged path is only put back
    if nobody changed it since; a conflicted one loses its half-made fix, which is stored.
    """
    repo, here = current_folder(repo, cwd)
    command = "merge --abort"
    with locked(repo / "index") as write_index, locked_tip(repo) as (_, ours, _):
        refuse_unfinished_switch(repo, command)
        unfinished = unfinished_switch(repo) is not None
        theirs = merge_head(repo)
        if theirs is None:
            if not unfinished:
                raise TgitError("There is no merge to abort (MERGE_HEAD missing).")
            end_merge(repo)  # an earlier run got as far as removing MERGE_HEAD
            clear_marker(repo)
            return

        entries, conflicts = read_stages(repo)
        index = _oids(entries)
        bases = merge_bases(repo, ours, theirs)
        if len(bases) != 1:
            raise TgitError(
                f"cannot tell what this merge changed: it has {len(bases)} merge bases. "
                "Give it up with `tgit reset --hard HEAD`."
            )
        base, head = commit_files(repo, bases[0]), commit_files(repo, ours)
        merged = merge_files(repo, base, head, commit_files(repo, theirs), b"HEAD", b"theirs")
        conflicted = merged.conflicts.keys() | conflicts.keys()
        touched = conflicted | {
            p for p in head.keys() | merged.files.keys() if head.get(p) != merged.files.get(p)
        }
        others = {p for p in head.keys() | index.keys() if head.get(p) != index.get(p)} - touched
        if others and (repo / "MERGE_MODE").exists():  # only Git writes that file
            raise TgitError(
                "Git started this merge, so tgit can't tell whether these staged changes are "
                "yours or the merge's (Git follows renames). Nothing was changed:\n"
                f"{_listed(others)}To give up the merge and drop these changes too: "
                "`tgit reset --hard HEAD` (`git merge --abort` drops them as well)."
            )
        disk = scan(repo, [*head, *index, *conflicts])
        present = {p: file_hash(disk[p]) for p in touched if p in disk}

        blocked = [
            p
            for p in touched - conflicted
            if not {present.get(p), index.get(p)} <= {merged.files.get(p), head.get(p), None}
        ]
        if blocked:
            raise TgitError(
                "these files were changed after the merge, so nothing was changed:\n"
                f"{_listed(blocked)}Move your versions away and run this again, or drop them "
                "with everything else: `tgit reset --hard HEAD`."
            )
        back = {p: head[p] for p in touched if p in head}
        changes = plan(present, back, present, disk, here, unfinished, "aborting")
        staged = {**{p: oid for p, oid in index.items() if p not in touched}, **back}
        check_paths(staged)
        _add_gone(changes, touched - back.keys(), disk)
        _keep(repo, changes, disk)
        check_disk(repo, present, changes, disk, unfinished, "aborting")
        current, wanted = (entries, conflicts), (staged, {})
        last = [("MERGE_HEAD", lambda: end_merge(repo))]
        apply(repo, command, changes, present, disk, current, wanted, write_index, last, mark=True)


# --- reset ---------------------------------------------------------------------


def reset(repo, cwd, mode, name="HEAD"):
    """Move HEAD's branch to commit `name`; return stdout. "soft" does only that, "mixed"
    also makes the index equal the commit, "hard" the tracked files too.

    "hard" treats the folder's present contents as both HEAD and index, so no tracked file
    is refused, while untracked files in the way still are.
    """
    repo, here = current_folder(repo, cwd)
    with locked(repo / "index") as write_index, locked_tip(repo) as (branch, old, move):
        if old is None:
            raise TgitError(f"cannot reset: '{branch}' has no commits yet")
        new = resolve(repo, name)
        command = f"reset --{mode} {new}"
        refuse_unfinished_switch(repo, command)
        unfinished = unfinished_switch(repo) is not None

        if new != old:
            merge_head(repo)  # a bad MERGE_HEAD is fatal now, not halfway

        def move_branch():
            if new != old:
                move(new)

        if mode == "soft":
            if merge_head(repo) is not None or read_stages(repo)[1]:
                raise TgitError("cannot do a soft reset in the middle of a merge")
            move_branch()
            return b""

        entries, conflicts = read_stages(repo)
        index = _oids(entries)
        target = commit_files(repo, new)
        changes, present = NO_CHANGES, {}
        if mode == "hard":
            tracked = index.keys() | conflicts.keys()
            disk = scan(repo, tracked)
            present = {p: file_hash(disk[p]) for p in tracked if p in disk}
            changes = plan(present, target, present, disk, here, unfinished, "resetting")
            _add_gone(changes, tracked - target.keys(), disk)
            _keep(repo, changes, disk)
            check_disk(repo, present, changes, disk, unfinished, "resetting")
            out = f"HEAD is now at {position(repo, new)}\n".encode("utf-8")
        else:
            for oid in set(target.values()) - set(index.values()):
                require(repo, oid, "blob")
            disk = scan(repo, [*index, *conflicts, *target])
            out = _unstaged_report(repo, target, disk)

        last = [("the branch", move_branch), ("MERGE_HEAD", lambda: end_merge(repo))]
        merging = any((repo / file).exists() for file in MERGE_FILES)
        current, wanted = (entries, conflicts), (target, {})
        apply(repo, command, changes, present, disk, current, wanted, write_index, last, merging)
    return out


def _unstaged_report(repo, target, disk):
    """What `reset` says differs from the new index: raw paths, with Git's letters."""
    rows = []
    for path in sorted(target):
        if path in disk:
            if file_hash(disk[path]) == target[path]:
                continue
            letter = b"M"
        elif (repo.parent / path.decode("utf-8")).is_dir():
            letter = b"T"  # a folder now
        elif (repo.parent / path.decode("utf-8")).parent.is_file():
            letter = b"M"  # Git on Windows: modified if the parent is a file, else deleted
        else:
            letter = b"D"
        rows.append(b"%s\t%s\n" % (letter, path))
    return b"".join([b"Unstaged changes after reset:\n", *rows]) if rows else b""
