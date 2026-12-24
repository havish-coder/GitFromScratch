"""A small Forge server for the client tests, and the twins it is compared with.

`SmallForge` speaks docs/contracts/m5.md section 5 over http.server, with forge.storage behind
it and users, tokens and roles in dicts. `World` holds two copies of one history: `mine`
(.tgit, talking to SmallForge) and `theirs` (.git, talking to a bare folder).

SMALL_FORGE_STANDIN=1 lets real Git play tgit against the server's folder. It only shows that
the twin's steps and the comparisons run; tgit's own refusals are expected to differ then.
"""

import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from collections import namedtuple
from contextlib import nullcontext, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from conftest import PINNED, run_git
from forge.storage import BadBranch, Rejected, Storage
from tgit import objects, transfer
from tgit.cli import main
from tgit.index import add
from tgit.repo import Busy, TgitError, init

STANDIN = bool(os.environ.get("SMALL_FORGE_STANDIN"))
RANK = {"read": 1, "write": 2, "admin": 3}
PASSWORD = "password-of-ada"
Request = namedtuple("Request", "kind method path headers body")


# --- the server ---------------------------------------------------------------------


class Gone(Exception):
    """A hook closed the connection."""


class _Server(ThreadingHTTPServer):
    daemon_threads = False
    block_on_close = True

    def __init__(self, forge):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.forge, self.live = forge, set()

    def get_request(self):
        sock, address = super().get_request()
        self.live.add(sock)
        return sock, address

    def shutdown_request(self, request):
        self.live.discard(request)
        super().shutdown_request(request)

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if not isinstance(error, (ConnectionError, TimeoutError)):
            self.forge.errors.append(repr(error))


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 10

    def log_message(self, *args):  # stderr belongs to the command under test
        pass

    def do_GET(self):
        self._serve()

    def do_POST(self):
        self._serve()

    # the body ------------------------------------------------------------------------

    def _chunks(self):
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            while True:
                size = int(self.rfile.readline(100).split(b";")[0], 16)
                if not size:
                    while self.rfile.readline(1000) not in (b"\r\n", b"\n", b""):
                        pass
                    return
                left = size
                while left:
                    piece = self.rfile.read(min(left, 65536))
                    if not piece:
                        raise Gone()
                    left -= len(piece)
                    yield piece
                self.rfile.read(2)
        else:
            left = int(self.headers.get("Content-Length") or 0)
            while left:
                piece = self.rfile.read(min(left, 65536))
                if not piece:
                    raise Gone()
                left -= len(piece)
                yield piece

    def _hang_up(self):
        self.close_connection = True
        with suppress(OSError):
            self.wfile.flush()
        with suppress(OSError):
            self.connection.shutdown(socket.SHUT_RDWR)

    # the answers ---------------------------------------------------------------------

    def _reply(self, status, body=b"", headers=None):
        headers = dict(headers or {})
        headers.setdefault("Content-Type", "application/json")
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        if status != 204:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def _json(self, status, value):
        self._reply(status, json.dumps(value).encode())

    def _stream(self, data, cut):
        """The object stream, chunked. `cut`: break the connection after that many bytes."""
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        data = data if cut is None else data[:cut]
        for at in range(0, len(data), 4096):
            piece = data[at : at + 4096]
            self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
        if cut is None:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        else:
            self._hang_up()

    # one request ---------------------------------------------------------------------

    def _serve(self):
        forge = self.server.forge
        parts = self.path.split("?")[0].split("/")[1:]
        kind, owner, name = "other", None, None
        if parts == ["api", "login"]:
            kind = "login"
        elif len(parts) == 5 and parts[:2] == ["api", "repos"]:
            owner, name, kind = parts[2], parts[3], parts[4]
        headers = {key.lower(): value for key, value in self.headers.items()}
        entry = Request(kind, self.command, self.path, headers, bytearray())
        forge.log.append(entry)
        body = self._chunks()
        hook = forge.take(kind)
        try:
            if "run" in hook:
                hook["run"]()
            if "answer" in hook:
                status, data, extra, early = hook["answer"]
                if not early:
                    for piece in body:
                        entry.body.extend(piece)
                self._reply(status, data, extra)
                for _ in body:  # as uvicorn: a client still sending keeps its answer
                    pass
                return
            if "cut_body" in hook:
                for piece in body:
                    entry.body.extend(piece)
                    if len(entry.body) >= hook["cut_body"]:
                        break
                return self._hang_up()
            status, data = self._route(kind, owner, name, entry, body, hook)
            for _ in body:
                pass
        except Gone:
            return self._hang_up()
        except Rejected as error:
            status, data = 409, {"error": f"rejected: {error.reason}", "reason": error.reason}
        except transfer.TooLarge:
            status, data = 413, {"error": "the push, or an object in it, is too large"}
        except transfer.BadStream:
            status, data = 422, {"error": "the object stream is not valid"}
        except BadBranch:
            status, data = 422, {"error": "branch: not a valid name, or it clashes"}
        except Busy:
            status, data = 503, {"error": "the repository is busy: try again"}
        except (ConnectionError, TimeoutError):
            raise
        except Exception as error:
            forge.errors.append(f"{self.command} {self.path}: {error!r}")
            status, data = 500, {"error": "something went wrong on the server"}
        if status is None:  # already answered
            return
        for _ in body:
            pass
        if status == 204:
            self._reply(204)
        else:
            self._json(status, data)

    def _route(self, kind, owner, name, entry, body, hook):
        forge = self.server.forge
        if kind == "login" and self.command == "POST":
            sent = json.loads(self._all(entry, body))
            if forge.users.get(sent.get("name")) != sent.get("password"):
                return 401, {"error": "wrong name or password"}
            return 200, {"token": forge.token_for(sent["name"])}

        words = self.headers.get("Authorization", "").split()
        user = forge.tokens.get(words[1]) if len(words) == 2 and words[0] == "Bearer" else None
        if user is None:
            return self._early(401, "login needed", body)
        repo_id = forge.repos.get((owner, name))
        role = forge.roles.get((repo_id, user))
        if role is None:
            return self._early(404, "no such repository", body)
        need = "write" if kind == "push" else "read"
        if RANK[role] < RANK[need]:
            return self._early(403, f"this needs the {need} role", body)

        storage = forge.storage
        if kind == "refs" and self.command == "GET":
            return 200, storage.refs(repo_id)
        if kind == "fetch" and self.command == "POST":
            sent = json.loads(self._all(entry, body))
            data = b"".join(storage.fetch(repo_id, sent["want"], sent["have"]))
            forge.streams.append(data)
            if "short" in hook:
                data = data[: hook["short"]]
            self._stream(data, hook.get("cut"))
            return None, None
        if kind == "push" and self.command == "POST":
            with tempfile.TemporaryFile() as file:
                for piece in body:
                    entry.body.extend(piece)
                    file.write(piece)
                file.seek(0)
                line = file.readline(65537)
                if len(line) > 65536 or not line.endswith(b"\n"):
                    return 422, {"error": "body: the first line must be JSON"}
                sent = json.loads(line)
                if sent["old"] is None and sent["new"] is None:
                    return 422, {"error": "old, new: they can't both be null"}
                storage.push(
                    repo_id, file, sent["branch"], sent["old"], sent["new"], sent["force"],
                    nullcontext,
                )
            if hook.get("drop_answer"):
                raise Gone()
            return 200, {key: sent[key] for key in ("branch", "old", "new")}
        return self._early(405, "method not allowed", body)

    def _all(self, entry, body):
        for piece in body:
            entry.body.extend(piece)
        return bytes(entry.body)

    def _early(self, status, text, body):
        """Answer before the body is read, then take in the rest."""
        self._json(status, {"error": text})
        for _ in body:
            pass
        return None, None


class SmallForge:
    def __init__(self, root):
        Path(root).mkdir(parents=True, exist_ok=True)
        self.storage = Storage(root)
        self.users = {"ada": PASSWORD}
        self.tokens, self.repos, self.roles = {}, {}, {}
        self.log, self.errors, self.streams, self._hooks = [], [], [], []
        self._issued = 0
        self.server = _Server(self)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.02,))
        self.thread.start()

    def stop(self):
        if self.thread is None:
            return
        self.server.shutdown()
        for sock in list(self.server.live):
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
        self.server.server_close()
        self.thread.join(10)
        assert not self.thread.is_alive()
        self.thread = None

    # accounts and repos ----------------------------------------------------------------

    def token_for(self, user):
        self._issued += 1
        token = f"secret-token-{user}-{self._issued}-Zq8"
        self.tokens[token] = user
        return token

    def add_repo(self, owner="ada", name="shop", user="ada", role="admin"):
        repo_id = len(self.repos) + 1
        self.repos[owner, name] = repo_id
        self.roles[repo_id, user] = role
        self.storage.create(repo_id)
        return repo_id

    def url(self, owner="ada", name="shop"):
        return f"{self.base}/{owner}/{name}"

    def path(self, repo_id=1):
        return self.storage.root / "repos" / str(repo_id)

    # hooks, each for the next request of one kind ---------------------------------------

    def _hook(self, kind, **what):
        self._hooks.append((kind, what))

    def take(self, kind):
        found = {}
        for item in [h for h in self._hooks if h[0] == kind]:
            if found.keys() & item[1].keys():
                continue  # the same hook twice: the second is for the request after
            found.update(item[1])
            self._hooks.remove(item)
        return found

    def answer(self, kind, status, body=b"", headers=None, early=False):
        """Replace the answer. A dict or list body is sent as JSON."""
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self._hook(kind, answer=(status, body, headers, early))

    def cut_fetch(self, n):
        self._hook("fetch", cut=n)

    def short_fetch(self, n):
        self._hook("fetch", short=n)

    def cut_push(self, n):
        self._hook("push", cut_body=n)

    def drop_push_answer(self):
        self._hook("push", drop_answer=True)

    def before(self, kind, run):
        self._hook(kind, run=run)


# --- histories -----------------------------------------------------------------------

LINES = b"one\ntwo\nthree\nfour\nfive\nsix\nseven\neight\nnine\n"
BASE = {"f": LINES, "g": b"g\n", "d/e/deep": b"deep\n", "bin": bytes(range(256)) * 3, "empty": b""}


def fast_import(gitdir, cwd, branch, files, frm=None, merge=None, message=None):
    """One commit on `branch`, on top of branch `frm` (None: a root). Loose objects."""
    message = (message or f"on {branch}\n").encode()
    out = [b"commit refs/heads/%s\n" % branch.encode()]
    out.append(b"committer Ada <ada@example.com> 1700000000 +0000\n")
    out.append(b"data %d\n%s" % (len(message), message))
    if frm:
        out.append(b"from refs/heads/%s^0\n" % frm.encode())
    if merge:
        out.append(b"merge refs/heads/%s^0\n" % merge.encode())
    for path, data in files.items():
        if data is None:
            out.append(b"D %s\n" % path.encode())
        else:
            out.append(b"M 100644 inline %s\ndata %d\n%s\n" % (path.encode(), len(data), data))
    out.append(b"\n")
    run_git(
        "-c", "fastimport.unpackLimit=100000", f"--git-dir={gitdir}",
        "fast-import", "--quiet", "--force", cwd=cwd, input=b"".join(out),
    )


def copy_tree(source, target):
    """Without permissions: Git's objects are read-only, and tests delete their copies."""
    shutil.copytree(source, target, dirs_exist_ok=True, copy_function=shutil.copyfile)


def write_files(root, files):
    for name, data in files.items():
        path = Path(root) / name
        if data is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)


def tree_of(root, skip=(".git", ".tgit")):
    """{path: bytes, or None for a folder} below `root`, repository folders left out."""
    found = {}
    for folder, dirs, files in os.walk(root):
        rel = os.path.relpath(folder, root).replace("\\", "/")
        dirs[:] = [d for d in dirs if d not in skip]
        prefix = "" if rel == "." else rel + "/"
        for name in dirs:
            found[prefix + name + "/"] = None
        for name in files:
            found[prefix + name] = (Path(folder) / name).read_bytes()
    return found


def config_text(url, branch="main"):
    return (
        f'[remote "origin"]\n\turl = {url}\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n'
        f'[branch "{branch}"]\n\tremote = origin\n\tmerge = refs/heads/{branch}\n'
    ).encode()


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    """shop.git with main, x and gone; `theirs`, its clone; `mine`, the same as .tgit."""
    root = tmp_path_factory.mktemp("forge-template")
    bare, theirs, mine = root / "ada" / "shop.git", root / "theirs", root / "mine"
    bare.parent.mkdir()
    mine.mkdir()
    run_git("init", "-q", "--bare", "--template=", str(bare), cwd=root)
    fast_import(bare, root, "main", BASE, message="first\n")
    fast_import(bare, root, "x", {"x": b"x\n"}, frm="main")
    fast_import(bare, root, "gone", {"gone": b"gone\n"}, frm="main")
    fast_import(bare, root, "main", {"g": b"g\nmore\n"}, frm="main", message="second\n")
    run_git("clone", "-q", "--template=", bare.as_posix(), str(theirs), cwd=root)
    shutil.rmtree(theirs / ".git" / "logs", ignore_errors=True)

    repo = init(mine)
    for part in ("objects", "refs"):
        copy_tree(bare / part, repo / part)
    remote = repo / "refs" / "remotes" / "origin"
    remote.mkdir(parents=True)
    for name in ("main", "x", "gone"):
        shutil.move(repo / "refs" / "heads" / name, remote / name)
    shutil.copyfile(remote / "main", repo / "refs" / "heads" / "main")
    (remote / "HEAD").write_bytes(b"ref: refs/remotes/origin/main\n")
    for name, data in tree_of(theirs).items():
        if data is not None:
            write_files(mine, {name: data})
    add(repo, mine, ["."])
    return root


# --- the twins -------------------------------------------------------------------------


class World:
    def __init__(self, root, forge, monkeypatch, capsysbinary):
        self.root, self.forge = root, forge
        self.monkeypatch, self.capsys = monkeypatch, capsysbinary
        self.repo_id = forge.add_repo()
        self.srv = forge.path(self.repo_id)
        self.bare = root / "ada" / "shop.git"
        self.mine, self.theirs = root / "mine", root / "theirs"
        self.url = forge.url()
        if STANDIN:
            import _winapi

            (root / "standin" / "ada").mkdir(parents=True, exist_ok=True)
            for name in ("shop", "shop.git"):
                _winapi.CreateJunction(str(self.srv), str(root / "standin" / "ada" / name))
            self.url = (root / "standin" / "ada" / "shop").as_posix()
        self.token = forge.token_for("ada")
        self.seen = []  # every byte tgit has written to stdout or stderr
        home = Path(os.environ["TINYFORGE_HOME"])
        home.mkdir(parents=True, exist_ok=True)
        entry = {forge.base: {"name": "ada", "token": self.token}}
        (home / "credentials.json").write_bytes(json.dumps(entry).encode())

    # setting up ------------------------------------------------------------------------

    def filled(self, template):
        """The template's history on both sides, both cloned."""
        copy_tree(template / "ada" / "shop.git", self.bare)
        for part in ("objects", "refs"):
            copy_tree(self.bare / part, self.srv / part)
        self._clones(template)
        return self

    def empty(self):
        """Empty repos on both sides, and two clones without a commit."""
        self.bare.parent.mkdir(parents=True, exist_ok=True)
        run_git("init", "-q", "--bare", "--template=", str(self.bare), cwd=self.root)
        run_git("clone", "-q", "--template=", self.bare.as_posix(), str(self.theirs), cwd=self.root)
        init(self.mine)
        (self.mine / ".tgit" / "config").write_bytes(config_text(self.url))
        return self

    def _clones(self, template):
        copy_tree(template / "theirs", self.theirs)
        copy_tree(template / "mine", self.mine)
        config = self.theirs / ".git" / "config"
        old = (template / "ada" / "shop.git").as_posix().encode()
        config.write_bytes(config.read_bytes().replace(old, self.bare.as_posix().encode()))
        (self.mine / ".tgit" / "config").write_bytes(config_text(self.url))

    def another(self, template, name):
        """A second pair of clones of the same two servers, for a second person."""
        other = object.__new__(World)
        other.__dict__.update(self.__dict__)
        other.mine, other.theirs = self.root / f"mine-{name}", self.root / f"theirs-{name}"
        other._clones(template)
        return other

    # running ---------------------------------------------------------------------------

    def tg(self, *args, cwd=None):
        cwd = cwd or self.mine
        if STANDIN:
            return self._stand_in(args, cwd)
        self.monkeypatch.chdir(cwd)
        self.capsys.readouterr()
        try:
            code = main(list(args))
        except SystemExit as exit:
            code = exit.code
        finally:
            self.monkeypatch.chdir(self.root)  # never keep a test folder in use
        out, err = self.capsys.readouterr()
        self.seen += [out, err]
        return code or 0, out, err

    def _stand_in(self, args, cwd):
        args = list(args)
        if args[0] == "clone":
            result = run_git(*args, cwd=cwd, check=False)
            if result.returncode == 0:
                folder = args[2] if len(args) > 2 else "shop"
                (Path(cwd) / folder / ".git").rename(Path(cwd) / folder / ".tgit")
        else:
            if args[0] == "pull":
                args.append("--no-rebase")
            result = run_git("--git-dir=.tgit", "--work-tree=.", *args, cwd=cwd, check=False)
        code, out, err = result.returncode, result.stdout, result.stderr
        # A plain refusal is `fatal:` and 128 in tgit; rejections and conflicts stay 1.
        kept = (b"CONFLICT", b"[rejected]", b"rejected]", b"unable to update local ref")
        if code and not any(word in out + err for word in kept):
            code, out = 128, b""
            err = err if err.startswith(b"fatal: ") else b"fatal: " + err
        self.seen += [out, err]
        return code, shown(out), without_remote_lines(err)

    def gt(self, *args, cwd=None, check=False):
        return run_git(*args, cwd=cwd or self.theirs, check=check)

    # changes ---------------------------------------------------------------------------

    def on_server(self, branch, files, frm="same", **more):
        """Someone else commits: the same commit on both servers."""
        frm = branch if frm == "same" else frm
        for gitdir in (self.srv, self.bare):
            fast_import(gitdir, self.root, branch, files, frm=frm, **more)
        return self.tip(branch)

    def server_git(self, *args):
        for gitdir in (self.srv, self.bare):
            run_git(f"--git-dir={gitdir}", *args, cwd=self.root)

    def delete_on_server(self, branch):
        self.server_git("update-ref", "-d", f"refs/heads/{branch}")

    def tip(self, branch="main"):
        return labels(self.srv)[f"refs/heads/{branch}"][0]

    def write(self, files):
        for root in (self.mine, self.theirs):
            write_files(root, files)

    def stage(self, files):
        self.write(files)
        self.gt("add", "--", *files, check=True)
        code, _, err = self.tg("add", *files)
        assert code == 0, err

    def commit(self, files, message):
        """The same commit in both clones."""
        self.stage(files)
        self.gt("commit", "-q", "-m", message, check=True)
        code, _, err = self.tg("commit", "-m", message)
        assert code == 0, err
        assert self.head() == self.gt_head()

    def both(self, *args):
        """A command that isn't under test, run on both sides."""
        self.gt(*args, check=True)
        code, _, err = self.tg(*args)
        assert code == 0, err

    def head(self):
        return self._rev(self.mine / ".tgit")

    def gt_head(self):
        return self._rev(self.theirs / ".git")

    def _rev(self, gitdir):
        data = (gitdir / "HEAD").read_bytes().decode().strip()
        if data.startswith("ref: "):
            return labels(gitdir)[data.removeprefix("ref: ")][0]
        return data

    def adopt(self):
        """Git named its bare folder in the merge message, tgit names the URL. Give the twin
        tgit's words, and so the same hash, and check that tgit made exactly that commit."""
        raw = self.gt("cat-file", "commit", "HEAD", check=True)
        swapped = raw.replace(self.bare.as_posix().removesuffix(".git").encode(), self.url.encode())
        assert swapped != raw, raw
        oid = run_git(
            "hash-object", "-w", "-t", "commit", "--stdin", cwd=self.theirs, input=swapped
        ).decode().strip()
        self.gt("update-ref", "HEAD", oid, check=True)
        assert self.head() == oid, objects.read_object(self.mine / ".tgit", self.head())[1]

    # comparing -------------------------------------------------------------------------

    def normal(self, data):
        """The two URLs, in one form."""
        bare = self.bare.as_posix().encode()
        url = self.url.encode()
        for url in (url + b".git", url, bare, bare.removesuffix(b".git")):
            data = data.replace(url, b"URL")
        return data

    def labels(self, gitdir):
        return labels(gitdir)

    def settings(self, path):
        return [self.normal(line.encode()) for line in settings(path)]

    def same(self):
        """Refs, HEAD, config, index, files and both servers are alike; nothing is left over."""
        repo, gitdir = self.mine / ".tgit", self.theirs / ".git"
        assert self.labels(repo) == self.labels(gitdir)
        assert (repo / "HEAD").read_bytes() == (gitdir / "HEAD").read_bytes()
        assert self.settings(repo / "config") == self.settings(gitdir / "config")
        assert tree_of(self.mine) == tree_of(self.theirs)
        code, stage, err = self.tg("ls-files", "--stage")
        assert (code, stage) == (0, self.gt("ls-files", "--stage", check=True)), err
        assert self.labels(self.srv) == self.labels(self.bare)
        self.clean()

    def clean(self, repo=None):
        """No lock, no temp file, no marker."""
        repo = repo or self.mine / ".tgit"
        allowed = {"HEAD", "config", "index", "objects", "refs", "MERGE_HEAD", "MERGE_MSG", "ORIG_HEAD", "FETCH_HEAD"}
        if not STANDIN:
            assert {p.name for p in repo.iterdir()} <= allowed
            assert not [p for p in repo.rglob("*") if p.name.endswith(".lock")]
            assert not [p for p in (repo / "objects").rglob("tmp*")]

    def run(self, *args, theirs=None, code=0, cwd=None, gt_cwd=None):
        """The same command on both sides; returns (Git's result, tgit's) normalized."""
        theirs = theirs or ((*args, "--no-rebase") if args[0] == "pull" else args)
        expected = self.gt(*theirs, cwd=gt_cwd)
        assert expected.returncode == code, (theirs, expected.stdout, expected.stderr)
        got, out, err = self.tg(*args, cwd=cwd)
        assert got == code, (args, out, err)
        assert b"Traceback" not in err
        return expected, (got, self.normal(out), self.normal(err))

    def like_git(self, *args, theirs=None, code=0, stdout=True, stderr=True, same=True):
        expected, (_, out, err) = self.run(*args, theirs=theirs, code=code)
        if stdout:
            assert out == self.normal(shown(expected.stdout)), args
        if stderr:
            assert err == self.normal(without_remote_lines(expected.stderr)), args
        if same:
            self.same()
        return out, err


def shown(out):
    """Git's stdout without what tgit does differently: no diffstat, `Merge made.`, and no
    `Your branch is ...` report."""
    told = (b"Your branch ", b"and have ", b'  (use "git ')
    lines = [
        line
        for line in out.split(b"\n")
        if not (line.startswith(b" ") and b" | " in line) and not line.startswith(told)
    ]
    return b"\n".join(lines).replace(b"Merge made by the 'ort' strategy.", b"Merge made.")


def without_remote_lines(err):
    """What Git's server side prints; SmallForge sends only a reason."""
    return b"".join(x for x in err.splitlines(True) if not x.startswith(b"remote: "))


def labels(gitdir):
    """{ref: (hash, target of a symref or None)}, loose and packed. Without running Git."""
    gitdir = Path(gitdir)
    found = {}
    packed = gitdir / "packed-refs"
    if packed.exists():
        for line in packed.read_bytes().decode().splitlines():
            if not line.startswith(("#", "^")):
                oid, name = line.split(" ", 1)
                found[name] = (oid, None)
    symbolic = {}
    for path in (gitdir / "refs").rglob("*"):
        if path.is_file():
            name = path.relative_to(gitdir).as_posix()
            data = path.read_bytes().decode().strip()
            if data.startswith("ref: "):
                symbolic[name] = data.removeprefix("ref: ")
            else:
                found[name] = (data, None)
    for name, target in symbolic.items():
        if target in found:  # as for-each-ref: one that leads nowhere is not listed
            found[name] = (found[target][0], target)
    return found


def settings(path):
    """The config as sorted `section.sub.key=value` lines, [core] left out."""
    found, section = [], ""
    for line in Path(path).read_bytes().decode().splitlines():
        line = line.strip()
        if line.startswith("["):
            name, _, sub = line[1:-1].partition(" ")
            section = name.lower() + ("." + sub.strip('"') if sub else "")
        elif line and section != "core":
            key, _, value = line.partition("=")
            found.append(f"{section}.{key.strip().lower()}={value.strip()}")
    return sorted(found)


def complete(repo, *more):
    """No label (nor `more`) names a commit with anything missing. Blobs count too."""
    repo = Path(repo)
    tips = set(more)
    for path in (repo / "refs").rglob("*"):
        if path.is_file() and not path.name.endswith(".lock"):
            data = path.read_bytes().decode().strip()
            if not data.startswith("ref: "):
                tips.add(data)
    for name in ("HEAD", "MERGE_HEAD"):
        if (repo / name).exists():
            data = (repo / name).read_bytes().decode().strip()
            if not data.startswith("ref: "):
                tips.add(data)
    for oid in transfer.reachable(repo, sorted(tips)):
        assert (repo / "objects" / oid[:2] / oid[2:]).is_file(), f"{oid} is missing in {repo}"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """No user's Git, credentials, home folder or proxy."""
    for key in list(os.environ):
        upper = key.upper()
        if upper.startswith("GIT_") or upper.endswith("_PROXY") or upper == "EMAIL":
            monkeypatch.delenv(key)
    for key, value in PINNED.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("TINYFORGE_HOME", str(home / ".tinyforge"))


@pytest.fixture
def servers(tmp_path):
    """servers() starts one more SmallForge; all are stopped at the end."""
    started = []

    def start():
        forge = SmallForge(tmp_path / f"forge{len(started)}")
        started.append(forge)
        return forge

    yield start
    for forge in started:
        forge.stop()
    assert [e for forge in started for e in forge.errors] == []


@pytest.fixture
def new_world(tmp_path, servers, monkeypatch, capsysbinary, isolated):
    def make():
        return World(tmp_path, servers(), monkeypatch, capsysbinary)

    return make


@pytest.fixture
def world(new_world, template):
    return new_world().filled(template)


def wait_until(test, seconds=10):
    deadline = time.monotonic() + seconds
    while not test():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)
