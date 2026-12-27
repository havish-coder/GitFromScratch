"""`login`, `fetch`, `push`, `clone` and `pull`.

Invariant: labels move last, and only to commits whose whole history `transfer.receive` has
checked or that a walk from our own labels meets. A file in the store proves nothing, as a
stopped or refused transfer leaves objects with gaps below them.

`say` prints one line on stderr, as it happens.
"""

import shutil
import tempfile
from contextlib import suppress
from pathlib import Path

from tgit import config, transfer
from tgit.forge_api import Refused, Server, server_address, shown, store_token
from tgit.history import merge_head, walk
from tgit.index import read_stages
from tgit.operations import merge, reset
from tgit.refs import (
    HEADS,
    branches,
    check_branch_name,
    check_remote_name,
    drop_remote_branch,
    read_head,
    remote_branches,
    remote_head,
    remotes,
    set_branch,
    set_remote_branch,
    set_remote_branches,
    set_remote_head,
    short_hash,
)
from tgit.repo import (
    TgitError,
    init,
    locked,
    refuse_unfinished_switch,
    unfinished_switch,
)

# What `receive` takes from a server: bytes of the stream, of one object, of all, records.
LIMITS = transfer.Limits(2 * 1024**3, 50 * 1024**2, 10 * 1024**3, 2_000_000)
WIDTH = 17  # of the column with "[new branch]" or "1234567..89abcde", as Git's


def login(address, ask):
    """Store a token for the server; ask() returns (name, password)."""
    parts = server_address(address)
    name, password = ask(parts[3])
    token = Server(parts, parts[3]).login(name, password)
    store_token(parts[3], name, token)


def _server_of(repo, remote, offline=False):
    """The Server of a remote, whose config must say exactly what tgit does with it."""
    check_remote_name(remote)
    urls = config.get_all(repo, f"remote.{remote}.url")
    if not urls:
        raise TgitError(f"'{remote}' does not appear to be a git repository")
    spec = [f"+refs/heads/*:refs/remotes/{remote}/*"]
    if (
        len(urls) > 1
        or config.get_all(repo, f"remote.{remote}.fetch") != spec
        or config.get_all(repo, f"remote.{remote}.pushurl")
    ):
        raise TgitError(
            f".tgit/config: remote.{remote} needs one url, fetch = {spec[0]} and no pushurl"
        )
    return Server.repo(urls[0], offline)


def _own_tips(repo):
    """The commits of our own labels: what we surely hold with its whole history."""
    tips = set(branches(repo).values())
    for remote in remotes(repo):
        tips.update(remote_branches(repo, remote).values())
    branch, oid = read_head(repo)
    if branch is None:
        tips.add(oid)
    return sorted(tips)


def _reaches(repo, tip, oid):
    return any(found == oid for found, _ in walk(repo, tip))


# --- fetch ---------------------------------------------------------------------


def fetch(repo, remote, prune, say):
    """Get what the remote's branches need, then move refs/remotes/<remote>/; return the
    exit code."""
    if remote is None:
        current = read_head(repo)[0]
        known = list(config.remotes(repo))
        remote = current and config.get(repo, f"branch.{current}.remote")
        remote = remote or (known[0] if len(known) == 1 else "origin")
    return _fetch(repo, _server_of(repo, remote), remote, prune, say)[0]


def _fetch(repo, server, remote, prune, say):
    """`fetch` from a known server; return (exit code, the server's Refs)."""
    without_head = remote_head(repo, remote) is None  # asked first: a bad file is fatal
    mine = remote_branches(repo, remote)  # before we ask: a newer fetch may finish first
    told = server.refs()
    there = told.branches
    _download(repo, server, there.values())
    width = max([10, *map(len, there)])
    lines, failed = [], []

    def line(flag, summary, name, label, note=""):
        name, label = shown(name), shown(label)  # they come from a server
        lines.append(f" {flag} {summary:<{WIDTH}} {name:<{width}} -> {remote}/{label}{note}")

    if prune:  # first: a label that goes may be in the way of one that comes
        for name in mine:
            if name not in there:
                drop_remote_branch(repo, remote, name)
                line("-", "[deleted]", "(none)", name)
    moves = {name: (mine.get(name), new) for name, new in there.items() if mine.get(name) != new}
    stayed = set_remote_branches(repo, remote, moves)
    failed += [shown(str(e)) for e in stayed.values()]
    for name, (old, new) in moves.items():
        if name in stayed:
            continue
        if old is None:
            line("*", "[new branch]", name, name)
            continue
        forced = not _reaches(repo, new, old)
        dots = "..." if forced else ".."
        summary = short_hash(repo, old) + dots + short_hash(repo, new)
        note = "  (forced update)" if forced else ""
        line("+" if forced else " ", summary, name, name, note)

    if without_head and told.head in there:
        try:
            set_remote_head(repo, remote, told.head)
        except TgitError as e:
            failed.append(shown(str(e)))
    if lines:
        say(f"From {server.display}")
        for text in lines:
            say(text)
    for text in failed:
        say(f"error: {text}")
    if failed:
        say("error: some labels were not updated; `tgit fetch --prune` removes those of "
            "branches that are gone")
    return (1 if failed else 0), told


def _download(repo, server, tips):
    """Store the history of the server's `tips` that our labels don't reach."""
    own = _own_tips(repo)
    met = transfer.reachable(repo, own)
    wants = sorted({oid for oid in tips if met.get(oid) != "commit"})
    if not wants:
        return
    with tempfile.TemporaryFile(dir=repo) as file:  # gone even if the process dies
        try:
            server.fetch(wants, own, file, LIMITS.stream)
        except Refused:
            raise TgitError(
                "a branch was deleted or rewritten on the server just now: run the same "
                "command again"
            ) from None
        file.seek(0)
        transfer.receive(repo, file, wants, own, LIMITS)


# --- push ----------------------------------------------------------------------

BEHIND_HERE = (
    "Updates were rejected because the tip of your current branch is behind",
    "its remote counterpart. If you want to integrate the remote changes,",
    "use 'git pull' before pushing again.",
)
BEHIND_ELSEWHERE = (
    "Updates were rejected because a pushed branch tip is behind its remote",
    "counterpart. If you want to integrate the remote changes, use 'git pull'",
    "before pushing again.",
)
UNKNOWN_WORK = (
    "Updates were rejected because the remote contains work that you do not",
    "have locally. This is usually caused by another repository pushing to",
    "the same ref. If you want to integrate the remote changes, use",
    "'git pull' before pushing again.",
)
SEE = "See the 'Note about fast-forwards' in 'git push --help' for details."


def _upstream_to_push(repo):
    """(remote, branch) of a push without names, which must have the same name there."""
    branch = read_head(repo)[0]
    if branch is None:
        raise TgitError(
            "You are not currently on a branch.\n"
            "To push, name the remote and a branch: tgit push <remote> <branch>"
        )
    follows = config.upstream(repo, branch)
    if follows is None:
        if not config.remotes(repo):
            raise TgitError("No configured push destination.\nAdd one: tgit remote add")
        remote = list(config.remotes(repo))[0]
        raise TgitError(
            f"The current branch {branch} has no upstream branch.\n"
            f"To push it and set the upstream: tgit push -u {remote} {branch}"
        )
    if follows[1] != branch:
        raise TgitError(
            "The upstream branch of your current branch does not match\n"
            "the name of your current branch. tgit pushes only to the same name."
        )
    return follows


def push(repo, words, track, force, delete, say):
    """Move one branch on the server; return (exit code, stdout)."""
    if len(words) not in (0, 2) or (delete and not words):
        raise TgitError("usage: tgit push [-u] [--force] [--delete] [<remote> <branch>]")
    remote, branch = words or _upstream_to_push(repo)
    new = None if delete else branches(repo).get(branch)
    if not delete and new is None:
        raise TgitError(f"src refspec {branch} does not match any")
    server = _server_of(repo, remote)
    told = server.refs()
    old = told.branches.get(branch)
    if delete and old is None:
        raise TgitError(f"unable to delete '{branch}': remote ref does not exist")

    def rejected(reason):
        what = branch if delete else f"{branch} -> {branch}"
        say(f"To {server.url}")
        if reason == "current branch":
            say(f" ! [remote rejected] {what} (deletion of the current branch prohibited)")
            hint = ()
        elif reason == "protected":  # pulling first wouldn't help
            say(f" ! [remote rejected] {what} (protected branch: open a pull request)")
            hint = ()
        else:
            say(f" ! {'[rejected]':<{WIDTH}} {what} ({shown(reason)})")
            behind = BEHIND_HERE if read_head(repo)[0] == branch else BEHIND_ELSEWHERE
            hint = (*(UNKNOWN_WORK if reason == "fetch first" else behind), SEE)
        say(f"error: failed to push some refs to '{server.url}'")
        for text in hint:
            say(f"hint: {text}")
        return 1, b""

    forced = False
    if old != new:
        forced = None not in (old, new) and not _reaches(repo, new, old)
        met = transfer.reachable(repo, _own_tips(repo))
        if forced and not force:
            return rejected("non-fast-forward" if met.get(old) == "commit" else "fetch first")
        oids = []
        if new is not None:
            # Only what the server has now, and only if we surely hold all of it.
            haves = [oid for oid in told.branches.values() if met.get(oid) == "commit"]
            oids = transfer.missing(repo, [new], haves)
        command = {"branch": branch, "old": old, "new": new, "force": force}
        try:
            server.push(command, [] if new is None else transfer.pack(repo, oids))
        except Refused as e:
            return rejected(e.reason)

    if old == new:
        say("Everything up-to-date")
    else:
        say(f"To {server.url}")
        if new is None:
            say(f" - {'[deleted]':<{WIDTH}} {branch}")
        elif old is None:
            say(f" * {'[new branch]':<{WIDTH}} {branch} -> {branch}")
        else:
            dots = "..." if forced else ".."
            summary = short_hash(repo, old) + dots + short_hash(repo, new)
            note = " (forced update)" if forced else ""
            flag = "+" if forced else " "
            say(f" {flag} {summary:<{WIDTH}} {branch} -> {branch}{note}")

    # The server has it now: what fails here is only a warning.
    out = b""
    try:
        if new is None:
            drop_remote_branch(repo, remote, branch)
        else:
            set_remote_branch(repo, remote, branch, new)
        if track and new is not None:
            out = f"{config.set_upstream(repo, branch, remote, branch)}\n".encode("utf-8")
    except (TgitError, OSError) as e:
        say(f"warning: pushed, but this repository could not be updated: {e}")
    return 0, out


# --- clone ---------------------------------------------------------------------


def clone(url, folder, cwd, say):
    """Make a repository in `folder` from the one at `url`, and check out its HEAD.

    Until the labels are complete, any error removes what was made here. After that the
    repository stays, whatever happens to the checkout.
    """
    server = Server.repo(url)
    folder = folder or server.name
    target = Path(cwd) / folder
    taken = f"destination path '{folder}' already exists and is not an empty directory."
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise TgitError(taken)
    say(f"Cloning into '{folder}'...")
    made = [folder for folder in (target, *target.parents) if not folder.exists()]
    ours = False
    try:
        target.mkdir(parents=True, exist_ok=True)
        try:  # only one of two clones at the same moment can make it
            (target / ".tgit").mkdir()
        except FileExistsError:
            raise TgitError(taken) from None
        ours = True
        repo = init(target)
        config.add_remote(repo, "origin", url)
        said = []
        code, told = _fetch(repo, server, "origin", False, said.append)
        if code:
            raise TgitError("\n".join(said))
        head, there = told.head, told.branches
        try:
            check_branch_name(head)
        except TgitError as e:  # the name is the server's, so is not printed as it is
            raise TgitError(shown(str(e))) from None
        if head in there:
            set_branch(repo, head, there[head], create=True)
        with locked(repo / "HEAD") as replace:
            replace(f"ref: {HEADS}{head}\n".encode("utf-8"))
        config.set_upstream(repo, head, "origin", head)
    except BaseException:
        if ours:
            shutil.rmtree(target / ".tgit", ignore_errors=True)
        with suppress(OSError):  # someone else put a file there: it stays
            for path in made:
                path.rmdir()
        raise

    if not there:
        say("warning: You appear to have cloned an empty repository.")
    if head in there:
        try:
            reset(repo, target, "hard")  # from an empty index to the whole commit
        except (TgitError, OSError, UnicodeError) as e:
            raise TgitError(
                f"{e}\nClone succeeded, but checkout failed. The repository is there: "
                "try `tgit reset --hard HEAD` in it."
            ) from e
    say("done.")
    if there and head not in there:
        say("warning: remote HEAD refers to nonexistent ref, unable to checkout")


# --- pull ----------------------------------------------------------------------


def pull(repo, cwd, say):
    """Fetch the upstream's remote, then merge the upstream branch; return (code, stdout).

    Everything that would refuse the merge for the repository's state is asked first. A pull
    that stopped while merging left `pull <hash>` as its marker, and finishes that hash
    without a request.
    """
    marker = unfinished_switch(repo) or ""
    stopped = marker.removeprefix("pull ") if marker.startswith("pull ") else None
    if stopped is None:
        refuse_unfinished_switch(repo)
    branch = read_head(repo)[0]
    if branch is None:
        raise TgitError("You are not currently on a branch, so there is nothing to pull into.")
    follows = config.upstream(repo, branch)
    if follows is None:
        raise TgitError("There is no tracking information for the current branch.")
    remote, there = follows
    server = _server_of(repo, remote, offline=stopped is not None)
    into = "" if branch in ("main", "master") else f" into {branch}"
    message = f"Merge branch '{there}' of {server.display}{into}\n"
    if stopped is not None:
        return merge(repo, cwd, stopped, pull=message)
    if merge_head(repo) is not None or read_stages(repo)[1]:
        raise TgitError("a merge is in progress: finish or abort it before you pull")

    code, told = _fetch(repo, server, remote, False, say)
    if code:
        return code, b""
    if there not in told.branches:
        raise TgitError(
            f"Your configuration specifies to merge with the ref 'refs/heads/{there}'\n"
            "from the remote, but no such ref was fetched."
        )
    return merge(repo, cwd, told.branches[there], pull=message)
