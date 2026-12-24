"""M5: login, URLs, answers that can't be trusted, and what survives a stop.

The server is tests/small_forge.py. The invariant for every stop, cut and lie: no label ever
names a commit with anything missing, and the same command again finishes the job.
"""

import contextlib
import getpass
import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from small_forge import (  # noqa: F401
    BASE,
    LINES,
    PASSWORD,
    complete,
    config_text,
    isolated,
    labels,
    new_world,
    servers,
    template,
    tree_of,
    world,
)
from tgit import forge_api, objects, refs, transfer, worktree
from tgit.repo import init

NEW = {"n": b"new\n", "sub/dir/blob": bytes(range(256)), "sub/empty": b""}
API = "/api/repos/ada/shop"


def changed(old, new):
    return LINES.replace(old + b"\n", new + b"\n")


def files_of(folder):
    """Every file below `folder`, .tgit and its objects included."""
    return tree_of(folder, skip=())


def assert_token_nowhere(world):
    """Not in any output of tgit, nor in any file of a clone."""
    haystacks = [*world.seen]
    for root in (world.root / "mine", world.root / "c-mine", world.root / "shop"):
        if root.exists():
            haystacks += [data for data in files_of(root).values() if data]
    for token in world.forge.tokens:
        assert not any(token.encode() in data for data in haystacks), token


def assert_fatal(result, *needles):
    code, out, err = result
    assert code == 128, (code, out, err)
    assert b"fatal: " in err and b"Traceback" not in err, err
    for needle in needles:
        assert needle.encode() in err, err
    return err


def set_url(world, url):
    # Quoted, or a "#" in it would start a comment.
    (world.mine / ".tgit" / "config").write_bytes(config_text(f'"{url}"'))


# --- the helpers themselves (these pass before there is any client) -----------------------


def call(world, method, path, body=None, token=True, **kwargs):
    port = int(world.forge.base.rsplit(":", 1)[1])
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {"Authorization": f"Bearer {world.token}"} if token else {}
    try:
        connection.request(method, path, body, headers, **kwargs)
        answer = connection.getresponse()
        return answer.status, answer.read()
    finally:
        connection.close()


def test_small_forge_serves_login_refs_and_a_fetch_stream(world, tmp_path):
    sent = json.dumps({"name": "ada", "password": PASSWORD})
    status, body = call(world, "POST", "/api/login", sent)
    assert status == 200 and json.loads(body)["token"] in world.forge.tokens
    status, body = call(world, "GET", API + "/refs")
    told = json.loads(body)
    assert status == 200 and told["head"] == "main"
    assert set(told["branches"]) == {"main", "x", "gone"}
    wants = list(told["branches"].values())
    status, stream = call(world, "POST", API + "/fetch", json.dumps({"want": wants, "have": []}))
    assert status == 200
    repo = init(tmp_path / "received")
    limits = transfer.Limits(None, None, None, None)
    assert transfer.receive(repo, io.BytesIO(stream), wants, [], limits) > 5
    assert call(world, "GET", API + "/refs", token=False)[0] == 401
    assert call(world, "GET", "/api/repos/ada/nosuch/refs")[0] == 404


def test_small_forge_takes_a_chunked_push_and_gives_409_reasons(world):
    tip = world.tip()
    repo = world.mine / ".tgit"

    def body():
        line = {"branch": "nu", "old": None, "new": tip, "force": False}
        yield json.dumps(line).encode() + b"\n"
        yield from transfer.pack(repo, transfer.missing(repo, [tip], []))

    status, answer = call(world, "POST", API + "/push", body(), encode_chunked=True)
    assert (status, world.tip("nu")) == (200, tip), answer
    status, answer = call(world, "POST", API + "/push", body(), encode_chunked=True)
    assert (status, json.loads(answer)["reason"]) == (409, "fetch first"), answer
    assert world.forge.log[-1].headers["transfer-encoding"] == "chunked"


def test_small_forge_hooks_cut_replace_and_drop(world):
    want = json.dumps({"want": [world.tip()], "have": []})
    ran = []
    world.forge.cut_fetch(30)
    with pytest.raises(http.client.IncompleteRead):
        call(world, "POST", API + "/fetch", want)
    world.forge.short_fetch(30)
    assert len(call(world, "POST", API + "/fetch", want)[1]) == 30
    world.forge.answer("refs", 503, {"error": "busy"})
    world.forge.before("refs", lambda: ran.append(True))
    assert call(world, "GET", API + "/refs") == (503, b'{"error": "busy"}')
    assert ran == [True]
    line = {"branch": "nu", "old": None, "new": world.tip(), "force": False}
    data = json.dumps(line).encode() + b"\n"
    data += b"".join(transfer.pack(world.mine / ".tgit", []))
    world.forge.drop_push_answer()
    with pytest.raises((ConnectionError, http.client.HTTPException)):
        call(world, "POST", API + "/push", data)
    assert world.tip("nu") == world.tip()  # done, only the answer was lost
    world.forge.cut_push(5)
    with pytest.raises((ConnectionError, http.client.HTTPException)):
        call(world, "POST", API + "/push", data)


# --- login ---------------------------------------------------------------------------------


@pytest.fixture
def typed(monkeypatch):
    """typed(password=...): what `input` and `getpass` will answer. The fake `input` writes
    its prompt to stdout, as the real one does."""

    def answer(name="ada", password=PASSWORD):
        def fake_input(prompt=""):
            sys.stdout.write(str(prompt))
            return name

        monkeypatch.setattr("builtins.input", fake_input)
        monkeypatch.setattr(getpass, "getpass", lambda *a, **k: password)
        # for `from getpass import getpass`, which then reads the piped line
        monkeypatch.setattr(sys, "stdin", io.StringIO(password + "\n"))

    return answer


def credentials_file():
    return Path(os.environ["TINYFORGE_HOME"]) / "credentials.json"


def credentials():
    path = credentials_file()
    return json.loads(path.read_bytes()) if path.exists() else {}


def test_login_stores_the_token_under_the_server_address(world, typed):
    credentials_file().unlink()
    typed()
    code, out, err = world.tg("login", world.forge.base)
    assert code == 0, err
    entry = credentials()[world.forge.base]
    assert entry["name"] == "ada" and world.forge.tokens[entry["token"]] == "ada"
    assert b"name" not in out.lower() and b"password" not in out.lower()  # no prompt there
    for secret in (entry["token"], PASSWORD):
        assert secret.encode() not in out + err
    assert "authorization" not in world.forge.log[-1].headers
    code, _, err = world.tg("fetch")
    assert code == 0, err
    assert_token_nowhere(world)


@pytest.mark.parametrize("spelled", ["HTTP://LocalHost:{port}", "http://localhost:{port}/"])
def test_login_address_is_lower_case_and_has_no_path(world, typed, spelled):
    credentials_file().unlink()
    typed()
    port = world.forge.base.rsplit(":", 1)[1]
    code, _, err = world.tg("login", spelled.format(port=port))
    assert code == 0, err
    assert list(credentials()) == [f"http://localhost:{port}"]


def test_login_keeps_the_other_servers_entries(world, typed, servers):
    typed()
    second = servers()
    code, _, err = world.tg("login", second.base)
    assert code == 0, err
    assert set(credentials()) == {world.forge.base, second.base}
    assert credentials()[world.forge.base]["token"] == world.token


def test_login_with_a_wrong_password_keeps_the_old_entry(world, typed):
    typed(password="not-the-password")
    before = credentials()
    err = assert_fatal(world.tg("login", world.forge.base))
    assert b"not-the-password" not in err
    assert credentials() == before


@pytest.mark.parametrize(
    "url, address",
    [
        (None, None),
        ("http://Example.INVALID/ada/shop", "http://example.invalid:80"),
        ("https://example.invalid/ada/shop.git", "https://example.invalid:443"),
    ],
    ids=["this server", "http default port", "https default port"],
)
def test_without_a_token_a_command_names_tgit_login_before_any_request(world, url, address):
    credentials_file().unlink()
    if url:
        set_url(world, url)
    assert_fatal(world.tg("fetch"), f"tgit login {address or world.forge.base}")
    assert world.forge.log == []


def test_a_token_goes_only_to_its_own_server(world, servers):
    second = servers()
    second.add_repo()
    set_url(world, second.url())
    assert_fatal(world.tg("fetch"), f"tgit login {second.base}")
    assert world.forge.log == [] and second.log == []


def test_every_request_carries_the_token_only_in_the_bearer_header(world):
    world.on_server("main", NEW)
    world.like_git("pull")
    world.commit({"mine": b"m\n"}, "mine")
    world.like_git("push")
    assert {r.kind for r in world.forge.log} == {"refs", "fetch", "push"}
    for request in world.forge.log:
        assert request.headers["authorization"] == f"Bearer {world.token}"
        assert world.token not in request.path and world.token.encode() not in request.body
        assert "cookie" not in request.headers
    assert world.forge.log[-1].headers["transfer-encoding"] == "chunked"
    assert_token_nowhere(world)


# --- URLs ----------------------------------------------------------------------------------

BAD_URLS = {
    "another scheme": "ftp://{host}/ada/shop",
    "no scheme": "{host}/ada/shop",
    "name and password": "http://ada:hunter2secret@{host}/ada/shop",
    "name": "http://hunter2secret@{host}/ada/shop",
    "query": "http://{host}/ada/shop?x=1",
    "fragment": "http://{host}/ada/shop#f",
    "one part": "http://{host}/ada",
    "three parts": "http://{host}/ada/shop/more",
}


@pytest.mark.parametrize("what", BAD_URLS)
def test_a_url_of_another_shape_is_fatal_before_any_request(world, what):
    url = BAD_URLS[what].format(host=world.forge.base.removeprefix("http://"))
    cloned = assert_fatal(world.tg("clone", url, "target", cwd=world.root))
    set_url(world, url)
    fetched = assert_fatal(world.tg("fetch"))
    assert b"hunter2secret" not in cloned + fetched
    assert world.forge.log == []
    assert not (world.root / "target").exists()


@pytest.mark.parametrize("suffix", ["", "/", ".git", ".git/"])
def test_a_url_may_end_in_git_and_a_slash(world, suffix):
    set_url(world, world.url + suffix)
    tip = world.on_server("main", NEW)
    code, _, err = world.tg("fetch")
    assert code == 0, err
    assert labels(world.mine / ".tgit")["refs/remotes/origin/main"][0] == tip
    assert err.splitlines()[0] == f"From {world.url}".encode(), err


@pytest.mark.parametrize(
    "extra",
    [
        b"\tfetch = +refs/heads/main:refs/remotes/origin/main\n",
        b"\turl = http://127.0.0.1:1/a/b\n",
        b"\tpushurl = http://127.0.0.1:1/a/b\n",
    ],
    ids=["second refspec", "second url", "pushurl"],
)
@pytest.mark.parametrize("command", ["fetch", "push"])
def test_a_remote_that_tgit_cannot_follow_exactly_is_refused(world, extra, command):
    config = world.mine / ".tgit" / "config"
    text = config.read_bytes().replace(b'[branch "main"]', extra + b'[branch "main"]')
    config.write_bytes(text)
    assert_fatal(world.tg(command))
    assert world.forge.log == []


# --- answers that can't be trusted ---------------------------------------------------------

BAD_REFS = {
    "not JSON": b"<html>hello</html>",
    "cut JSON": b'{"head": "main", "branches": {',
    "a list": b"[]",
    "deep": b"[" * 100_000,
    "branches is a list": {"head": "main", "branches": []},
    "head is a number": {"head": 5, "branches": {}},
    "no branches": {"head": "main"},
    "short hash": {"head": "main", "branches": {"main": "abc123"}},
    "hash is a number": {"head": "main", "branches": {"main": 7}},
    "hash with a path": {"head": "main", "branches": {"main": "../" * 13 + "a"}},
    "huge": b'{"head":"main","branches":{}' + b" " * (64 * 1024 * 1024) + b"}",
}


@pytest.mark.parametrize("what", BAD_REFS)
def test_an_answer_of_the_wrong_shape_is_fatal_and_changes_nothing(world, what):
    before = files_of(world.mine)
    world.forge.answer("refs", 200, BAD_REFS[what])
    assert_fatal(world.tg("fetch"))
    assert files_of(world.mine) == before


@pytest.mark.parametrize("name", ["../../../../escaped", "a..b", "x.lock", "a b", "/abs", "con"])
def test_a_branch_name_from_the_server_cannot_leave_its_place(world, name):
    world.forge.answer("refs", 200, {"head": "main", "branches": {name: world.tip()}})
    code, _, err = world.tg("fetch")
    assert code in (1, 128) and b"Traceback" not in err and b"usage:" not in err, (code, err)
    assert list(world.root.rglob("*escaped*")) == []
    assert "refs/remotes/origin/x" in labels(world.mine / ".tgit")
    complete(world.mine / ".tgit")


@pytest.mark.parametrize("body", [b"junk", b"", b"TGITOBJ1\n"], ids=["junk", "empty", "start"])
def test_a_fetch_answer_that_is_no_object_stream_changes_nothing(world, body):
    world.on_server("main", NEW)
    before = files_of(world.mine)
    world.forge.answer("fetch", 200, body)
    assert_fatal(world.tg("fetch"))
    assert files_of(world.mine) == before


def test_a_garbled_answer_to_push_is_fatal_and_moves_no_label(world):
    world.commit({"mine": b"m\n"}, "mine")
    before = labels(world.mine / ".tgit")
    world.forge.answer("push", 200, b"<html>")
    assert_fatal(world.tg("push"))
    assert labels(world.mine / ".tgit") == before


def test_server_text_is_shown_without_control_characters_and_cut(world):
    hostile = "no\x1b[31m\x07\r\x00\x9b entry " + "A" * 5000
    world.forge.answer("refs", 403, {"error": hostile})
    err = assert_fatal(world.tg("fetch"), "entry")
    assert not [byte for byte in err if byte < 32 and byte != 10], err
    assert "\x9b".encode() not in err
    assert 100 < err.count(b"A") <= 200, len(err)


STATUSES = {
    401: ("login needed", ["tgit login"]),
    403: ("this needs the write role", ["this needs the write role"]),
    413: ("the push is too large", ["the push is too large"]),
    422: ("branch: not a valid name", ["branch: not a valid name"]),
    500: ("something went wrong on the server", []),
    503: ("the repository is busy", ["the repository is busy", "again"]),
}


@pytest.mark.parametrize("early", [False, True], ids=["after the body", "before the body"])
@pytest.mark.parametrize("status", STATUSES)
def test_an_error_answer_to_push_is_fatal_and_says_why(world, status, early):
    text, needles = STATUSES[status]
    world.commit({"big": hashlib.shake_256(b"big").digest(2_000_000)}, "big")
    before = labels(world.mine / ".tgit")
    world.forge.answer("push", status, {"error": text}, early=early)
    assert_fatal(world.tg("push"), *needles)
    assert labels(world.mine / ".tgit") == before
    assert_token_nowhere(world)


@pytest.mark.parametrize("kind", ["refs", "fetch"])
@pytest.mark.parametrize("status", STATUSES)
def test_an_error_answer_to_fetch_is_fatal_and_changes_nothing(world, status, kind):
    text, needles = STATUSES[status]
    world.on_server("main", NEW)
    before = files_of(world.mine)
    world.forge.answer(kind, status, {"error": text})
    assert_fatal(world.tg("fetch"), *needles)
    assert files_of(world.mine) == before


def test_404_says_the_repository_is_not_found(world):
    set_url(world, world.forge.url("ada", "nosuch"))
    assert_fatal(world.tg("fetch"), f"repository '{world.forge.url('ada', 'nosuch')}' not found")


def test_a_reader_cannot_push(world):
    world.forge.roles[world.repo_id, "ada"] = "read"
    world.commit({"mine": b"m\n"}, "mine")
    assert_fatal(world.tg("push"), "this needs the write role")


@pytest.mark.parametrize("body", [b"<html>bad gateway</html>", b"", b"[1]", b'{"error": 5}'])
def test_an_error_body_that_is_not_as_promised_is_still_fatal(world, body):
    world.forge.answer("refs", 502, body)
    assert_fatal(world.tg("fetch"))


@pytest.mark.parametrize("kind", ["refs", "fetch", "push", "login"])
@pytest.mark.parametrize("status", [301, 302, 307])
def test_a_redirect_is_fatal_and_never_followed(world, servers, typed, kind, status):
    second = servers()
    world.on_server("topic", NEW, frm="main")
    if kind == "push":
        world.commit({"mine": b"m\n"}, "mine")
    world.forge.answer(kind, status, headers={"Location": second.base + "/api/login"})
    typed()
    args = {"push": ["push"], "login": ["login", world.forge.base]}.get(kind, ["fetch"])
    assert_fatal(world.tg(*args))
    assert second.log == []
    assert len([r for r in world.forge.log if r.kind == kind]) == 1


@pytest.mark.parametrize("command", ["fetch", "pull", "push", "clone"])
def test_no_connection_is_unable_to_access(world, command):
    world.forge.stop()
    args = ["clone", world.url, str(world.root / "target")] if command == "clone" else [command]
    assert_fatal(world.tg(*args), "unable to access '" + world.url)
    assert not (world.root / "target").exists()
    assert_token_nowhere(world)


# --- a fetch answer that breaks off --------------------------------------------------------


def cut_points(stream):
    """Around every record border, inside records, and just before the end."""
    points, at = {0, 1, 8, 9, 10}, 9
    while stream[at : at + 20] != bytes(20):
        size = int.from_bytes(stream[at + 20 : at + 24], "big")
        points |= {at, at + 10, at + 20, at + 24, at + 24 + size // 2}
        at += 24 + size
    points |= {at, at + 10, at + 20, len(stream) - 1}
    return sorted(p for p in points if p < len(stream))


@pytest.mark.parametrize("how", ["cut_fetch", "short_fetch"])
def test_a_fetch_answer_cut_anywhere_moves_nothing_and_leaves_nothing(world, how):
    world.on_server("main", {"n": b"new\n", "sub/empty": b""})
    tip = world.on_server("topic", {"t": bytes(range(256))}, frm="main")
    before = files_of(world.mine)
    world.forge.cut_fetch(0)  # to learn the stream that answers this client's own request
    assert_fatal(world.tg("fetch"))
    stream = world.forge.streams[-1]
    assert bytes.fromhex(tip) in stream
    points = cut_points(stream)
    assert len(points) > 20
    for point in points:
        getattr(world.forge, how)(point)
        assert_fatal(world.tg("fetch"))
        assert files_of(world.mine) == before, point
    assert world.forge.streams == [stream] * (len(points) + 1)  # the borders stayed put
    world.like_git("fetch")
    complete(world.mine / ".tgit")


def test_a_clone_whose_fetch_answer_breaks_off_leaves_nothing(world):
    for how, point in (("cut_fetch", 100), ("short_fetch", 100), ("cut_fetch", 0)):
        getattr(world.forge, how)(point)
        assert_fatal(world.tg("clone", world.url, cwd=world.root))
        assert not (world.root / "shop").exists(), (how, point)
    (world.root / "shop").mkdir()
    world.forge.cut_fetch(100)
    assert_fatal(world.tg("clone", world.url, cwd=world.root))
    assert list((world.root / "shop").iterdir()) == []
    code, _, err = world.tg("clone", world.url, cwd=world.root)
    assert code == 0, err


# --- the client is stopped at every step on disk -------------------------------------------


class Die(BaseException):
    """The process is gone: nothing tgit does after this reaches the disk."""


@contextmanager
def disk_steps(monkeypatch, root, fail_at=None, error=None):
    """As in test_switch, but only what lies below `root` counts, also after a Die: the
    server runs in this process and must live on."""
    log, dead = [], []
    real = {n: getattr(os, n) for n in ("rename", "replace", "unlink", "remove", "rmdir")}

    def wrap(name):
        def step(*args, **kwargs):
            moving = name in ("rename", "replace")
            path = Path(os.path.abspath(args[1 if moving else 0]))
            if not path.is_relative_to(root):
                return real[name](*args, **kwargs)
            if dead:
                raise Die()
            if name in ("unlink", "remove") and (
                path.name.endswith(".lock") or not os.path.lexists(path)
            ):
                return real[name](*args, **kwargs)
            log.append((name, path.relative_to(root).as_posix()))
            if len(log) - 1 == fail_at:
                if isinstance(error, Die):
                    dead.append(True)
                raise error
            return real[name](*args, **kwargs)

        return step

    with monkeypatch.context() as patch:
        for name in real:
            patch.setattr(os, name, wrap(name))
        yield log


ERRORS = {"error": lambda: OSError(5, "injected"), "ctrl-c": KeyboardInterrupt, "death": Die}


def stopped(world, args, how, number, root, cwd=None):
    """Run `args`, stopping at disk step `number`. False: there is no such step."""
    with disk_steps(world.monkeypatch, root, number, ERRORS[how]()) as log:
        try:
            world.tg(*args, cwd=cwd)
        except (Die, KeyboardInterrupt):
            pass
    return len(log) > number


def state(world, folder):
    repo = folder / ".tgit"
    code, index, err = world.tg("ls-files", "--stage", cwd=folder)
    assert code == 0, err
    merge = [
        (repo / n).read_bytes() if (repo / n).exists() else None
        for n in ("MERGE_HEAD", "MERGE_MSG", "SWITCHING")
    ]
    return labels(repo), (repo / "HEAD").read_bytes(), tree_of(folder), index, merge


def prepare(world, what):
    world.on_server("main", {"f": changed(b"two", b"TWO"), "n": b"n\n", "g": None})
    if what == "pull merge":
        world.commit({"f": changed(b"eight", b"EIGHT")}, "mine")
    if what == "pull conflict":
        world.commit({"f": changed(b"two", b"MINE")}, "mine")
    return "fetch" if what == "fetch" else "pull"


@pytest.mark.parametrize("how", ERRORS)
@pytest.mark.parametrize("what", ["fetch", "pull fast-forward", "pull merge", "pull conflict"])
def test_a_stop_at_any_step_is_finished_by_the_same_command(world, what, how):
    command = prepare(world, what)
    mine, saved = world.mine, world.root / "saved"
    shutil.copytree(mine, saved)

    def restore():
        shutil.rmtree(mine)
        shutil.copytree(saved, mine)

    before = state(world, mine)
    with disk_steps(world.monkeypatch, mine) as log:
        clean_code, _, err = world.tg(command)
    assert clean_code == (1 if what == "pull conflict" else 0), err
    total, clean = len(log), state(world, mine)
    assert clean != before and total >= 2, log

    for number in range(total):
        restore()
        assert stopped(world, [command], how, number, mine), (number, log)
        if how == "death":
            for lock in (mine / ".tgit").rglob("*.lock"):
                lock.unlink()
        where = (number, log[number])
        complete(mine / ".tgit")
        if state(world, mine) == clean:
            continue
        marker = mine / ".tgit" / "SWITCHING"
        finishing = marker.exists() and marker.read_bytes().startswith(b"pull ")
        if finishing:
            assert b"tgit pull" in world.tg("status")[1], where
        world.forge.log.clear()
        code, _, err = world.tg(command)
        assert code == clean_code, (where, err)
        if finishing:
            assert world.forge.log == [], where  # that hash, without a request
        assert state(world, mine) == clean, (where, err)
        complete(mine / ".tgit")
        # A dead process leaves temp files, and so does a stop at their removal.
        if how != "death" and log[number][0] not in ("unlink", "remove"):
            world.clean()
    assert_token_nowhere(world)


@pytest.mark.parametrize("how", ["error", "ctrl-c"])
@pytest.mark.parametrize("there", [False, True], ids=["new folder", "empty folder"])
def test_a_clone_stopped_at_any_step_removes_what_it_made(world, how, there):
    parent = world.root / "c-mine"
    target = parent / "shop"

    def fresh():
        shutil.rmtree(parent, ignore_errors=True)
        (target if there else parent).mkdir(parents=True)

    fresh()
    with disk_steps(world.monkeypatch, parent) as log:
        code, _, err = world.tg("clone", world.url, cwd=parent)
    assert code == 0, err
    total, clean = len(log), state(world, target)
    assert total >= 2, log

    for number in range(total):
        fresh()
        assert stopped(world, ["clone", world.url], how, number, parent, cwd=parent), number
        where = (number, log[number])
        if (target / ".tgit").exists():  # only after the labels were complete
            assert labels(target / ".tgit") == clean[0], where
            complete(target / ".tgit")
            continue
        assert target.exists() == there, where
        assert [p.name for p in parent.iterdir()] == (["shop"] if there else []), where
        assert not there or list(target.iterdir()) == [], where
        code, _, err = world.tg("clone", world.url, cwd=parent)
        assert code == 0, (where, err)
        assert state(world, target) == clean, where
    assert_token_nowhere(world)


# --- a push that loses its connection ------------------------------------------------------


def big_commit(world):
    old = world.tip()
    world.commit({"big": hashlib.shake_256(b"push").digest(300_000), "d/n": b"n\n"}, "big")
    return old, world.head()


def server_labels(world):
    """(the server's main, our origin/main); the server must hold all it names."""
    complete(world.srv)
    return world.tip(), labels(world.mine / ".tgit")["refs/remotes/origin/main"][0]


def test_a_connection_lost_while_sending_leaves_the_old_branch(world):
    old, new = big_commit(world)
    for point in (0, 1, 60, 200, 5_000, 150_000, 10**9):  # 10**9: all sent, nothing done
        world.forge.cut_push(point)
        needles = ["again"] if point == 10**9 else []  # there, all of it had been sent
        assert_fatal(world.tg("push"), *needles)
        assert server_labels(world) == (old, old), point
    code, _, err = world.tg("push")
    assert code == 0, err
    assert server_labels(world) == (new, new)
    assert_token_nowhere(world)


def test_a_connection_lost_after_the_push_was_done_says_to_run_it_again(world):
    old, new = big_commit(world)
    world.forge.drop_push_answer()
    assert_fatal(world.tg("push"), "again")
    assert server_labels(world) == (new, old)
    code, _, err = world.tg("push")
    assert (code, err) == (0, b"Everything up-to-date\n")
    assert server_labels(world) == (new, new)


def test_a_push_that_cannot_write_its_label_still_counts(world):
    old, new = big_commit(world)
    lock = world.mine / ".tgit" / "refs" / "remotes" / "origin" / "main.lock"
    lock.write_bytes(b"")
    code, _, err = world.tg("push")
    assert code == 0 and b"warning: " in err, (code, err)
    assert server_labels(world) == (new, old)


# --- loose leftovers with a gap ------------------------------------------------------------


def copy_object(world, oid):
    source = world.srv / "objects" / oid[:2] / oid[2:]
    target = world.mine / ".tgit" / "objects" / oid[:2] / oid[2:]
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(source.read_bytes())


def leftovers(world, branch, what):
    """`branch` on the server gets a new commit. We hold its commit object, maybe its tree,
    but not what lies below."""
    frm = branch if f"refs/heads/{branch}" in labels(world.srv) else "main"
    tip = world.on_server(branch, {"gapped": b"only on the server\n"}, frm=frm)
    copy_object(world, tip)
    if what == "commit and tree":
        copy_object(world, objects.read_object(world.srv, tip)[1].split()[1].decode())
    return tip


@pytest.mark.parametrize("what", ["commit only", "commit and tree"])
def test_fetch_gets_everything_over_leftovers_with_a_gap(world, what):
    tip = leftovers(world, "gap", what)
    code, _, err = world.tg("fetch")
    assert code == 0, err
    assert labels(world.mine / ".tgit")["refs/remotes/origin/gap"][0] == tip
    complete(world.mine / ".tgit")


@pytest.mark.parametrize("what", ["commit only", "commit and tree"])
def test_push_does_not_fail_over_a_server_branch_we_hold_with_a_gap(world, what):
    theirs = leftovers(world, "main", what)
    world.commit({"mine": b"m\n"}, "mine")
    result = world.tg("push")
    assert result[0] == 1 and b"(fetch first)" in result[2], result
    assert world.tip() == theirs
    code, _, err = world.tg("push", "--force")
    assert code == 0, err
    assert world.tip() == world.head()
    complete(world.srv)


def test_push_of_another_branch_over_a_server_tip_we_hold_with_a_gap(world):
    leftovers(world, "main", "commit only")
    world.both("switch", "x")
    world.commit({"mine": b"m\n"}, "mine")
    code, _, err = world.tg("push", "origin", "x")
    assert code == 0, err
    assert world.tip("x") == world.head()
    complete(world.srv)


# --- someone else pushes between two requests ----------------------------------------------


def test_the_branch_moves_forward_between_refs_and_fetch(world):
    world.on_server("main", {"one": b"1\n"})
    world.forge.before("fetch", lambda: world.on_server("main", {"two": b"2\n"}))
    code, _, err = world.tg("fetch")
    assert code in (0, 128) and b"usage:" not in err, (code, err)
    complete(world.mine / ".tgit")
    code, _, err = world.tg("fetch")
    assert code == 0, err
    assert labels(world.mine / ".tgit")["refs/remotes/origin/main"][0] == world.tip()


@pytest.mark.parametrize("how", ["rewritten", "deleted"])
def test_the_branch_is_rewritten_or_deleted_between_refs_and_fetch(world, how):
    world.on_server("topic", NEW, frm="main")

    def move():
        if how == "deleted":
            world.delete_on_server("topic")
        else:
            world.on_server("topic", {"other": b"o\n"}, frm="main")

    world.forge.before("fetch", move)
    before = files_of(world.mine)
    assert_fatal(world.tg("fetch"))
    assert files_of(world.mine) == before
    code, _, err = world.tg("fetch")
    assert code == 0, err
    complete(world.mine / ".tgit")


@pytest.mark.parametrize("how, force", [("moved", False), ("moved", True), ("deleted", False)])
def test_the_branch_moves_or_vanishes_between_refs_and_push(world, how, force):
    world.both("switch", "x")
    world.commit({"mine": b"m\n"}, "mine")
    before = labels(world.mine / ".tgit")

    def move():
        if how == "deleted":
            world.delete_on_server("x")
        else:
            world.on_server("x", {"theirs": b"t\n"})

    world.forge.before("push", move)
    code, _, err = world.tg("push", *(["--force"] if force else []))
    assert code == 1 and b"[rejected]" in err and b"(fetch first)" in err, (code, err)
    assert labels(world.mine / ".tgit") == before
    assert labels(world.srv) == labels(world.bare)  # only the other push happened


# --- more than a folder should hold --------------------------------------------------------


def test_a_clone_with_too_many_files_keeps_the_repo_and_writes_nothing(world, monkeypatch):
    monkeypatch.setattr(worktree, "MAX_FILES", 3, raising=False)
    result = world.tg("clone", world.url, cwd=world.root)
    assert_fatal(result, "Clone succeeded, but checkout failed")
    target = world.root / "shop"
    assert [p.name for p in target.iterdir()] == [".tgit"]
    assert labels(target / ".tgit")["refs/remotes/origin/main"][0] == world.tip()
    complete(target / ".tgit")


def test_as_many_files_as_the_limit_are_checked_out(world, monkeypatch):
    monkeypatch.setattr(worktree, "MAX_FILES", len(BASE), raising=False)
    code, _, err = world.tg("clone", world.url, cwd=world.root)
    assert code == 0, err
    assert set(BASE) <= set(tree_of(world.root / "shop"))


@pytest.mark.parametrize("command", [["switch", "x"], ["pull"]], ids=["switch", "pull"])
def test_switch_and_pull_refuse_too_many_files_and_write_nothing(world, monkeypatch, command):
    world.on_server("main", {"one-more": b"1\n"})  # pull: one file too many; switch: x has 6
    monkeypatch.setattr(worktree, "MAX_FILES", len(BASE), raising=False)

    def now():
        return tree_of(world.mine), labels(world.mine / ".tgit")["refs/heads/main"]

    before = now()
    assert_fatal(world.tg(*command))
    assert now() == before
    assert not (world.mine / ".tgit" / "SWITCHING").exists()


def bomb(repo, leaf):
    """Trees that name the one below them 100 times, so deep that there are 100**10 files,
    or folders."""
    blob = bytes.fromhex(objects.write_object(repo, "blob", b"x\n"))
    files = b"".join(b"100644 f%03d\0" % i + blob for i in range(100))
    tree = objects.write_object(repo, "tree", files if leaf == "files" else b"")
    for _ in range(9 if leaf == "files" else 10):
        raw = bytes.fromhex(tree)
        entries = b"".join(b"40000 d%03d\0" % i + raw for i in range(100))
        tree = objects.write_object(repo, "tree", entries)
    who = b"Ada <ada@example.com> 1700000000 +0000"
    content = b"tree %s\nauthor %s\ncommitter %s\n\nbomb\n" % (tree.encode(), who, who)
    return objects.write_object(repo, "commit", content)


@pytest.mark.parametrize("leaf", ["files", "folders"])
def test_a_tree_bomb_is_refused_at_once(new_world, monkeypatch, leaf):
    world = new_world()
    oid = bomb(world.srv, leaf)
    (world.srv / "refs" / "heads" / "main").write_bytes(oid.encode() + b"\n")
    real, reads = objects._object_path, []

    def counted(repo, name):
        reads.append(name)
        if len(reads) > 2000:  # expanding it would never end
            raise AssertionError("the same trees are read again and again")
        return real(repo, name)

    monkeypatch.setattr(objects, "_object_path", counted)
    started = time.monotonic()
    result = world.tg("clone", world.url, cwd=world.root)
    assert_fatal(result, "Clone succeeded, but checkout failed")
    assert time.monotonic() - started < 10
    assert [p.name for p in (world.root / "shop").iterdir()] == [".tgit"]


# --- fixes after the review ----------------------------------------------------------------


@pytest.mark.parametrize("status", [401, 403, 409, 500, 503])
def test_a_token_that_the_server_echoes_is_not_shown(world, status):
    token = world.token
    echo = f"bad header {token[:5]}\x00{token[5:]} {'x' * 160}{token}"  # in pieces, and at the cut
    world.commit({"mine": b"m\n"}, "mine")
    for kind, command in (("refs", "fetch"), ("push", "push")):
        world.forge.answer(kind, status, {"error": echo, "reason": token})
        code, out, err = world.tg(command)
        assert code in (1, 128) and token[:8].encode() not in out + err, err
    assert_token_nowhere(world)


def test_a_password_that_the_server_echoes_is_not_shown(world, typed):
    typed()
    world.forge.answer("login", 401, {"error": f"wrong password {PASSWORD}"})
    assert PASSWORD.encode() not in assert_fatal(world.tg("login", world.forge.base))


@pytest.mark.parametrize("what", ["the token", "201 letters", "many parts"])
def test_a_branch_list_that_no_forge_server_sends_is_refused_whole(world, what):
    name = {"the token": f"x/{world.token}", "201 letters": "b" * 201, "many parts": "a/" * 50_000 + "a"}
    before = files_of(world.mine)
    world.forge.answer("refs", 200, {"head": "main", "branches": {name[what]: world.tip()}})
    err = assert_fatal(world.tg("fetch"))
    assert len(err) < 1000 and files_of(world.mine) == before
    assert_token_nowhere(world)


@pytest.mark.parametrize("last", [".git", ".tgit", "..git", "-x", "a%2Fb"])
def test_a_repository_name_that_no_server_allows_is_refused(world, last):
    """A clone into a folder .git would let the server write Git's own files."""
    assert_fatal(world.tg("clone", f"{world.forge.base}/ada/{last}", cwd=world.root))
    assert world.forge.log == [] and not (world.root / last).exists()


@pytest.mark.parametrize("status", [200, 500])
def test_a_negative_chunk_size_does_not_lift_the_size_limit(world, status, monkeypatch):
    """Python's response.read() takes -1 as "all there is"."""
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(10)
    sent = []

    def serve():
        peer = listener.accept()[0]
        with peer, contextlib.suppress(OSError):
            peer.recv(65536)
            peer.sendall(b"HTTP/1.1 %d X\r\nTransfer-Encoding: chunked\r\n\r\n-1\r\n" % status)
            for _ in range(400):
                peer.sendall(b" " * 262_144)
                sent.append(262_144)

    monkeypatch.setattr(forge_api, "JSON_LIMIT", 1_000_000)
    address = f"http://127.0.0.1:{listener.getsockname()[1]}"
    forge_api.store_token(address, "ada", "t")
    set_url(world, f"{address}/ada/shop")
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    assert_fatal(world.tg("fetch"))
    thread.join(10)
    listener.close()
    assert not thread.is_alive() and sum(sent) < 50_000_000  # not all of the 100 MB


def test_connecting_is_quick_to_fail_but_an_answer_may_take_minutes(world, monkeypatch):
    """The first push of a big history keeps the server busy for a long time."""
    assert forge_api.CONNECT_TIMEOUT <= 30 and forge_api.ANSWER_TIMEOUT >= 600
    monkeypatch.setattr(forge_api, "CONNECT_TIMEOUT", 0.5)
    world.commit({"mine": b"m\n"}, "mine")
    world.forge.before("push", lambda: time.sleep(1.5))
    code, _, err = world.tg("push")
    assert code == 0, err
    monkeypatch.setattr(forge_api, "ANSWER_TIMEOUT", 0.3)
    world.forge.before("refs", lambda: time.sleep(1.5))
    assert_fatal(world.tg("fetch"), "again")


def test_push_of_a_name_the_server_finds_too_long_shows_its_text(world):
    long = "b" * 201
    assert world.tg("branch", long)[0] == 0
    world.forge.answer("push", 422, {"error": "branch: longer than 200 characters"})
    assert_fatal(world.tg("push", "origin", long), "longer than 200 characters")


def test_an_empty_answer_to_push_says_that_it_may_have_arrived(world):
    world.commit({"mine": b"m\n"}, "mine")
    world.forge.answer("push", 200, b"")
    assert_fatal(world.tg("push"), "may have arrived")


def test_a_failed_clone_keeps_files_that_others_put_there(world):
    def save():
        (world.root / "a" / "notes.txt").write_bytes(b"mine")
        (world.root / "a" / "b" / "more.txt").write_bytes(b"mine too")

    world.forge.before("refs", save)
    world.forge.cut_fetch(10)
    assert_fatal(world.tg("clone", world.url, "a/b", cwd=world.root))
    assert tree_of(world.root / "a", skip=()).keys() >= {"notes.txt", "b/more.txt"}
    assert not (world.root / "a" / "b" / ".tgit").exists()


def test_a_slow_fetch_does_not_move_a_label_back(world, monkeypatch):
    """Another fetch gets newer commits while this one is still downloading."""
    world.on_server("main", {"n": b"1\n"})
    real = transfer.receive

    def receive(*args):
        monkeypatch.setattr(transfer, "receive", real)
        newer.append(world.on_server("main", {"n": b"2\n"}))
        assert world.tg("fetch")[0] == 0
        return real(*args)

    newer = []
    monkeypatch.setattr(transfer, "receive", receive)
    code, _, err = world.tg("fetch")
    assert code == 1 and b"meanwhile" in err, err
    assert labels(world.mine / ".tgit")["refs/remotes/origin/main"][0] == newer[0]


def test_a_damaged_remote_head_is_found_before_a_label_moves(world):
    world.on_server("main", NEW)
    (world.mine / ".tgit/refs/remotes/origin/HEAD").write_bytes(b"junk\n")
    before = files_of(world.mine)
    assert_fatal(world.tg("fetch"))
    assert files_of(world.mine) == before


def test_many_new_branches_are_listed_once_not_once_per_branch(world, monkeypatch):
    tip = world.tip()
    branches = {f"many/b{n}": tip for n in range(60)}
    world.forge.answer("refs", 200, {"head": "main", "branches": {"main": tip, **branches}})
    calls, real = [], refs._list_refs
    monkeypatch.setattr(refs, "_list_refs", lambda top: calls.append(top) or real(top))
    code, _, err = world.tg("fetch")
    assert code == 0 and err.count(b"[new branch]") >= 60, err
    assert len(calls) < 20


def test_long_paths_in_a_tree_are_refused_before_they_fill_the_memory(world, monkeypatch):
    monkeypatch.setattr(worktree, "MAX_PATHS", 15_000)
    folder = {("d" * 90 + "/") * 5 + f"f{n}": b"" for n in range(6)}  # 6 paths of 457 bytes and 6 parts
    world.on_server("main", folder)
    before = tree_of(world.mine)
    assert_fatal(world.tg("pull"), "too long")
    assert tree_of(world.mine) == before


def test_a_stopped_pull_needs_no_token_to_finish(world):
    tip = world.on_server("main", NEW)
    assert world.tg("fetch")[0] == 0
    (world.mine / ".tgit/SWITCHING").write_bytes(f"pull {tip}\n".encode())
    (Path(os.environ["TINYFORGE_HOME"]) / "credentials.json").unlink()
    code, _, err = world.tg("pull")
    assert code == 0, err
    assert labels(world.mine / ".tgit")["refs/heads/main"][0] == tip


@pytest.mark.parametrize("hidden", ["\x01", "\u200b"])
def test_a_token_hidden_in_a_branch_name_is_not_shown(world, hidden):
    name = world.token[:5] + hidden + world.token[5:]
    before = files_of(world.mine)
    world.forge.answer("refs", 200, {"head": "main", "branches": {name: world.tip()}})
    err = assert_fatal(world.tg("fetch"))
    assert world.token[:8].encode() not in err and files_of(world.mine) == before


def test_an_echoed_password_with_an_invisible_character_is_not_shown():
    server = forge_api.Server(("http", "h", 80, "http://h:80"), "http://h:80")
    server.secrets = [forge_api.visible("pass\u200dword")]
    assert server._clean("wrong: pass\u200dword") == "wrong: ***"


def test_the_limit_for_paths_has_room_for_an_honest_big_repo():
    """100,000 files, each with a path of 250 bytes in 14 folders."""
    assert 100_000 * 250 * 15 < worktree.MAX_PATHS
