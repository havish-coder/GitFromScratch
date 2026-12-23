"""Command-line entry point. Subcommands get added milestone by milestone."""

import argparse
import errno
import os
import sys
from pathlib import Path

from tgit import __version__
from tgit.history import (
    NOTHING_TO_COMMIT,
    EmptyMessage,
    NothingToCommit,
    commit,
    format_commit,
    subject,
    walk,
)
from tgit.index import add, ls_files, quote, read_index
from tgit.objects import (
    commit_content,
    hash_object,
    parse_tree,
    read_object,
    require,
    write_object,
    write_tree,
)
from tgit.patch import commit_summary, commits_patch, staged_patch, unstaged_patch
from tgit.refs import branches, read_head, resolve, set_branch, short_hash, update_ref
from tgit.repo import (
    TgitError,
    find_repo,
    init,
    lock_path,
    unfinished_switch,
    unfinished_text,
)
from tgit.worktree import status, switch


def _out(data):
    """All stdout is bytes: text mode on Windows would turn "\\n" into "\\r\\n"."""
    try:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    except OSError as e:
        if e.errno not in (errno.EPIPE, errno.EINVAL):  # a full disk is still an error
            raise
        # The reader closed the pipe (`tgit log | head -1`): stop without a word. What is
        # still buffered goes to devnull, so that flushing at exit can't complain.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        raise SystemExit(141)  # Git's exit code here


def _err(text):
    sys.stderr.flush()
    sys.stderr.buffer.write((text + "\n").encode("utf-8", "backslashreplace"))
    sys.stderr.buffer.flush()


def cmd_init(args):
    init(Path.cwd())


def cmd_hash_object(args):
    data = Path(args.file).read_bytes()
    if args.write:
        oid = write_object(find_repo(Path.cwd()), "blob", data)
    else:
        oid = hash_object("blob", data)
    _out(oid.encode() + b"\n")


def cmd_cat_file(args):
    kind, data = read_object(find_repo(Path.cwd()), args.hash)
    if args.type:
        _out(kind.encode() + b"\n")
    elif args.size:
        _out(b"%d\n" % len(data))
    elif kind == "tree":
        # join reads the whole tree first, so a bad entry leaves stdout empty.
        _out(b"".join(_tree_line(*entry) for entry in parse_tree(data)))
    else:
        _out(data)


def _tree_line(mode, name, oid):
    # Like Git, show the canonical mode for the entry's file type, not the stored digits.
    bits = int(mode, 8)
    file_type = bits & 0o170000
    if file_type == 0o100000:
        shown, kind = (0o100755 if bits & 0o100 else 0o100644), b"blob"
    elif file_type == 0o120000:
        shown, kind = 0o120000, b"blob"
    elif file_type == 0o040000:
        shown, kind = 0o040000, b"tree"
    else:
        shown, kind = 0o160000, b"commit"
    return b"%06o %s %s\t%s\n" % (shown, kind, oid.encode(), name)


def cmd_add(args):
    add(find_repo(Path.cwd()), Path.cwd(), args.paths)


def cmd_ls_files(args):
    lines = []
    for path, entry in ls_files(find_repo(Path.cwd()), Path.cwd()):
        stage = b"100644 %s 0\t" % entry.oid.encode() if args.stage else b""
        lines.append(stage + quote(path) + b"\n")
    _out(b"".join(lines))


def cmd_write_tree(args):
    repo = find_repo(Path.cwd())
    if lock_path(repo / "index").exists():  # as Git: the index may be about to change
        raise TgitError("index.lock exists: delete it if no tgit or git is running")
    files = {path: entry.oid for path, entry in read_index(repo).items()}
    _out(write_tree(repo, files).encode() + b"\n")


def cmd_commit_tree(args):
    if len(args.message) > 1:  # Git joins them into paragraphs; we refuse, not differ
        raise TgitError("only one -m is supported")
    repo = find_repo(Path.cwd())
    require(repo, args.tree, "tree")
    parents = []
    for parent in args.parents or []:
        require(repo, parent, "commit")
        if parent in parents:
            _err(f"error: duplicate parent {parent} ignored")
        else:
            parents.append(parent)
    content = commit_content(args.tree, parents, args.message[0])
    _out(write_object(repo, "commit", content).encode() + b"\n")


def cmd_update_ref(args):
    update_ref(find_repo(Path.cwd()), args.ref, args.hash)


def cmd_commit(args):
    if len(args.message) > 1:
        raise TgitError("only one -m is supported")
    repo = find_repo(Path.cwd())
    try:
        branch, parent, oid, message = commit(repo, args.message[0])
    except NothingToCommit:
        _out(NOTHING_TO_COMMIT.encode() + b"\n")
        return 1
    except EmptyMessage:
        _err("Aborting commit due to empty commit message.")
        return 1
    where = branch or "detached HEAD"
    root = "" if parent else " (root-commit)"
    first = f"[{where}{root} {short_hash(repo, oid)}] {subject(message)}\n".encode("utf-8")
    _out(first)
    # The commit exists by now, so a summary that can't be made is only a warning.
    try:
        _out(commit_summary(repo, parent, oid))
    except (Exception, KeyboardInterrupt) as e:
        reason = "interrupted" if isinstance(e, KeyboardInterrupt) else str(e) or type(e).__name__
        _err(f"warning: committed, but the summary could not be made: {reason}")


def cmd_diff(args):
    repo = find_repo(Path.cwd())
    names = args.commits
    if args.staged and not names:
        patch = staged_patch(repo)
    elif not args.staged and not names:
        patch = unstaged_patch(repo)
    elif not args.staged and len(names) == 2:
        patch = commits_patch(repo, *names)
    else:
        raise TgitError("diff takes nothing, --staged, or two commits")
    _out(patch)


def cmd_log(args):
    repo = find_repo(Path.cwd())
    branch, tip = read_head(repo)
    if tip is None:
        raise TgitError(f"your current branch '{branch}' does not have any commits yet")
    for number, (oid, entry) in enumerate(walk(repo, tip)):
        if args.oneline:
            _out(f"{short_hash(repo, oid)} {subject(entry.message)}\n".encode("utf-8"))
        else:
            merged = entry.parents if len(entry.parents) > 1 else []
            parents = [short_hash(repo, parent) for parent in merged]
            _out((b"\n" if number else b"") + format_commit(oid, entry, parents))


def cmd_branch(args):
    repo = find_repo(Path.cwd())
    if args.name is not None:
        start = "HEAD" if args.start is None else args.start
        set_branch(repo, args.name, resolve(repo, start), create=True)
        return
    current = read_head(repo)[0]
    lines = ["* (no branch)"] if current is None else []
    lines += [("* " if name == current else "  ") + name for name in branches(repo)]
    _out("".join(line + "\n" for line in lines).encode("utf-8"))


def _shown(path):
    """A path as `git status` prints it: quoted like ls-files, and also if it has a space."""
    shown = quote(path)
    return b'"%s"' % shown if b" " in path and shown == path else shown


def cmd_status(args):
    repo = find_repo(Path.cwd())
    rows = status(repo)
    if args.porcelain:
        _out(b"".join(code.encode() + b" " + _shown(path) + b"\n" for code, path in rows))
        return
    branch, tip = read_head(repo)
    head = f"On branch {branch}" if branch else f"HEAD detached at {short_hash(repo, tip)}"
    lines = [head.encode("utf-8")]
    target = unfinished_switch(repo)
    if target is not None:
        lines.append(f"A {unfinished_text(target)}".encode("utf-8"))
    if tip is None:
        lines.append(b"No commits yet")
    staged = [(code[0], path) for code, path in rows if code[0] not in " ?"]
    unstaged = [(code[1], path) for code, path in rows if code[1] not in " ?"]
    for title, part in ((b"Staged:", staged), (b"Not staged:", unstaged)):
        if part:
            lines.append(title)
            lines += [b"  %s  %s" % (letter.encode(), _shown(path)) for letter, path in part]
    untracked = [b"  " + _shown(path) for code, path in rows if code == "??"]
    if untracked:
        lines += [b"Untracked:", *untracked]
    if not staged:
        lines.append(NOTHING_TO_COMMIT.encode())
    _out(b"".join(line + b"\n" for line in lines))


def _switch(name, create, detach=False):
    messages, kept = switch(find_repo(Path.cwd()), Path.cwd(), name, create, detach)
    for message in messages:
        _err(message)
    _out(b"".join(letter.encode() + b"\t" + quote(path) + b"\n" for letter, path in kept))


def cmd_switch(args):
    _switch(args.name, args.create)


def cmd_checkout(args):
    _switch(args.name, args.create, detach=True)


def _build_parser():
    parser = argparse.ArgumentParser(prog="tgit")
    parser.add_argument("--version", action="version", version=f"tgit {__version__}")
    commands = parser.add_subparsers(metavar="<command>")

    def subcommand(name, run, help):
        command = commands.add_parser(name, help=help)
        command.set_defaults(run=run)
        return command

    subcommand("init", cmd_init, "create .tgit here")

    command = subcommand("hash-object", cmd_hash_object, "print a file's blob hash")
    command.add_argument("-w", dest="write", action="store_true", help="also store it")
    command.add_argument("file")

    command = subcommand("cat-file", cmd_cat_file, "show a stored object")
    what = command.add_mutually_exclusive_group(required=True)
    what.add_argument("-t", dest="type", action="store_true", help="type")
    what.add_argument("-s", dest="size", action="store_true", help="size")
    what.add_argument("-p", dest="pretty", action="store_true", help="content")
    command.add_argument("hash")

    command = subcommand("add", cmd_add, "stage files for the next commit")
    command.add_argument("paths", nargs="*", metavar="<path>")

    command = subcommand("ls-files", cmd_ls_files, "list the staged files")
    command.add_argument("-s", "--stage", action="store_true", help="show mode and hash too")

    subcommand("write-tree", cmd_write_tree, "store the index as a tree")

    command = subcommand("commit-tree", cmd_commit_tree, "store a commit of a tree")
    command.add_argument("tree")
    command.add_argument("-p", dest="parents", action="append", metavar="<parent>")
    command.add_argument("-m", dest="message", action="append", required=True, metavar="<msg>")

    command = subcommand("update-ref", cmd_update_ref, "point HEAD or a branch at a commit")
    command.add_argument("ref")
    command.add_argument("hash")

    command = subcommand("commit", cmd_commit, "commit the index on the current branch")
    command.add_argument("-m", dest="message", action="append", required=True, metavar="<msg>")

    command = subcommand("diff", cmd_diff, "show the changed lines")
    command.add_argument("--staged", action="store_true", help="HEAD against the index")
    command.add_argument("commits", nargs="*", metavar="<commit>", help="two to compare")

    command = subcommand("log", cmd_log, "show the history of HEAD")
    command.add_argument("--oneline", action="store_true", help="one line per commit")

    command = subcommand("branch", cmd_branch, "list branches, or create one")
    command.add_argument("name", nargs="?")
    command.add_argument("start", nargs="?", metavar="<start>")

    command = subcommand("status", cmd_status, "show what is staged, changed and untracked")
    command.add_argument("--porcelain", action="store_true", help="the format scripts read")

    command = subcommand("switch", cmd_switch, "switch to a branch")
    command.add_argument("-c", dest="create", action="store_true", help="create it first")
    command.add_argument("name", metavar="<branch>")

    command = subcommand("checkout", cmd_checkout, "switch to a branch or a commit")
    command.add_argument("-b", dest="create", action="store_true", help="create a branch first")
    command.add_argument("name", metavar="<branch or commit>")
    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "run"):
        parser.print_help()
        return 1
    try:
        return args.run(args) or 0
    except (TgitError, OSError, UnicodeError) as e:
        _err(f"fatal: {e}")
        return 128
    except KeyboardInterrupt:
        _err("interrupted")
        return 130
